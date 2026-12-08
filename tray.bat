@echo off
chcp 65001 >nul
REM ============================================================================
REM  HomeAutomation TRAY - tray icon that owns a long-lived service lifecycle
REM ----------------------------------------------------------------------------
REM  CANONICAL TEMPLATE. Copy to `tray.bat` in a tray-resident app, then replace
REM  the four __PLACEHOLDER__ tokens (marked `=== ADAPT ===`). Everything else is
REM  the orphan-proof reclaim-then-start machinery and is copied verbatim, so a
REM  filled-in copy is byte-identical to every sister tray. Full reasoning:
REM  scaffold docs/windows-tray.md + project-scaffolding#29.
REM
REM  Launch this on login (Startup folder) for an always-on service.
REM
REM  Idempotent:
REM    tray.bat              -> no-op if a HomeAutomation tray is already running
REM    tray.bat --restart    -> stop the running tray (and its service tree) and
REM                             start a fresh one
REM
REM  Detection matches the tray process by command line + this project's .venv
REM  path via CIM, then kills BY PID with /T. We never blanket-kill pythonw, so
REM  sister-app trays and any other python processes are untouched.
REM
REM  The full detect -> kill -> reclaim -> start -> verify lifecycle lives in
REM  tray_lifecycle.ps1, shelled to with -File, NOT in cmd-side `for /f`
REM  output capture or inline `powershell -Command "..."`. The shared copy at
REM  %USERPROFILE%\.claude\tray\ (fleet-config's install.ps1 junction) is used
REM  when present; otherwise this repo's own scripts\tray_lifecycle.ps1,
REM  vendored byte-for-byte from the scaffold, so the app restarts on a PC with
REM  no fleet-config install.
REM  Both cmd shapes have failed under non-interactive nested callers (Git Bash
REM  -> `cmd /c "tray.bat --restart"`, or a finisher skill's Bash tool): detect
REM  output came back empty, nothing was killed, and --restart silently degraded
REM  to a plain start that adopted the stale webapp and reported success.
REM  Delegating once to PowerShell makes behavior identical from any caller and
REM  lets stale git_sha verification fail loudly (project-scaffolding#54).
REM
REM  --restart is orphan-proof: besides killing the tray subtree, it reclaims
REM  this app's owned service ports by their owning PID, regardless of process
REM  parentage. A service child that got detached from its tray (a stale process
REM  from an earlier run) would otherwise survive a subtree kill, block the fresh
REM  tray from binding, and keep serving the old build while the restart reports
REM  success. The reclaim is scoped to processes whose CommandLine is under THIS
REM  repo's .venv (NOT the process image path): a venv-launched pythonw re-execs
REM  the base interpreter, so .Path reports the shared base python while only the
REM  CommandLine still carries the .venv path. Matching the image path would miss
REM  the real service; the CommandLine scope keeps the sweep on THIS repo only.
REM
REM  Mutex-shared ports (a port another app may legitimately own) must NOT go in
REM  the 8447 reclaim list -- reclaiming one would kill the sibling.
REM ============================================================================

setlocal EnableDelayedExpansion
REM  Clear an APP_NAME the caller already carries: the usual restart route is an
REM  agent in a session that inherited the old leaked value (app-launcher#963).
set "APP_NAME="
set "SCRIPT_DIR=%~dp0"
REM  `%~dp0` always ends in a trailing backslash, which is what the path joins
REM  below want -- but NOT what a quoted argument can carry. Windows argv parsing
REM  treats an odd run of backslashes before a closing quote as escaping that
REM  quote, so `-ScriptDir "%SCRIPT_DIR%"` swallows the rest of the command line
REM  and every later switch (-TrayMatch, -Ports, ...) arrives EMPTY -- detect
REM  matches nothing, reclaim reclaims nothing, and --restart silently degrades
REM  to the adopt-the-stale-build start this template exists to prevent
REM  (project-scaffolding#145). Pass the de-slashed copy as the argument.
set "SCRIPT_DIR_ARG=%SCRIPT_DIR:~0,-1%"

cd /d "%SCRIPT_DIR%" || exit /b 1

REM === ADAPT (1/4): short app name, used in messages + the start window title ===
REM  Namespaced, never a bare APP_NAME: setlocal hides a variable from the
REM  calling console but NOT from children, so the whole tray -> service chain
REM  inherits it, and so does every session and app it spawns -- where APP_NAME
REM  is another project's own config key (app-launcher#963).
set "TRAY_APP_NAME=HomeAutomation"
REM === ADAPT (2/4): the args python is started with to launch the tray,
REM     e.g. "launcher.py tray"  or  "-m tray" ===
set "TRAY_LAUNCH=-m app.tray"

set "WANT_RESTART="
if /i "%~1"=="--restart" set "WANT_RESTART=1"
if /i "%~1"=="-r"        set "WANT_RESTART=1"

REM === ADAPT (3/4): in the -TrayMatch below, replace __TRAY_MATCH__ with a regex
REM     matching THIS app's tray invocation, e.g. launcher\.py\s+tray  or  -m\s+tray
set "PS=C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
set "TRAY_VENV=%SCRIPT_DIR%.venv"
REM  The shared copy wins where fleet-config is installed, so a fix there is live
REM  at once; the vendored copy keeps the app self-contained everywhere else.
set "TRAY_PS_SHARED=%USERPROFILE%/.claude/tray/tray_lifecycle.ps1"
set "TRAY_PS_VENDORED=%SCRIPT_DIR%scripts\tray_lifecycle.ps1"
set "TRAY_PS=%TRAY_PS_SHARED%"
if not exist "%TRAY_PS%" set "TRAY_PS=%TRAY_PS_VENDORED%"
REM  --restart without either copy stays a hard error: degrading it to a plain
REM  start would adopt the stale build. A plain start has no such risk, so
REM  it jumps to the standalone start at the bottom. Two flat ifs, not a nested
REM  block: an `exit /b 1` nested inside a block that also holds a `goto` comes
REM  back as exit code 0 under cmd.exe. The paths are echoed with !delayed!
REM  expansion so a ")" in the repo path cannot end the block early.
if not exist "%TRAY_PS%" if not defined WANT_RESTART goto :standalone_start
if not exist "%TRAY_PS%" (
    echo ERROR: missing tray helper - neither "!TRAY_PS_SHARED!"
    echo        nor "!TRAY_PS_VENDORED!" exists.
    echo        --restart needs one: re-vendor scripts\tray_lifecycle.ps1 from project-scaffolding, then retry.
    exit /b 1
)

REM === ADAPT (4/4): replace __OWNED_PORTS__ with this tray's exclusively-owned
REM     ports as a comma list, e.g. 8445,8446 . Exclude any mutex-shared port. ===
set "OWNED_PORTS=8447"
REM Optional override. Leave blank to verify http://127.0.0.1:<first-owned-port>/api/version.
set "VERSION_URL="

set "RESTART_ARG="
if defined WANT_RESTART set "RESTART_ARG=-Restart"

%PS% -NoProfile -NonInteractive -File "%TRAY_PS%" launch -AppName "%TRAY_APP_NAME%" -ScriptDir "%SCRIPT_DIR_ARG%" -VenvDir "%TRAY_VENV%" -TrayMatch "app\.tray" -Ports "%OWNED_PORTS%" -TrayLaunch "%TRAY_LAUNCH%" -VersionUrl "%VERSION_URL%" !RESTART_ARG!
exit /b %ERRORLEVEL%

REM  Standalone start: neither copy of the helper exists (no fleet-config here
REM  and the vendored copy was never copied in), and a plain start was asked
REM  for. Launch the tray straight from this repo's .venv
REM  and exit 0. No detect/adopt here: the tray's own single-instance guard
REM  (app/tray/single_instance.py) stops a duplicate, and --restart is refused
REM  above, so nothing in this path can mask a stale build.
:standalone_start
set "TRAY_PYW=%TRAY_VENV%\Scripts\pythonw.exe"
if not exist "%TRAY_PYW%" (
    echo ERROR: missing "%TRAY_PYW%" - create this app's .venv first.
    exit /b 1
)
echo NOTE: tray helper not found, starting the %TRAY_APP_NAME% tray standalone - --restart needs scripts\tray_lifecycle.ps1.
REM  Start-Process (as the shared helper does), not cmd `start`: `start` lets the
REM  tray inherit this script's stdout pipe, so a caller capturing our output (an
REM  agent shell, a finisher skill) would block until the tray exits. Values go
REM  through the environment, so no quoting nests inside the -Command string.
%PS% -NoProfile -NonInteractive -Command "Start-Process -FilePath $env:TRAY_PYW -ArgumentList $env:TRAY_LAUNCH -WorkingDirectory $env:SCRIPT_DIR_ARG -WindowStyle Hidden -ErrorAction Stop"
exit /b %ERRORLEVEL%
