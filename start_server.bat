@echo off
setlocal
cd /d "%~dp0"
if not defined POWER_PLAN_LOCAL_AUTH_BYPASS set "POWER_PLAN_LOCAL_AUTH_BYPASS=1"
set "DAEMON_FLAG=--daemon"
:check_args
if "%~1"=="" goto run_server
if /I "%~1"=="--foreground" set "DAEMON_FLAG="
shift
goto check_args
:run_server
if exist "%~dp0..\venv\Scripts\python.exe" (
  "%~dp0..\venv\Scripts\python.exe" server.py --host 127.0.0.1 --port 8866 %DAEMON_FLAG% %*
  exit /b %errorlevel%
)
if exist "%~dp0.venv\Scripts\python.exe" (
  "%~dp0.venv\Scripts\python.exe" server.py --host 127.0.0.1 --port 8866 %DAEMON_FLAG% %*
  exit /b %errorlevel%
)
py -3.11 --version >nul 2>&1
if %errorlevel%==0 (
  py -3.11 server.py --host 127.0.0.1 --port 8866 %DAEMON_FLAG% %*
  exit /b %errorlevel%
)
python server.py --host 127.0.0.1 --port 8866 %DAEMON_FLAG% %*
