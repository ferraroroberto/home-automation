@echo off
chcp 65001 >nul
REM ============================================================================
REM  WEBAPP - the FastAPI + PWA control dashboard (the product).
REM  Where it listens (host, HTTPS, certificate) comes from src\remote_bind.py
REM  through app.webapp.bind: remote access is on unless webapp_config turns it
REM  off, and the app stays on this PC until a password is set.
REM  Daily use is via the tray; this bat (in scripts\) is dev / headless.
REM ============================================================================

setlocal
for %%I in ("%~dp0..") do set "SCRIPT_DIR=%%~fI\"
set "VENV_PY=%SCRIPT_DIR%.venv\Scripts\python.exe"
if not exist "%VENV_PY%" (
    echo [ERROR] .venv missing. Create it and run: .venv\Scripts\pip install -r requirements.txt
    exit /b 1
)

cd /d "%SCRIPT_DIR%" || exit /b 1

REM This bat serves the live instance on :8447 (the tray's headless twin), so
REM it opts into the automation engines like the tray does. Every other boot
REM (a worktree, another port, a bare uvicorn) leaves them off (#876).
set "HOME_AUTOMATION_ENGINES=1"

REM Auto-renew the Tailscale cert if it is expiring within 30 days (no-op
REM when the cert is missing or not a .ts.net cert).
"%VENV_PY%" "%SCRIPT_DIR%scripts\gen_tailscale_cert.py" --check

"%VENV_PY%" -m app.webapp.bind serve

exit /b %ERRORLEVEL%
