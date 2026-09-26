@echo off
REM =============================================================================
REM  Register the gateway as a Windows service (via NSSM) with auto-restart.
REM
REM  Why: scripts\start-all.cmd is a DEVELOPMENT launcher -- it opens a cmd window
REM  running uvicorn. Close the window and the service dies; if the process
REM  crashes nothing restarts it. To run this on a machine long-term you need a
REM  service host.
REM
REM  Prereqs:
REM    1. Download NSSM (https://nssm.cc) and put nssm.exe on PATH
REM       (or edit the NSSM variable below)
REM    2. Make sure .env is ready (database, admin allowlist, token secret)
REM
REM  Usage (cmd as Administrator):
REM     deploy\nssm\install-service.cmd
REM     deploy\nssm\install-service.cmd --uninstall
REM
REM  Note: NSSM is only "service host + auto restart". It does NOT do in-process
REM  multi-instance. Do NOT add --workers here -- see the note at the end.
REM
REM  !! THIS FILE IS INTENTIONALLY ASCII-ONLY !!
REM  cmd.exe parses .cmd files with the OEM codepage (936/GBK on zh-CN Windows).
REM  UTF-8 Chinese bytes can decode into stray ASCII characters (including
REM  & | > <) that split the command line and break the parser. Chinese docs live
REM  in README.md and docs\.
REM =============================================================================
setlocal
cd /d "%~dp0..\.."

set SERVICE=llm-gateway
set PY=%~dp0..\..\..\erp-agent\.venv\Scripts\python.exe
set NSSM=nssm

if "%~1"=="--uninstall" goto :uninstall

where %NSSM% >nul 2>nul
if errorlevel 1 (
  echo [ERROR] nssm.exe not found. Download from https://nssm.cc and add to PATH.
  exit /b 1
)
if not exist "%PY%" (
  echo [ERROR] Python not found: %PY%
  echo         Edit the PY variable in this script, or create a venv inside the project.
  exit /b 1
)
if not exist ".env" (
  echo [ERROR] No .env in the project root -- copy .env.example and fill it in first.
  exit /b 1
)

echo [1/4] Registering service %SERVICE%
%NSSM% install %SERVICE% "%PY%" "-m uvicorn gateway.main:app --host 0.0.0.0 --port 8001"
%NSSM% set %SERVICE% AppDirectory "%~dp0..\.."
%NSSM% set %SERVICE% DisplayName "LLM Gateway"
%NSSM% set %SERVICE% Description "OpenAI-compatible LLM gateway: /v1 business + /admin/v1 admin"

echo [2/4] Auto restart on crash (throttled, so a crash loop cannot flood the log)
%NSSM% set %SERVICE% AppExit Default Restart
%NSSM% set %SERVICE% AppRestartDelay 3000
%NSSM% set %SERVICE% AppThrottle 5000

echo [3/4] Give it time to flush the audit queue on stop (SSE long connections need it)
%NSSM% set %SERVICE% AppStopMethodConsole 30000
%NSSM% set %SERVICE% AppStopMethodWindow 30000

echo [4/4] Log to file (NSSM rotates by size)
if not exist "var\log" mkdir "var\log"
%NSSM% set %SERVICE% AppStdout "%~dp0..\..\var\log\gateway.log"
%NSSM% set %SERVICE% AppStderr "%~dp0..\..\var\log\gateway.log"
%NSSM% set %SERVICE% AppRotateFiles 1
%NSSM% set %SERVICE% AppRotateBytes 10485760

REM Force UTF-8 stdio: this service redirects stdout to a file, and on zh-CN
REM Windows Python would otherwise encode it with the locale codepage (GBK),
REM producing a GBK log file that UTF-8 tools cannot read (seen for real).
%NSSM% set %SERVICE% AppEnvironmentExtra PYTHONIOENCODING=utf-8 PYTHONUTF8=1

echo.
echo Installed.  Start: net start %SERVICE%
echo             Stop:  net stop %SERVICE%
echo             Remove: %~nx0 --uninstall
echo.
echo The one-time super admin password appears in var\log\gateway.log (printed once).
echo.
echo NOTE: there is deliberately NO --workers here.
echo   * every worker runs the app lifespan, so background jobs
echo     (billing rollup / alerts / log retention) would run N times;
echo   * the 2nd worker fails to bind GW_ADMIN_PORT, causing a crash-restart loop.
echo   To scale out, add a Redis lock to those background jobs first (docs/KNOWN-GAPS.md G8).
goto :eof

:uninstall
%NSSM% stop %SERVICE% >nul 2>nul
%NSSM% remove %SERVICE% confirm
echo Removed %SERVICE%.
goto :eof
