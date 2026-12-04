@echo off
rem ClearFlight installer for Windows.
rem
rem   install.bat              install to %LOCALAPPDATA%\ClearFlight, do not start
rem   install.bat /start       ... and start it in this window when done
rem
rem What it does, in the same order as deploy\install.sh:
rem   1) check Python 3.9+ and tell you if PostgreSQL is missing
rem   2) copy the repository to the application directory (robocopy, no rsync on Windows)
rem   3) create the virtualenv and install requirements.txt
rem   4) create the data directory and the environment file
rem   5) generate the two keys with deploy\gen_keys.py --write (idempotent, adopts keys on disk)
rem
rem What it deliberately does NOT do, because Windows has no equivalent:
rem   * no privilege drop. Steps run as the account that starts the service, so a workflow is
rem     arbitrary command execution as *you*. Run it on a machine you would let that happen on.
rem   * no Windows service registration. That needs NSSM or similar; `start.bat` is the
rem     supported way, and Task Scheduler can run it at logon if you want it always up.
setlocal

set "SRC=%~dp0.."
set "APP_DIR=%CLEARFLIGHT_APP_DIR%"
if not defined APP_DIR set "APP_DIR=%LOCALAPPDATA%\ClearFlight"
set "DATA_DIR=%CLEARFLIGHT_DATA_DIR%"
if not defined DATA_DIR set "DATA_DIR=%LOCALAPPDATA%\ClearFlight\data"

echo.
echo ==^> ClearFlight for Windows
echo     application: %APP_DIR%
echo     data:        %DATA_DIR%
echo.

rem ---------------------------------------------------------------- 1 python
set "PY_BOOT="
where py >nul 2>nul && set "PY_BOOT=py -3"
if not defined PY_BOOT (
    where python >nul 2>nul && set "PY_BOOT=python"
)
if not defined PY_BOOT (
    echo !! Python 3.9+ not found.
    echo    Install it from https://www.python.org/downloads/windows/ and tick
    echo    "Add python.exe to PATH", then run this file again.
    exit /b 1
)
%PY_BOOT% -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul
if errorlevel 1 (
    echo !! Python 3.9 or newer is required; this is:
    %PY_BOOT% -V
    exit /b 1
)
for /f "tokens=*" %%v in ('%PY_BOOT% -V 2^>^&1') do echo     python:      %%v

where psql >nul 2>nul
if errorlevel 1 (
    echo.
    echo !! PostgreSQL client ^(psql^) is not on PATH. The service needs a PostgreSQL 15+
    echo    database. Install it from https://www.postgresql.org/download/windows/ and create
    echo    the database, or point CLEARFLIGHT_DB_URL at a server you already have:
    echo      CREATE ROLE clearflight LOGIN PASSWORD 'change-me';
    echo      CREATE DATABASE clearflight OWNER clearflight;
    echo    The default connection string written below assumes this local setup.
)

rem ---------------------------------------------------------------- 2 code
echo.
echo ==^> Copying code to %APP_DIR%
if not exist "%APP_DIR%" mkdir "%APP_DIR%"
rem /MIR mirrors deletions too (an upgrade should not leave stale modules behind); the
rem exclusions are the same set install.sh passes to rsync.
robocopy "%SRC%" "%APP_DIR%" /MIR /NFL /NDL /NJH /NJS /NP ^
    /XD ".git" ".venv" "__pycache__" ".pytest_cache" "var" "logs" ^
    /XF "*.log" "*.pyc" >nul
if errorlevel 8 (
    echo !! robocopy failed ^(exit %ERRORLEVEL%^). Is the application directory in use?
    exit /b 1
)

