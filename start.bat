@echo off
rem Start the ClearFlight web service (Windows).
rem
rem   start.bat                 http://127.0.0.1:8899
rem   set PORT=8080 & start.bat a different port
rem
rem Behaviour is the same as start.sh: create .venv on first run, install requirements when
rem something is missing, load the environment file, then run `python -m clearflight`.
rem
rem Two Windows-specific points, both deliberate:
rem   * CLEARFLIGHT_DEMOTE is forced off. Windows has no setuid, so steps run as the account
rem     that started this window -- that is the whole security model here, and pretending to
rem     drop privileges would be worse than saying so.
rem   * The environment file is read by this script rather than by a service manager, because
rem     there is no systemd to do it. Values already set in the environment win, so a shell
rem     that exported CLEARFLIGHT_DB_URL still decides where the database is.
setlocal
cd /d "%~dp0"

set "HOST=%CLEARFLIGHT_HOST%"
if not defined HOST set "HOST=127.0.0.1"
set "PORT=%CLEARFLIGHT_PORT%"
if not defined PORT set "PORT=8899"

rem ---------------------------------------------------------------- environment file
rem Same defaults as deploy\gen_keys.py and install.bat, so `install.bat` and this script agree
rem without being told twice: machine-wide first, then the per-user copy. A missing file is
rem fine: the service then uses its own defaults and the local .\var directory.
if not defined CLEARFLIGHT_ENV_FILE (
    if exist "%ProgramData%\clearflight\env" (
        set "CLEARFLIGHT_ENV_FILE=%ProgramData%\clearflight\env"
    ) else (
        set "CLEARFLIGHT_ENV_FILE=%LOCALAPPDATA%\ClearFlight\env"
    )
)
if exist "%CLEARFLIGHT_ENV_FILE%" (
    echo ==^> Loading %CLEARFLIGHT_ENV_FILE%
    rem eol=# skips comments; a line without '=' produces no value and is skipped below.
    for /f "usebackq eol=# tokens=1,* delims==" %%a in ("%CLEARFLIGHT_ENV_FILE%") do (
        if not "%%b"=="" if not defined %%a set "%%a=%%b"
    )
) else (
    echo ==^> No environment file found ^(using defaults, data in .\var^)
)

rem ---------------------------------------------------------------- python
set "PY_BOOT="
where py >nul 2>nul && set "PY_BOOT=py -3"
if not defined PY_BOOT (
    where python >nul 2>nul && set "PY_BOOT=python"
)
if not defined PY_BOOT (
    echo.
    echo !! Python 3.9+ not found. Install it from https://www.python.org/downloads/windows/
    echo    ^(tick "Add python.exe to PATH" in the installer^), then run this again.
    exit /b 1
)
%PY_BOOT% -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>nul
if errorlevel 1 (
    echo.
    echo !! Python 3.9 or newer is required; this is:
    %PY_BOOT% -V
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo ==^> Creating .venv
    %PY_BOOT% -m venv .venv || (
        echo !! Could not create the virtualenv. Is "python3-venv" / the venv module available?
        exit /b 1
    )
)
set "PY=.venv\Scripts\python.exe"

rem ---------------------------------------------------------------- dependencies
"%PY%" -c "import fastapi, uvicorn, yaml, jinja2, psycopg" >nul 2>nul
if errorlevel 1 (
    echo ==^> Installing dependencies from requirements.txt
    "%PY%" -m pip install -q --upgrade pip
    "%PY%" -m pip install -q -r requirements.txt || (
        echo !! pip install failed. Re-run with the output visible:
        echo      .venv\Scripts\python.exe -m pip install -r requirements.txt
        exit /b 1
    )
)

rem Execution backend: ansible-runner has no Windows support, so the built-in executor is used.
"%PY%" -c "import importlib.util as u; print('==> ansible-runner detected' if u.find_spec('ansible_runner') else '==> Using the built-in module executor')"

rem ---------------------------------------------------------------- serve
set "CLEARFLIGHT_DEMOTE=false"
echo ==^> Serving on http://%HOST%:%PORT%
if defined CLEARFLIGHT_DATA_DIR echo     Data directory: %CLEARFLIGHT_DATA_DIR%
"%PY%" -m clearflight --host "%HOST%" --port "%PORT%"
exit /b %ERRORLEVEL%
