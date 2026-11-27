@echo off
setlocal
cd /d "%~dp0"

set "PY_CMD="
where py >nul 2>&1
if %errorlevel%==0 (
    py -3 --version >nul 2>&1
    if %errorlevel%==0 set "PY_CMD=py -3"
)
if not defined PY_CMD (
    where python >nul 2>&1
    if %errorlevel%==0 set "PY_CMD=python"
)
if not defined PY_CMD (
    echo Error: Python 3.10 or later was not found on PATH.
    echo Download it from https://www.python.org/downloads/ and check "Add python.exe to PATH".
    pause
    exit /b 1
)

set "VENV_DIR=%~dp0.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "VENV_PYW=%VENV_DIR%\Scripts\pythonw.exe"
set "STAMP_FILE=%VENV_DIR%\.deps_installed"

if not exist "%VENV_PY%" (
    echo Creating virtual environment in .venv...
    %PY_CMD% -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo Failed to create virtual environment.
        pause
        exit /b 1
    )
)

if not exist "%STAMP_FILE%" (
    echo Installing Python dependencies...
    "%VENV_PY%" -m pip install --upgrade pip >nul 2>&1
    "%VENV_PY%" -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo Failed to install dependencies from requirements.txt.
        pause
        exit /b 1
    )
    type nul > "%STAMP_FILE%"
)

if "%~1"=="" (
    if exist "%VENV_PYW%" (
        start "" "%VENV_PYW%" "%~dp0app.py"
        exit /b 0
    )
    "%VENV_PY%" "%~dp0app.py"
    exit /b %errorlevel%
)

"%VENV_PY%" "%~dp0app.py" %*
exit /b %errorlevel%
