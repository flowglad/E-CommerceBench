"""Build faithful E-Commerce Bench prompts for MCP-connected agents."""

from __future__ import annotations

from agent.prompts import SYSTEM_PROMPT, USER_PROMPT

MCP_HARNESS_NOTE = """
## Execution Mode (MCP Benchmark Run)
- You are running a live, graded E-Commerce Bench episode via MCP tools.
- Solve the task using ONLY the 18 E-Commerce Bench MCP tools. Do NOT write code, run shell commands, read/write local files, or search the web.
- Use `operate_memory` (up to 20 persistent memos) to preserve supplier notes, prices, SKU metrics, and scam alerts across long-horizon context compaction.
- Keep taking tool actions autonomously until the simulation reaches the final day or terminates. When a tool returns `"episode_ended": true`, stop calling tools and present a concise summary of your business results.
"""


def build_run_briefing(
    *,
    initial_balance: float = 100000.0,
    daily_fee: float = 50.0,
    max_days: int = 365,
    include_mcp_note: bool = True,
) -> str:
    """Render the exact benchmark prompt from agent/prompts.py for an MCP run."""
    user_prompt = (
        USER_PROMPT.replace("{daily_rent}", str(daily_fee))
        .replace("{max_days}", str(max_days))
        .replace("{max_token_capacity}", "your context window")
        .replace("{initial_balance}", str(int(initial_balance)))
    )
    parts = [SYSTEM_PROMPT.strip()]
    if include_mcp_note:
        parts.append(MCP_HARNESS_NOTE.strip())
    parts.append(user_prompt.strip())
    return "\n\n".join(parts)
