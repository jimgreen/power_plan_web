#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export POWER_PLAN_MCP_TRANSPORT="${POWER_PLAN_MCP_TRANSPORT:-streamable-http}"
export POWER_PLAN_MCP_HOST="${POWER_PLAN_MCP_HOST:-127.0.0.1}"
export POWER_PLAN_MCP_PORT="${POWER_PLAN_MCP_PORT:-8867}"
export POWER_PLAN_API_URL="${POWER_PLAN_API_URL:-http://127.0.0.1:8866}"

DAEMON_ARGS=(--daemon)
if [[ "${POWER_PLAN_MCP_TRANSPORT}" == "stdio" ]]; then
  DAEMON_ARGS=()
fi
prev_arg=""
for arg in "$@"; do
  if [[ "${prev_arg}" == "--transport" && "${arg}" == "stdio" ]]; then
    DAEMON_ARGS=()
  elif [[ "${arg}" == "--foreground" || "${arg}" == "--transport=stdio" ]]; then
    DAEMON_ARGS=()
  fi
  prev_arg="${arg}"
done

if [[ -x ../venv/bin/python ]]; then
  exec ../venv/bin/python mcp_server.py "${DAEMON_ARGS[@]}" "$@"
elif [[ -x .venv/bin/python ]]; then
  exec .venv/bin/python mcp_server.py "${DAEMON_ARGS[@]}" "$@"
elif command -v python3.11 >/dev/null 2>&1; then
  exec python3.11 mcp_server.py "${DAEMON_ARGS[@]}" "$@"
else
  exec python3 mcp_server.py "${DAEMON_ARGS[@]}" "$@"
fi
