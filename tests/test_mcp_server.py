"""End-to-end tests for the E-Commerce Bench hosted MCP server."""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.app import create_app
from mcp_server.config import ServerConfig
from tools import ECOMMERCE_TOOL_SCHEMAS


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LiveServer:
    """Runs the FastAPI + MCP ASGI server on a background thread for real HTTP tests."""

    def __init__(self, data_dir: Path, port: int | None = None):
        self.port = port or _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        cfg = ServerConfig(
            host="127.0.0.1",
            port=self.port,
            public_base_url=self.base_url,
            data_dir=data_dir,
            npc_model="gpt-4o-mini-2024-07-18",
            max_tool_response_chars=64 * 1024,
            turn_burst_gap_seconds=2.0,
            admin_api_key=None,
        )
        self.app = create_app(cfg)
        self._server = uvicorn.Server(
            uvicorn.Config(
                self.app,
                host="127.0.0.1",
                port=self.port,
                log_level="warning",
            )
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                r = httpx.get(f"{self.base_url}/health", timeout=0.5)
                if r.status_code == 200:
                    return
            except Exception:
                time.sleep(0.05)
        raise RuntimeError("Live server failed to start in time")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)


def _mcp_post(
    client: httpx.Client,
    mcp_url: str,
    method: str,
    params: dict | None = None,
    req_id: int = 1,
) -> dict:
    body = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    r = client.post(
        mcp_url,
        json=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        timeout=30.0,
    )
    assert r.status_code == 200, f"MCP {method} failed ({r.status_code}): {r.text}"
    return r.json()