rem ---------------------------------------------------------------- 3 dependencies
echo ==^> Python dependencies
if not exist "%APP_DIR%\.venv\Scripts\python.exe" (
    %PY_BOOT% -m venv "%APP_DIR%\.venv" || (
        echo !! Could not create the virtualenv at %APP_DIR%\.venv
        exit /b 1
    )
)
set "PY=%APP_DIR%\.venv\Scripts\python.exe"
"%PY%" -m pip install -q --upgrade pip
"%PY%" -m pip install -q -r "%APP_DIR%\requirements.txt" || (
    echo !! pip install failed. Re-run with the output visible:
    echo      "%PY%" -m pip install -r "%APP_DIR%\requirements.txt"
    exit /b 1
)

rem ---------------------------------------------------------------- 4 data and config
echo ==^> Data directory and environment
if not exist "%DATA_DIR%" mkdir "%DATA_DIR%"
if not exist "%DATA_DIR%\logs" mkdir "%DATA_DIR%\logs"

rem The environment file goes to ProgramData (machine-wide, survives a logoff) when this
rem account may write there, otherwise next to the data. start.bat looks in both places.
set "ENV_FILE=%CLEARFLIGHT_ENV_FILE%"
if not defined ENV_FILE (
    rem "exists" is not "writable": a machine where the folder already exists but this account
    rem may not write there would pick ProgramData and then fail on the first secret. Ask for a
    rem write instead, and fall back to the per-user folder when it is refused.
    "%PY%" -c "import os; p = os.path.join(os.environ.get('ProgramData') or r'C:\ProgramData', 'clearflight'); os.makedirs(p, exist_ok=True); f = os.path.join(p, '.write-test'); open(f, 'a').close(); os.remove(f)" >nul 2>nul
    if errorlevel 1 (
        set "ENV_FILE=%LOCALAPPDATA%\ClearFlight\env"
        echo     ^(ProgramData is not writable, using the per-user folder^)
    ) else (
        set "ENV_FILE=%ProgramData%\clearflight\env"
    )
)

if exist "%ENV_FILE%" (
    echo     %ENV_FILE% exists, keeping it ^(secrets are not overwritten^)
) else (
    (
        echo # ClearFlight runtime config. Read by start.bat before the service starts.
        echo CLEARFLIGHT_DATA_DIR=%DATA_DIR%
        echo.
        echo # PostgreSQL connection string: edit the password, or point it at a managed server.
        echo CLEARFLIGHT_DB_URL=postgresql://clearflight:clearflight@127.0.0.1:5432/clearflight
        echo.
        echo # Execution backend: auto ^(ansible when present, otherwise the built-in executor^)
        echo CLEARFLIGHT_BACKEND=auto
        echo.
        echo # Windows has no setuid: steps run as the account that starts the service.
        echo CLEARFLIGHT_DEMOTE=false
        echo.
        echo # With several replicas, keep the scheduler on exactly one of them.
        echo CLEARFLIGHT_SCHEDULER_ENABLED=true
    ) > "%ENV_FILE%"
    echo     wrote %ENV_FILE%
)

rem ---------------------------------------------------------------- 5 keys
echo ==^> Generating the two keys
rem Same producer as on Linux: --write fills in only what is missing and adopts keys that
rem already exist under the data directory, so rerunning never orphans stored credentials.
"%PY%" "%APP_DIR%\deploy\gen_keys.py" --write "%ENV_FILE%"
if errorlevel 1 (
    echo !! Key generation failed; see the message above.
    exit /b 1
)

rem ---------------------------------------------------------------- done
echo.
echo ==^> Installed
echo.
echo   Start it:   "%APP_DIR%\start.bat"
echo   Config:     %ENV_FILE%
echo   Data:       %DATA_DIR%
echo   Upgrade:    run this file again ^(code and dependencies only^)
echo.
echo   Two keys were written into the environment file. Back them up separately from the
echo   database: without CLEARFLIGHT_SECRET_KEY no stored credential can be decrypted.
echo.

if /i "%~1"=="/start" (
    set "CLEARFLIGHT_ENV_FILE=%ENV_FILE%"
    call "%APP_DIR%\start.bat"
)
exit /b 0
