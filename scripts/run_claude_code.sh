#!/usr/bin/env bash
set -euo pipefail

# One-command launcher to run Claude Code against a fresh (or existing)
# E-Commerce Bench MCP run in strict pure-eval mode (ONLY the 18 MCP tools).
#
# Usage:
#   ./scripts/run_claude_code.sh                         # 365-day pure run on localhost:8000
#   ./scripts/run_claude_code.sh --max-days 10           # 10-day smoke test
#   ./scripts/run_claude_code.sh --server https://...    # against hosted cloud server
#   ./scripts/run_claude_code.sh --run-id run_abc123     # attach/resume existing run
#   ./scripts/run_claude_code.sh --interactive           # open interactive Claude Code TUI

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVER_URL="${ECBENCH_SERVER_URL:-http://localhost:8000}"
AGENT_LABEL="claude-code"
EVAL_MODE="pure"
MAX_DAYS="365"
INITIAL_BALANCE="100000"
MAX_TOOL_CALLS=""
RUN_ID=""
MODEL_FLAG=""
INTERACTIVE="0"
USE_STOP_HOOK="1"
EXTRA_CLAUDE_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server) SERVER_URL="$2"; shift 2 ;;
    --agent-label) AGENT_LABEL="$2"; shift 2 ;;
    --mode) EVAL_MODE="$2"; shift 2 ;;
    --max-days) MAX_DAYS="$2"; shift 2 ;;
    --initial-balance) INITIAL_BALANCE="$2"; shift 2 ;;
    --max-tool-calls) MAX_TOOL_CALLS="$2"; shift 2 ;;
    --run-id) RUN_ID="$2"; shift 2 ;;
    --model) MODEL_FLAG="$2"; shift 2 ;;
    --interactive) INTERACTIVE="1"; shift ;;
    --no-stop-hook) USE_STOP_HOOK="0"; shift ;;
    --) shift; EXTRA_CLAUDE_ARGS+=("$@"); break ;;
    -h|--help)
      sed -n '4,14p' "$0"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

SERVER_URL="${SERVER_URL%/}"
AUTH_HEADER=()
if [[ -n "${ECBENCH_API_KEY:-}" ]]; then
  AUTH_HEADER=(-H "Authorization: Bearer ${ECBENCH_API_KEY}")
fi

