@echo off
REM =============================================================================
REM  Start the LLM gateway (single service) + the management console.
REM
REM  Architecture note: the gateway is ONE process with TWO faces --
REM      business  /v1/*        API Key auth, for business systems
REM      admin     /admin/v1/*  admin token + source allowlist, for the console
REM  The console is a SEPARATE frontend project, not served by the gateway:
REM  SSE long connections should not share a deployment unit with static assets.
REM
REM  Usage:
REM      scripts\start-all.cmd              start both
REM      scripts\start-all.cmd gateway      gateway only
REM      scripts\start-all.cmd console      console only
REM
REM  Config: the gateway reads .env by itself (see gateway/envfile.py).
REM  The console dev server also reads .env to pick the proxy target
REM  (GW_ADMIN_PORT, so it follows the admin port automatically).
REM
REM  Deps: ..\.venv (fastapi/uvicorn/httpx/cryptography) or system Python
REM        web\node_modules (pnpm install / npm install inside web\)
REM
REM  !! THIS FILE IS INTENTIONALLY ASCII-ONLY !!
REM  cmd.exe parses .cmd files using the OEM codepage (936/GBK on zh-CN Windows).
REM  A UTF-8 Chinese character is 3 bytes; decoded as GBK those bytes can turn
REM  into stray ASCII characters (including & | > <) and split the command line,
REM  which breaks the script in confusing ways. Chinese docs live in README.md
REM  and docs\ instead.
REM =============================================================================
setlocal
cd /d "%~dp0.."

set "PY=%~dp0..\.venv\Scripts\python.exe"
if exist "%PY%" goto :py_ready
where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Create .venv and install requirements.txt first.
  exit /b 1
)
set "PY=python"
:py_ready
set TARGET=%1
if "%TARGET%"=="" set TARGET=all

REM Force UTF-8 for Python's stdio. Without this, on zh-CN Windows a REDIRECTED
REM stdout is encoded with the locale codepage (GBK), so `... > var\log\gateway.log`
REM produces a GBK log file -- mixed with uvicorn's ASCII lines and unreadable by
REM any UTF-8 tool. Observed for real: the startup line became mojibake.
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

if "%TARGET%"=="all" goto :start_all
if "%TARGET%"=="gateway" goto :start_gateway
if "%TARGET%"=="console" goto :start_console
echo Unknown argument: %TARGET%  ^(use: gateway / console / empty^)
exit /b 1

:start_gateway
echo [gateway] business http://127.0.0.1:8001/v1   admin http://127.0.0.1:8001/admin/v1
echo           API docs http://127.0.0.1:8001/docs
echo           Ports come from .env ^(GW_PORT / GW_ADMIN_PORT^).
"%PY%" -m uvicorn gateway.main:app --host 127.0.0.1 --port 8001
goto :eof

:start_console
echo [console] http://127.0.0.1:5175
cd web
if not exist node_modules (
  echo [ERROR] web\node_modules not found. Run: pnpm install  ^(or npm install^)
  exit /b 1
)
call node_modules\.bin\vite.cmd --host 127.0.0.1 --port 5175
goto :eof

:start_all
echo Starting gateway and console in two new windows ...
start "llm-gateway-8001" cmd /k ""%PY%" -m uvicorn gateway.main:app --host 127.0.0.1 --port 8001"
timeout /t 3 /nobreak >nul
start "llm-console-5175" cmd /k "cd web && node_modules\.bin\vite.cmd --host 127.0.0.1 --port 5175"
echo.
echo Console:  http://127.0.0.1:5175
echo Gateway:  http://127.0.0.1:8001/health
echo.
echo The one-time super admin password is printed ONCE in the gateway window
echo ^(title: llm-gateway-8001^). If you missed it:
echo     python tools\reset_admin_password.py --username admin
goto :eof
