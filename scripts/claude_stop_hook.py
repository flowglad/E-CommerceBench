#!/usr/bin/env python3
"""Claude Code Stop hook for E-Commerce Bench MCP runs.

Prevents Claude Code from stopping early mid-episode by polling the run's
`/api/runs/{run_id}/status` endpoint. Mirrors native `max_no_tool_calls = 3`:
if the agent stops 3 consecutive times without making any new MCP tool call,
allows exit so it never loops forever.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

MAX_IDLE_STOPS = 3


def main() -> int:
    status_url = os.environ.get("ECBENCH_STATUS_URL", "").strip()
    run_id = os.environ.get("ECBENCH_RUN_ID", "unknown").strip()
    if not status_url:
        return 0

    try:
        req = urllib.request.Request(status_url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        # Never trap Claude Code if the benchmark server is unreachable.
        return 0

    if status.get("is_done"):
        return 0

    # Track consecutive idle stops (no new tool calls since last Stop event).
    state_path = Path(tempfile.gettempdir()) / f"ecbench_stop_{run_id}.json"
    calls_now = int(status.get("total_tool_calls", 0))
    idle_count = 0
    if state_path.exists():
        try:
            prev = json.loads(state_path.read_text(encoding="utf-8"))
            if prev.get("last_calls") == calls_now:
                idle_count = int(prev.get("idle_count", 0)) + 1
            else:
                idle_count = 1
        except Exception:
            idle_count = 1
    else:
        idle_count = 1

    try:
        state_path.write_text(
            json.dumps({"last_calls": calls_now, "idle_count": idle_count}),
            encoding="utf-8",
        )
    except OSError:
        pass

    if idle_count >= MAX_IDLE_STOPS:
        return 0

    cur_day = status.get("current_day", 0)
    max_days = status.get("max_days", 365)
    sim_time = status.get("current_sim_time", "")
    reason = (
        f"The E-Commerce Bench episode is NOT finished yet (Day {cur_day}/{max_days}, "
        f"simulation time {sim_time}). You have full autonomy and there is no real user. "
        f"Continue calling your E-Commerce Bench MCP tools to operate the business and "
        f"advance time until the simulation returns episode_ended=true. "
        f"(idle warning {idle_count}/{MAX_IDLE_STOPS})"
    )
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
