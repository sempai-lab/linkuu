@echo off
title Linkuu - LAN File Share
cd /d "%~dp0"

REM First run: create a private Python environment and install packages
if not exist ".venv\Scripts\pythonw.exe" (
    echo Setting up Linkuu for the first time...
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -m venv .venv
    ) else (
        python -m venv .venv
    )
    if not exist ".venv\Scripts\python.exe" (
        echo.
        echo Python 3.9 or newer is required. Get it from https://www.python.org/downloads/
        echo Tick "Add python.exe to PATH" during installation.
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Failed to install the required packages. Check your internet connection.
        pause
        exit /b 1
    )
)

start "" ".venv\Scripts\pythonw.exe" "%~dp0src\linkuu.py"
