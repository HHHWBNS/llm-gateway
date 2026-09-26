@echo off
REM =============================================================================
REM  Local gate: run everything that must pass before committing.
REM
REM  Usage (from the llm-gateway directory):
REM      scripts\check-all.cmd             checks that need no external services
REM      scripts\check-all.cmd --full      also run the end-to-end suites
REM
REM  Why this exists: 84 e2e + 16 port-isolation + 19 unit checks used to depend on
REM  someone remembering to run them. Missing one means "the version that passed"
REM  was never actually verified. This script IS the CI definition; local and CI
REM  run the same commands.
REM
REM  --full needs Redis on 127.0.0.1:6379 and MySQL per .env, plus
REM  MYSQL_ROOT_PASSWORD to prepare/clean the throwaway test database.
REM
REM  Step 6 always starts a real service against the REAL .env database, so port
REM  8001 must be free. It passes GW_BOOTSTRAP_ADMIN_ENABLED=false, so it does not
REM  create an admin account.
REM
REM  !! THIS FILE IS INTENTIONALLY ASCII-ONLY !!
REM  cmd.exe parses .cmd files with the OEM codepage (936/GBK on zh-CN Windows);
REM  UTF-8 Chinese bytes get split and can inject stray ASCII characters that
REM  break the parser. Chinese docs live in README.md and docs\.
REM =============================================================================
setlocal
cd /d "%~dp0.."

set PY=..\erp-agent\.venv\Scripts\python.exe
if not exist "%PY%" set PY=python

REM UTF-8 stdio, otherwise a redirected log on zh-CN Windows comes out as GBK
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

set FULL=0
if "%~1"=="--full" set FULL=1

set FAILED=0

echo ============================================================
echo   [1/8] Python syntax compile
echo ============================================================
"%PY%" -c "import pathlib,py_compile; [py_compile.compile(str(p), doraise=True) for p in pathlib.Path('.').rglob('*.py') if not any(x in p.parts for x in ('.venv','node_modules','__pycache__'))]; print('compile ok')"
if errorlevel 1 set FAILED=1

echo.
echo ============================================================
echo   [2/8] Unit tests (rate limit + metric/alert + schema contracts)
echo ============================================================
"%PY%" -m pytest tests -q
if errorlevel 1 set FAILED=1

echo.
echo ============================================================
echo   [3/8] SQL placeholder translation boundary
echo ============================================================
"%PY%" tools\check_placeholder_translation.py
if errorlevel 1 set FAILED=1

echo.
echo ============================================================
echo   [4/8] File encoding health (incl. .cmd ASCII-only rule)
echo ============================================================
"%PY%" tools\check_encoding_health.py
if errorlevel 1 set FAILED=1

echo.
echo ============================================================
echo   [5/8] Admin-port isolation (16 checks, no Redis/MySQL needed)
echo ============================================================
"%PY%" tools\verify_admin_port.py
if errorlevel 1 set FAILED=1

echo.
echo ============================================================
echo   [6/8] Config effectiveness (starts a real service, reads /health)
echo ============================================================
"%PY%" tools\verify_config.py
if errorlevel 1 set FAILED=1

echo.
echo ============================================================
echo   [7/8] Frontend type check (needs web\node_modules)
echo ============================================================
if exist "web\node_modules\vue-tsc" (
  pushd web
  call node_modules\.bin\vue-tsc.cmd --noEmit
  if errorlevel 1 set FAILED=1
  popd
) else (
  echo   [SKIP] web\node_modules missing ^(run pnpm install inside web\^)
)

echo.
echo ============================================================
echo   [8/9] Console render in a real browser (needs Edge/Chrome)
echo ============================================================
"%PY%" tools\verify_console_render.py --out var\shots
if errorlevel 2 (
  echo   [SKIP] no browser found -- this check cannot be replaced any other way
) else (
  if errorlevel 1 set FAILED=1
)

echo.
echo ============================================================
echo   [9/9] Console interactions (click probe + import in a browser)
echo ============================================================
"%PY%" tools\verify_console_actions.py
if errorlevel 2 (
  echo   [SKIP] no browser found
) else (
  if errorlevel 1 set FAILED=1
)

if "%FULL%"=="1" (
  echo.
  echo ============================================================
  echo   [full] End-to-end on SQLite ^(needs Redis^)
  echo ============================================================
  "%PY%" tools\verify_gateway.py
  if errorlevel 1 set FAILED=1

  echo.
  echo ============================================================
  echo   [full] End-to-end on MySQL ^(per .env^)
  echo ============================================================
  "%PY%" tools\verify_gateway.py --mysql
  if errorlevel 1 set FAILED=1
  "%PY%" tools\mysql_cleanup.py --apply
)

echo.
echo ============================================================
if "%FAILED%"=="0" (
  echo   ALL PASSED
) else (
  echo   FAILURES PRESENT -- see output above
)
echo ============================================================
exit /b %FAILED%