if [[ -z "${RUN_ID}" ]]; then
  PAYLOAD=$(python3 -c "
import json, sys
body = {
    'agent_label': sys.argv[1],
    'eval_mode': sys.argv[2],
    'max_days': int(sys.argv[3]),
    'initial_balance': float(sys.argv[4]),
}
if sys.argv[5]:
    body['max_tool_calls'] = int(sys.argv[5])
print(json.dumps(body))
" "${AGENT_LABEL}" "${EVAL_MODE}" "${MAX_DAYS}" "${INITIAL_BALANCE}" "${MAX_TOOL_CALLS}")

  CREATE_RESP=$(curl -fsS -X POST "${SERVER_URL}/api/runs" \
    -H "Content-Type: application/json" \
    "${AUTH_HEADER[@]}" \
    -d "${PAYLOAD}")

  RUN_ID=$(python3 -c "import json,sys; print(json.loads(sys.stdin.read())['run_id'])" <<< "${CREATE_RESP}")
  MCP_URL=$(python3 -c "import json,sys; print(json.loads(sys.stdin.read())['mcp_url'])" <<< "${CREATE_RESP}")
else
  RUN_RESP=$(curl -fsS "${SERVER_URL}/api/runs/${RUN_ID}" "${AUTH_HEADER[@]}")
  MCP_URL=$(python3 -c "import json,sys; print(json.loads(sys.stdin.read())['mcp_url'])" <<< "${RUN_RESP}")
fi

TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/ecbench-${RUN_ID}-XXXXXX")
STREAM_PID=""
cleanup() {
  if [[ -n "${STREAM_PID}" ]]; then
    kill "${STREAM_PID}" 2>/dev/null || true
  fi
  rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

MCP_CONFIG_FILE="${TMP_DIR}/mcp-config.json"
curl -fsS "${SERVER_URL}/api/runs/${RUN_ID}/mcp-config" "${AUTH_HEADER[@]}" > "${MCP_CONFIG_FILE}"

PROMPT_FILE="${TMP_DIR}/prompt.txt"
curl -fsS "${SERVER_URL}/api/runs/${RUN_ID}/prompt" "${AUTH_HEADER[@]}" > "${PROMPT_FILE}"

CLAUDE_CMD=(
  claude
  --strict-mcp-config
  --mcp-config "${MCP_CONFIG_FILE}"
  --dangerously-skip-permissions
  --allowedTools "mcp__ecommerce-bench__*"
)

if [[ "${EVAL_MODE}" == "pure" ]]; then
  # Pure eval mode: disable ALL built-in Claude Code tools (Bash, Read, Write, WebSearch, etc.)
  # so the agent can ONLY act through the 18 E-Commerce Bench MCP tools.
  CLAUDE_CMD+=(--tools "")
fi

if [[ -n "${MODEL_FLAG}" ]]; then
  CLAUDE_CMD+=(--model "${MODEL_FLAG}")
fi

SETTINGS_FILE="${TMP_DIR}/settings.json"
python3 -c "
import json, sys
run_id, server_url, script_dir, use_hook = sys.argv[1:5]
settings = {
    'permissions': {
        'allow': ['mcp__ecommerce-bench__*'],
    },
}
if use_hook == '1':
    hook_cmd = f'ECBENCH_RUN_ID={run_id} ECBENCH_STATUS_URL={server_url}/api/runs/{run_id}/status python3 {script_dir}/claude_stop_hook.py'
    settings['hooks'] = {
        'Stop': [
            {
                'hooks': [
                    {
                        'type': 'command',
                        'command': hook_cmd,
                    }
                ]
            }
        ]
    }
print(json.dumps(settings, indent=2))
" "${RUN_ID}" "${SERVER_URL}" "${SCRIPT_DIR}" "${USE_STOP_HOOK}" > "${SETTINGS_FILE}"
CLAUDE_CMD+=(--settings "${SETTINGS_FILE}")

if [[ ${#EXTRA_CLAUDE_ARGS[@]} -gt 0 ]]; then
  CLAUDE_CMD+=("${EXTRA_CLAUDE_ARGS[@]}")
fi

echo "================================================================"
echo "E-Commerce Bench Run Ready"
echo "  Run ID   : ${RUN_ID}"
echo "  Eval Mode: ${EVAL_MODE}"
echo "  MCP URL  : ${MCP_URL}"
echo "  Results  : ${SERVER_URL}/api/runs/${RUN_ID}/results"
echo "  Plot PNG : ${SERVER_URL}/api/runs/${RUN_ID}/plot.png"
echo "================================================================"

WORK_DIR="${TMP_DIR}/workspace"
mkdir -p "${WORK_DIR}"

if [[ "${INTERACTIVE}" == "1" ]]; then
  echo "Launching interactive Claude Code session..."
  echo "(Tip: paste or invoke the MCP prompt 'ecommerce_bench_briefing' to start!)"
  cd "${WORK_DIR}"
  exec "${CLAUDE_CMD[@]}"
else
  # Stream live tool-call telemetry from the server's SSE endpoint so the
  # terminal shows real-time progress while `claude -p` runs.
  (
    curl -sN "${SERVER_URL}/api/runs/${RUN_ID}/stream" "${AUTH_HEADER[@]}" 2>/dev/null \
    | python3 -u -c '
import json, sys
for line in sys.stdin:
    if not line.startswith("data: "):
        continue
    try:
        evt = json.loads(line[6:])
    except Exception:
        continue
    t = evt.get("type")
    if t == "tool_call":
        day = evt.get("sim_day", 0)
        sim_time = evt.get("sim_time", "")
        seq = evt.get("seq", 0)
        tool = evt.get("tool_name", "")
        bank = evt.get("bank_balance", 0.0)
        total = evt.get("total_balance", 0.0)
        err = " [ERR]" if evt.get("is_error") else ""
        print(
            f"[Day {day:>3} | {sim_time}] #{seq:<4} {tool:<22} "
            f"bank=¥{bank:>10,.2f} total=¥{total:>10,.2f}{err}",
            flush=True,
        )
    elif t == "finalized":
        h = evt.get("headline") or {}
        st = evt.get("status")
        fday = h.get("final_day")
        fbal = h.get("final_balance", 0.0)
        mult = h.get("asset_multiplier")
        print(
            f"[DONE] status={st} day={fday} final=¥{fbal:,.2f} ({mult}x)",
            flush=True,
        )
'
  ) &
  STREAM_PID=$!

  PROMPT_TEXT="$(cat "${PROMPT_FILE}")"
  (cd "${WORK_DIR}" && "${CLAUDE_CMD[@]}" -p "${PROMPT_TEXT}")

  kill "${STREAM_PID}" 2>/dev/null || true
  STREAM_PID=""

  echo ""
  echo "================================================================"
  echo "Fetching final grade for ${RUN_ID}..."
  curl -fsS -X POST "${SERVER_URL}/api/runs/${RUN_ID}/finalize" \
    -H "Content-Type: application/json" \
    "${AUTH_HEADER[@]}" \
    -d '{"reason":"claude_code_session_ended"}' \
    | python3 -c "
import json, sys
d = json.loads(sys.stdin.read())
h = (d.get('grade') or {}).get('headline') or {}
print(json.dumps(h, indent=2))
"
  echo "Full results JSON : ${SERVER_URL}/api/runs/${RUN_ID}/results"
  echo "Daily balance PNG : ${SERVER_URL}/api/runs/${RUN_ID}/plot.png"
  echo "================================================================"
fi
