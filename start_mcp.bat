@echo off
setlocal
cd /d "%~dp0"
if "%POWER_PLAN_MCP_TRANSPORT%"=="" set POWER_PLAN_MCP_TRANSPORT=streamable-http
if "%POWER_PLAN_MCP_HOST%"=="" set POWER_PLAN_MCP_HOST=127.0.0.1
if "%POWER_PLAN_MCP_PORT%"=="" set POWER_PLAN_MCP_PORT=8867
if "%POWER_PLAN_API_URL%"=="" set POWER_PLAN_API_URL=http://127.0.0.1:8866
if exist "%~dp0..\venv\Scripts\python.exe" (
  "%~dp0..\venv\Scripts\python.exe" mcp_server.py %*
  exit /b %errorlevel%
)
if exist "%~dp0.venv\Scripts\python.exe" (
  "%~dp0.venv\Scripts\python.exe" mcp_server.py %*
  exit /b %errorlevel%
)
py -3.11 --version >nul 2>&1
if %errorlevel%==0 (
  py -3.11 mcp_server.py %*
  exit /b %errorlevel%
)
python mcp_server.py %*
