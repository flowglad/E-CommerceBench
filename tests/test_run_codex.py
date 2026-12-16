"""Exercise the Codex launcher without credentials or model calls."""

import subprocess
import sys
import time

import httpx
import pytest
from test_mcp_server import _LiveServer

from scripts import run_codex


def test_codex_checkpoint_and_resume(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", "unused-test-key")
    monkeypatch.setenv("CODEX_API_KEY", "unused-test-key")
    monkeypatch.setenv("ECBENCH_API_KEY", "unused-test-key")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 0, "", "Logged in using ChatGPT"
        ),
    )
    server = _LiveServer(tmp_path)
    server.start()
    try:
        observed = []

        def simulate(url, prompt, env, seconds):
            assert "over 365 days" in prompt
            assert seconds == (None if not observed else 120 * 60)
            assert (
                not {"OPENAI_API_KEY", "CODEX_API_KEY", "ECBENCH_API_KEY"} & env.keys()
            )
            observed.append(url)
            run_codex.request(
                url,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "check_balance", "arguments": {}},
                },
                mcp=True,
            )

        monkeypatch.setattr(run_codex, "run_codex", simulate)
        args = ["run_codex.py", "--server", server.base_url]
        monkeypatch.setattr(sys, "argv", args)
        run_codex.main()
        board = httpx.get(server.base_url + "/api/leaderboard").json()
        run = board["runs"][0]
        assert run["eval_mode"] == "harness"
        monkeypatch.setattr(
            sys, "argv", args + ["--run-id", run["run_id"], "--minutes", "120"]
        )
        run_codex.main()
        assert len(observed) == 2 and observed[0] == observed[1]
        status = httpx.get(
            server.base_url + "/api/runs/" + run["run_id"] + "/status"
        ).json()
        assert status["total_tool_calls"] == 2 and not status["is_done"]
        assert observed[0] not in capsys.readouterr().out
    finally:
        server.stop()


def test_codex_optional_time_limit(monkeypatch):
    monkeypatch.setattr(
        run_codex,
        "codex_command",
        lambda url: [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    start = time.monotonic()
    run_codex.run_codex("unused", "test", {}, 0.2)
    assert time.monotonic() - start < 5


def test_rejects_api_login_before_creating_run(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 0, "", "Logged in using an API key"
        ),
    )
    monkeypatch.setattr(sys, "argv", ["run_codex.py"])
    monkeypatch.setattr(
        run_codex, "request", lambda *a: pytest.fail("unexpected request")
    )
    with pytest.raises(SystemExit, match="ChatGPT"):
        run_codex.main()
