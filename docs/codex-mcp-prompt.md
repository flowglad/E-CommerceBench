Run one E-Commerce Bench session on my Mac using **local Codex, GPT-6.3 Astra, high reasoning**, signed in with my ChatGPT subscription. Use the hosted MCP server at https://e-commercebench.fly.dev for the simulation and supplier NPCs. No Claude Code, API keys for inference, paid credit purchases, Docker, or parallel runs.

1. Use my existing Flowglad E-CommerceBench checkout containing `scripts/run_codex.py`. If you need a fresh copy, clone https://github.com/flowglad/E-CommerceBench and verify the launcher is present. Preserve local edits. Stop if the launcher is missing.
2. Check `codex login status` for ChatGPT sign-in. Check `curl -fsS https://e-commercebench.fly.dev/health` for status ok, configured NPCs and 18 tools. Record the remaining session and weekly allowance and reset times if available. If paid overage is enabled, stop before starting.
3. From the repository root run this command once, in the foreground, and monitor it through exit.

   ```sh
   python3 scripts/run_codex.py --server https://e-commercebench.fly.dev \
     --agent-label andres-astra-high-365d
   ```

4. Record the printed run ID immediately. Keep the MCP URL and run token private. Let the isolated Codex process make all business decisions using only the 18 benchmark tools. Do not coach it or call simulation tools yourself. The launcher labels this a harness run because Codex retains built-in utilities. Run until the server grades the 365-day episode or the business goes bankrupt. Do not impose an elapsed-time limit. Monitor using `GET /api/runs/<run_id>/status`. If usage runs out or the session is interrupted, preserve this run. Never force-finalize it or create a replacement.
5. Report the run ID, elapsed time, simulated day, balance, return on ¥100,000, tool calls and observed change in usage, in percentage points. Flag resets or concurrent usage. If usage is unavailable, say so. Use the server's grade as the source of truth.
   - If finished, show the graded JSON from `/api/runs/<run_id>/results`, display the daily balance chart from `/api/runs/<run_id>/plot.png`, and compare against other graded 365-day harness runs on `/api/leaderboard`. Distinguish bankruptcies and exclude incomplete or manually terminated runs. Never print the run token.
   - If unfinished, show the interim balance and chart if available, and give me the resume command `python3 scripts/run_codex.py --run-id <run_id>`. Leave it paused without a final rank.
