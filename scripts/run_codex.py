#!/usr/bin/env python3
"""Run one Codex session against a hosted E-Commerce Bench episode."""

import argparse
import json
import os
import re
import signal
import subprocess
import tempfile
import time
import urllib.request

MODEL = "gpt-6.3-astra"
SERVER = "https://e-commercebench.fly.dev"
TOOLS = sorted(
    [
        "chatbox",
        "check_balance",
        "check_store_status",
        "check_warehouse",
        "close_store",
        "join_promotion",
        "list_products",
        "market_search",
        "open_store",
        "operate_memory",
        "publish_to_store",
        "return_to_warehouse",
        "set_prices",
        "ship_orders",
        "supplier_search",
        "trace_return_sources",
        "wait_for_next_day",
        "withdraw",
    ]
)


def request(url, body=None, *, mcp=False):
    headers = {"Content-Type": "application/json"}
    if mcp:
        headers["Accept"] = "application/json, text/event-stream"
    elif os.getenv("ECBENCH_API_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["ECBENCH_API_KEY"]
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as response:
        if response.headers.get_content_type() == "text/plain":
            return response.read().decode()
        return json.load(response)


def check_mcp(url, prompt):
    def rpc(method, params):
        return request(
            url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": method,
                "params": params,
            },
            mcp=True,
        )["result"]

    init = rpc(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "ecbench-preflight", "version": "1"},
        },
    )
    if init.get("instructions") != prompt:
        raise SystemExit("MCP and run briefings differ. Check the server deployment.")
    tools = rpc("tools/list", {})
    if tools.get("nextCursor") or sorted(t["name"] for t in tools["tools"]) != TOOLS:
        raise SystemExit("Unexpected benchmark tool list. Stopping before inference.")


def codex_command(url):
    # Use per-invocation settings. Never register the run token in the user's config.
    config = {
        "model_provider": "openai",
        "forced_login_method": "chatgpt",
        "model_reasoning_effort": "high",
        "approval_policy": "never",
        "web_search": "disabled",
        "tools.update_plan.enabled": False,
        "features.code_mode.enabled": False,
        "features.code_mode.direct_only_tool_namespaces": ["mcp__bench"],
        "mcp_servers.bench.url": url,
        "mcp_servers.bench.required": True,
        "mcp_servers.bench.enabled_tools": TOOLS,
        "mcp_servers.bench.default_tools_approval_mode": "approve",
        "mcp_servers.bench.tool_timeout_sec": 1200,
    }
    cmd = [
        "codex",
        "exec",
        "--ignore-user-config",
        "--strict-config",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--model",
        MODEL,
        "--json",
    ]
    for feature in (
        "apps",
        "plugins",
        "shell_tool",
        "unified_exec",
        "multi_agent",
        "multi_agent_v2",
        "memories",
        "in_app_browser",
        "goals",
    ):
        cmd += ["--disable", feature]
    for key, value in config.items():
        cmd += ["-c", f"{key}={json.dumps(value)}"]
    return cmd + ["-"]


def run_codex(url, prompt, env, seconds):
    # Keep the evaluator separate from the checkout, logs and control-plane credentials.
    with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryFile() as events:
        process = subprocess.Popen(
            codex_command(url),
            cwd=workspace,
            env=env,
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=events,
            stderr=events,
        )
        try:
            process.communicate(prompt.encode(), timeout=seconds)
        except subprocess.TimeoutExpired:
            print("Time limit reached. Leaving the hosted checkpoint intact.")
            return
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
        if process.returncode:
            events.seek(max(0, events.tell() - 4096))
            tail = (
                events.read()
                .decode(errors="replace")
                .replace(url.split("/")[-1], "[redacted]")
            )
            raise SystemExit(f"Codex stopped ({process.returncode}). {tail[-900:]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default=SERVER)
    parser.add_argument("--agent-label", default="andres-astra-high-365d")
    parser.add_argument("--run-id", help="Continue an existing hosted Codex episode")
    parser.add_argument(
        "--minutes",
        type=int,
        help="Optional session duration in minutes (default: unlimited)",
    )
    args = parser.parse_args()
    if args.minutes is not None and args.minutes < 1:
        parser.error("--minutes must be positive")
    if args.run_id and not re.fullmatch(r"run_[a-zA-Z0-9_-]+", args.run_id):
        parser.error("Invalid run ID")

    server = args.server.rstrip("/")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("OPENAI_", "CODEX_API_", "ECBENCH_", "ANTHROPIC_"))
    }
    login = subprocess.run(
        ["codex", "login", "status"],
        check=False,
        env=env,
        text=True,
        capture_output=True,
    )
    if login.returncode or "Logged in using ChatGPT" not in login.stdout + login.stderr:
        raise SystemExit(
            "Sign in to Codex with ChatGPT first. API key login is unsupported."
        )
    health = request(server + "/health")
    if (
        health["status"] != "ok"
        or not health["npc_key_configured"]
        or health["tools_count"] != 18
    ):
        raise SystemExit("Server, supplier NPC or benchmark tools unavailable.")

    runs = server + "/api/runs"
    if args.run_id:
        run = request(f"{runs}/{args.run_id}")
    else:
        # Codex retains built-in utilities even with the shell and web search disabled.
        run = request(
            runs,
            {
                "agent_label": args.agent_label,
                "eval_mode": "harness",
                "max_days": 365,
                "initial_balance": 100000,
            },
        )
    endpoint = f"{runs}/{run['run_id']}"
    print(f"Run ID: {run['run_id']}\nStatus: {endpoint}/status", flush=True)
    status = request(endpoint + "/status")
    if status["is_done"]:
        print(f"Already graded: {endpoint}/results")
        return
    if run["eval_mode"] != "harness" or run["max_days"] != 365:
        raise SystemExit("Expected a 365-day harness run.")
    url = run["mcp_url"]
    if not url.startswith(server + "/mcp/"):
        raise SystemExit("Unexpected MCP server URL.")
    prompt = request(endpoint + "/prompt")
    check_mcp(url, prompt)
    if status["total_tool_calls"]:
        prompt += (
            f"\nResume this existing business on day {status['current_day']}. "
            "Read your saved memos and check current state before acting."
        )
    start = time.monotonic()
    try:
        run_codex(url, prompt, env, None if args.minutes is None else args.minutes * 60)
    finally:
        print(f"Elapsed: {time.monotonic() - start:.1f}s")
        status = request(endpoint + "/status")
        print(json.dumps(status, indent=2))
        if status["is_done"]:
            print(f"Grade: {endpoint}/results\nChart: {endpoint}/plot.png")
        else:
            print(f"Unfinished. Continue with --run-id {run['run_id']}")
        print(f"Leaderboard: {server}/api/leaderboard")


if __name__ == "__main__":
    # A supervisor stopping the launcher must also stop the isolated Codex group.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