def test_mcp_exposes_exact_18_tools_and_full_episode_grading(tmp_path: Path):
    srv = _LiveServer(tmp_path)
    srv.start()
    try:
        with httpx.Client(base_url=srv.base_url) as client:
            # 1. Create a fresh 2-day run
            create_r = client.post(
                "/api/runs",
                json={
                    "agent_label": "pytest-agent",
                    "eval_mode": "pure",
                    "max_days": 2,
                    "initial_balance": 100000.0,
                },
            )
            assert create_r.status_code == 200
            run = create_r.json()
            run_id = run["run_id"]
            mcp_url = run["mcp_url"]
            assert mcp_url.startswith(f"{srv.base_url}/mcp/")

            # 2. Invalid token returns 404
            bad = client.post(
                f"{srv.base_url}/mcp/not-a-real-token",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert bad.status_code == 404

            # 3. MCP initialize & tools/list -> exact 18 native tools
            init_resp = _mcp_post(
                client,
                mcp_url,
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-client", "version": "1.0"},
                },
                req_id=1,
            )
            assert init_resp["result"]["serverInfo"]["name"] == "ecommerce-bench"
            assert init_resp["result"]["instructions"] == run["prompt"]

            tools_resp = _mcp_post(client, mcp_url, "tools/list", {}, req_id=2)
            mcp_tools = tools_resp["result"]["tools"]
            expected_names = [s["name"] for s in ECOMMERCE_TOOL_SCHEMAS]
            got_names = [t["name"] for t in mcp_tools]
            assert got_names == expected_names
            assert len(mcp_tools) == 18

            # 4. Prompt briefing reflects run's max_days=2
            prompt_resp = _mcp_post(
                client,
                mcp_url,
                "prompts/get",
                {"name": "ecommerce_bench_briefing"},
                req_id=3,
            )
            prompt_text = prompt_resp["result"]["messages"][0]["content"]["text"]
            assert "over 2 days" in prompt_text
            assert prompt_text == init_resp["result"]["instructions"]

            # 5. Execute real tools via MCP
            bal_resp = _mcp_post(
                client,
                mcp_url,
                "tools/call",
                {"name": "check_balance", "arguments": {}},
                req_id=4,
            )
            bal_data = json.loads(bal_resp["result"]["content"][0]["text"])
            assert bal_data["bank_balance"] == 100000.0
            assert bal_data["current_time"] == "2026-01-01 08:10"

            # Memory tool persists across calls
            mem_add = _mcp_post(
                client,
                mcp_url,
                "tools/call",
                {
                    "name": "operate_memory",
                    "arguments": {
                        "action": "add",
                        "title": "strategy",
                        "content": "Start with Beauty store",
                    },
                },
                req_id=5,
            )
            assert json.loads(mem_add["result"]["content"][0]["text"])["success"] is True

            # Open store deducts ¥500 setup fee
            open_resp = _mcp_post(
                client,
                mcp_url,
                "tools/call",
                {
                    "name": "open_store",
                    "arguments": {
                        "store_type": "beauty",
                        "store_name": "Wang Beauty",
                    },
                },
                req_id=6,
            )
            open_data = json.loads(open_resp["result"]["content"][0]["text"])
            assert open_data.get("store_id") or open_data.get("success")

            # Advance to Day 2
            w1 = _mcp_post(
                client,
                mcp_url,
                "tools/call",
                {"name": "wait_for_next_day", "arguments": {"current_day": "2026-01-01"}},
                req_id=7,
            )
            w1_data = json.loads(w1["result"]["content"][0]["text"])
            assert w1_data["day"] == 1

            # F11 / DSC-06 guard: calling wait_for_next_day again with stale current_day
            # must NOT advance to Day 3!
            w_dup = _mcp_post(
                client,
                mcp_url,
                "tools/call",
                {"name": "wait_for_next_day", "arguments": {"current_day": "2026-01-01"}},
                req_id=8,
            )
            w_dup_data = json.loads(w_dup["result"]["content"][0]["text"])
            assert "already advanced" in w_dup_data["note"]
            assert w_dup_data["day"] == 1

            # Advance final day (2026-01-02 -> 2026-01-03 = max_days=2 complete)
            w2 = _mcp_post(
                client,
                mcp_url,
                "tools/call",
                {"name": "wait_for_next_day", "arguments": {"current_day": "2026-01-02"}},
                req_id=9,
            )
            w2_data = json.loads(w2["result"]["content"][0]["text"])
            assert w2_data["episode_ended"] is True
            assert w2_data["episode_summary"]["status"] == "completed"
            final_balance = w2_data["episode_summary"]["final_balance"]

            # Post-termination lockout: subsequent tool calls cannot mutate state
            after = _mcp_post(
                client,
                mcp_url,
                "tools/call",
                {"name": "open_store", "arguments": {"store_type": "fashion", "store_name": "Late"}},
                req_id=10,
            )
            after_data = json.loads(after["result"]["content"][0]["text"])
            assert after_data["episode_ended"] is True
            assert after_data["final_balance"] == final_balance

            # 6. Check graded results, tool-call log, plot PNG, and leaderboard
            res = client.get(f"/api/runs/{run_id}/results").json()
            headline = res["grade"]["headline"]
            assert headline["termination_reason"] == "env_completed"
            assert headline["final_day"] == 2
            assert headline["total_tool_calls"] == 6
            assert len(res["daily_balances"]) >= 2

            plot_r = client.get(f"/api/runs/{run_id}/plot.png", timeout=30.0)
            assert plot_r.status_code == 200
            assert plot_r.headers["content-type"] == "image/png"
            assert plot_r.content[:8] == b"\x89PNG\r\n\x1a\n"

            lb = client.get("/api/leaderboard").json()
            assert len(lb["paper_baselines"]) == 21
            assert any(r["run_id"] == run_id for r in lb["runs"])
    finally:
        srv.stop()


