# E-Commerce Bench — Hosted MCP Server

Run full, uncompromised 365-day E-Commerce Bench evaluations against **Claude Code** (or any Streamable HTTP MCP client) with per-run MCP URLs, durable checkpointing, automatic grading, and native balance plots.

## Quickstart (Localhost with Docker)

1. Export an OpenAI key (used only by the supplier NPC dialogue renderer, `gpt-4o-mini`; all prices come from the deterministic negotiation kernel):

```bash
export OPENAI_API_KEY=sk-...
docker compose up --build
```

The server starts on `http://localhost:8000` (interactive OpenAPI docs at `http://localhost:8000/docs`).

### Or run directly without Docker (using `uv`)

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements-server.txt
OPENAI_API_KEY=sk-... .venv/bin/python -m mcp_server
```

---

## Running Codex with a ChatGPT subscription

Use the [copyable Codex prompt](docs/codex-mcp-prompt.md) or run the following from the checkout with Python 3 and the Codex CLI (tested with 0.178.0 on macOS). Check that `codex login status` shows ChatGPT and that paid overage is off. This consumes normal Codex usage. By default the launcher has no time limit. Pass `--minutes N` only if you want to stop the session after a specific duration.

```bash
python3 scripts/run_codex.py
```

The launcher starts a 365-day GPT-6.3 Astra episode at high effort. It verifies the run briefing and tool names, uses an empty read-only workspace and disables shell, web search, apps and plugins. Codex still has built-in utilities, so the leaderboard records `harness`. The agent is instructed to use only the benchmark tools.

Keep the printed run ID. After an interruption, wait for any in-flight supplier call to settle, then use `python3 scripts/run_codex.py --run-id <run_id>` to continue. This starts a new Codex context with the same server state and saved memos. The server grades completed episodes automatically. Treat a mid-run balance as provisional.

## Running Claude Code Against a Fresh Episode

### One-command Pure Eval (Recommended)

This creates a fresh run, locks Claude Code down to **ONLY the 18 E-Commerce Bench MCP tools** (`--tools "" --strict-mcp-config`), attaches a Stop hook so Claude Code doesn't quit early before Day 365, and prints the final grade when done:

```bash
# Quick 10-day smoke test
./scripts/run_claude_code.sh --max-days 10 --agent-label claude-code-smoke

# Full 365-day pure evaluation
./scripts/run_claude_code.sh --max-days 365 --agent-label claude-code-opus
```

### Connecting Manually in Interactive Claude Code

1. Create a fresh run:

```bash
curl -s -X POST http://localhost:8000/api/runs \
  -H "Content-Type: application/json" \
  -d '{"agent_label": "claude-code", "eval_mode": "pure", "max_days": 365}' | jq .
```

2. Grab the returned `mcp_url` (`http://localhost:8000/mcp/<run_token>`) and add it to Claude Code:

```bash
claude mcp add --transport http ecommerce-bench http://localhost:8000/mcp/<run_token>
```

Or launch with strict tool lockdown using the generated config:

```bash
./scripts/run_claude_code.sh --run-id <run_id> --interactive
```

---

## Control Plane API

| Endpoint | Description |
|---|---|
| `GET /health` | Health check + NPC key status |
| `POST /api/runs` | Create a fresh isolated run → returns `run_id`, `mcp_url`, `mcp_config`, `prompt` |
| `GET /api/runs` | List all runs |
| `GET /api/runs/{run_id}` | Run summary & live state |
| `GET /api/runs/{run_id}/status` | Lightweight status (used by Claude Code Stop hook) |
| `GET /api/runs/{run_id}/results` | Full graded scorecard + daily balances + negotiation/fraud/return/fulfilment breakdowns |
| `GET /api/runs/{run_id}/tool-calls` | Paginated tool-call audit log |
| `GET /api/runs/{run_id}/chatbox` | Per-supplier negotiation transcripts |
| `GET /api/runs/{run_id}/plot.png` | Native daily balance PNG curve |
| `GET /api/runs/{run_id}/stream` | Live SSE event stream |
| `POST /api/runs/{run_id}/finalize` | Force-finalize & grade an in-progress run |
| `GET /api/leaderboard` | Graded runs alongside the 21 baseline models from `README.md` |
| `/mcp/{run_token}` | **Data plane**: Streamable HTTP MCP endpoint exposing ONLY the 18 benchmark tools |

---

## Hosting in the Cloud (Railway / Fly.io)

Because each episode runs 1,000–3,700 sequential stateful tool calls over 1–4 hours and persists SQLite + checkpoints on disk, host the container on a stateful container platform rather than stateless serverless functions (e.g. Vercel):

* **Railway**: Connect `flowglad/E-CommerceBench` → auto-detects `Dockerfile` → attach a 1 GB Volume mounted at `/data` → set `OPENAI_API_KEY` (and optional `ECBENCH_API_KEY`, `ECBENCH_PUBLIC_URL=https://<your-app>.up.railway.app`).
* **Fly.io**: `fly launch --no-deploy`, add a 1 GB volume mounted at `/data`, `fly secrets set OPENAI_API_KEY=...`, `fly deploy`.
* Point teammates at your hosted URL with `./scripts/run_claude_code.sh --server https://<your-host>`.
