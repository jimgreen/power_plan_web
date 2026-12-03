#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export POWER_PLAN_MCP_TRANSPORT="${POWER_PLAN_MCP_TRANSPORT:-streamable-http}"
export POWER_PLAN_MCP_HOST="${POWER_PLAN_MCP_HOST:-127.0.0.1}"
export POWER_PLAN_MCP_PORT="${POWER_PLAN_MCP_PORT:-8867}"
export POWER_PLAN_API_URL="${POWER_PLAN_API_URL:-http://127.0.0.1:8866}"
exec python3 mcp_server.py "$@"