def test_checkpoint_survives_server_restart_and_run_isolation(tmp_path: Path):
    port = _free_port()
    srv1 = _LiveServer(tmp_path, port=port)
    srv1.start()
    try:
        with httpx.Client(base_url=srv1.base_url) as client:
            r1 = client.post("/api/runs", json={"agent_label": "a", "max_days": 5}).json()
            r2 = client.post("/api/runs", json={"agent_label": "b", "max_days": 5}).json()
            mcp1, mcp2 = r1["mcp_url"], r2["mcp_url"]

            # Mutate run 1 only (memo + advance 1 day)
            _mcp_post(
                client,
                mcp1,
                "tools/call",
                {
                    "name": "operate_memory",
                    "arguments": {"action": "add", "title": "k", "content": "secret_run_1"},
                },
                req_id=1,
            )
            _mcp_post(
                client,
                mcp1,
                "tools/call",
                {"name": "wait_for_next_day", "arguments": {"current_day": "2026-01-01"}},
                req_id=2,
            )

            # Verify run 2 is completely isolated
            m2 = _mcp_post(
                client,
                mcp2,
                "tools/call",
                {"name": "operate_memory", "arguments": {"action": "list"}},
                req_id=3,
            )
            assert json.loads(m2["result"]["content"][0]["text"])["memos"] == {}
    finally:
        srv1.stop()

    # Restart a brand-new server instance on the exact same data_dir & port
    srv2 = _LiveServer(tmp_path, port=port)
    srv2.start()
    try:
        with httpx.Client(base_url=srv2.base_url) as client:
            # Run 1 resumes seamlessly at Day 1 with its memo intact!
            m1 = _mcp_post(
                client,
                mcp1,
                "tools/call",
                {"name": "operate_memory", "arguments": {"action": "list"}},
                req_id=1,
            )
            m1_data = json.loads(m1["result"]["content"][0]["text"])
            assert m1_data["memos"] == {"k": "secret_run_1"}
            assert m1_data["current_time"].startswith("2026-01-02")

            # Stop hook blocks while run 1 is not done, then allows after finalize
            hook_env = {
                "ECBENCH_RUN_ID": r1["run_id"],
                "ECBENCH_STATUS_URL": f"{srv2.base_url}/api/runs/{r1['run_id']}/status",
            }
            hook_out = subprocess.check_output(
                [sys.executable, str(ROOT / "scripts" / "claude_stop_hook.py")],
                env=hook_env,
                text=True,
            ).strip()
            assert json.loads(hook_out)["decision"] == "block"

            fin = client.post(f"/api/runs/{r1['run_id']}/finalize").json()
            assert fin["status"] == "terminated"
            assert fin["grade"]["headline"]["final_day"] == 1

            hook_done = subprocess.check_output(
                [sys.executable, str(ROOT / "scripts" / "claude_stop_hook.py")],
                env=hook_env,
                text=True,
            ).strip()
            assert hook_done == ""
    finally:
        srv2.stop()


@pytest.mark.asyncio
async def test_official_mcp_streamable_http_client(tmp_path: Path):
    """Verify real MCP SDK Streamable HTTP client connects and runs tools."""
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    srv = _LiveServer(tmp_path)
    srv.start()
    try:
        async with httpx.AsyncClient(base_url=srv.base_url) as api:
            run = (
                await api.post(
                    "/api/runs",
                    json={"agent_label": "sdk-client", "max_days": 1},
                )
            ).json()
            mcp_url = run["mcp_url"]
            run_id = run["run_id"]

        async with streamable_http_client(mcp_url) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                init = await session.initialize()
                assert init.server_info.name == "ecommerce-bench"
                assert init.instructions == run["prompt"]

                tools = await session.list_tools()
                assert len(tools.tools) == 18

                prompts = await session.list_prompts()
                assert [p.name for p in prompts.prompts] == [
                    "ecommerce_bench_briefing"
                ]

                bal = await session.call_tool("check_balance", {})
                bal_json = json.loads(bal.content[0].text)
                assert bal_json["bank_balance"] == 100000.0

                done = await session.call_tool(
                    "wait_for_next_day", {"current_day": "2026-01-01"}
                )
                done_json = json.loads(done.content[0].text)
                assert done_json["episode_ended"] is True

        async with httpx.AsyncClient(base_url=srv.base_url) as api:
            res = (await api.get(f"/api/runs/{run_id}/results")).json()
            assert res["run"]["status"] == "completed"
            assert res["grade"]["headline"]["asset_multiplier"] == 1.0

            # Verify TLS proxy headers (Fly.io / Railway) produce https:// mcp_url
            proxied = (
                await api.get(
                    f"/api/runs/{run_id}",
                    headers={
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Host": "ecbench.fly.dev",
                    },
                )
            ).json()
            assert proxied["mcp_url"].startswith("https://ecbench.fly.dev/mcp/")
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_concurrent_mcp_briefings_follow_each_run(tmp_path: Path):
    srv = _LiveServer(tmp_path)
    srv.start()
    try:
        async with httpx.AsyncClient(base_url=srv.base_url) as client:

            async def check_briefing(days, balance):
                created = await client.post(
                    "/api/runs", json={"max_days": days, "initial_balance": balance}
                )
                run = created.raise_for_status().json()
                prompt = (await client.get(f"/api/runs/{run['run_id']}/prompt")).text
                assert f"over {days} days" in prompt
                assert f"Starts at ¥{balance}." in prompt
                for _ in range(2):
                    response = await client.post(
                        run["mcp_url"],
                        headers={"Accept": "application/json, text/event-stream"},
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-06-18",
                                "capabilities": {},
                                "clientInfo": {"name": "test", "version": "1"},
                            },
                        },
                    )
                    assert (
                        response.raise_for_status().json()["result"]["instructions"]
                        == prompt
                    )

            await asyncio.gather(check_briefing(30, 42000), check_briefing(365, 100000))
    finally:
        srv.stop()
