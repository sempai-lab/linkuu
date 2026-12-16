@echo off
title Build Linkuu.exe
REM Run from the project root, whatever folder this script was started from
cd /d "%~dp0.."
set ROOT=%CD%

if not exist ".venv\Scripts\python.exe" (
    where py >nul 2>nul
    if not errorlevel 1 ( py -3 -m venv .venv ) else ( python -m venv .venv )
)
if not exist ".venv\Scripts\python.exe" (
    echo Python 3.9 or newer is required: https://www.python.org/downloads/
    pause
    exit /b 1
)

echo Installing build tools...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt pyinstaller
if errorlevel 1 ( echo Package install failed. & pause & exit /b 1 )

echo Building...
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name Linkuu --icon "%ROOT%\assets\icon.ico" --add-data "%ROOT%\assets\icon.ico;." ^
    --collect-all customtkinter --collect-submodules zeroconf ^
    --distpath "%ROOT%\release" --workpath "%ROOT%\build" --specpath "%ROOT%\build" ^
    "%ROOT%\src\linkuu.py"
if errorlevel 1 ( echo Build failed. & pause & exit /b 1 )

REM tidy up temporary build files
rmdir /s /q build 2>nul

echo.
echo Done!  The latest program is:  %ROOT%\release\Linkuu.exe
echo Copy it anywhere - it keeps its settings in a "Linkuu_data" folder next to it.
pause
