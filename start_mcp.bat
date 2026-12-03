@echo off
setlocal
cd /d "%~dp0"
if "%POWER_PLAN_MCP_TRANSPORT%"=="" set POWER_PLAN_MCP_TRANSPORT=streamable-http
if "%POWER_PLAN_MCP_HOST%"=="" set POWER_PLAN_MCP_HOST=127.0.0.1
if "%POWER_PLAN_MCP_PORT%"=="" set POWER_PLAN_MCP_PORT=8867
if "%POWER_PLAN_API_URL%"=="" set POWER_PLAN_API_URL=http://127.0.0.1:8866
python mcp_server.py %*
