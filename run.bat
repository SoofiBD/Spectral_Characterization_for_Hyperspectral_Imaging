@echo off
REM Spectral Characterization Suite launcher for Windows (double-click or: run.bat --simulate)
cd /d "%~dp0"

REM Python 3.11-3.14, newest first. shortcut: 3.15 has no seabreeze wheel yet; extend the list when it does.
if not exist .venv (
    echo Creating virtual environment ...
    for %%v in (3.14 3.13 3.12 3.11) do (
        if not exist .venv py -%%v -m venv .venv 2>nul
    )
    if not exist .venv python -m venv .venv
)
.venv\Scripts\python.exe -c "import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] <= (3, 14) else 1)" 2>nul
if errorlevel 1 (
    echo ERROR: Python 3.11 to 3.14 is required: https://www.python.org/downloads/
    echo Delete the .venv folder after installing a supported Python, then run this again.
    pause
    exit /b 1
)

REM The marker is a copy of requirements.txt: a changed requirements file reinstalls.
fc /b requirements.txt .venv\.deps_installed >nul 2>&1
if errorlevel 1 (
    echo Installing dependencies ...
    .venv\Scripts\python.exe -m pip install --upgrade pip
    .venv\Scripts\python.exe -m pip install -r requirements.txt || (pause & exit /b 1)
    copy /y requirements.txt .venv\.deps_installed >nul
)

.venv\Scripts\python.exe main.py %*
if errorlevel 1 pause
