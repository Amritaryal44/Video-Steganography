@echo off
rem Double-click to open the window. The first run sets up a private Python environment in .venv.
setlocal
cd /d "%~dp0"
fc /b requirements-gui.txt ".venv\ready" >nul 2>nul && goto open
where python >nul 2>nul
if errorlevel 1 (
    echo Python 3 was not found. Install it from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH", then run this file again.
    pause
    exit /b 1
)
echo Setting up, this takes a minute...
python -m venv .venv && ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements-gui.txt
if errorlevel 1 (
    echo.
    echo Setup failed. Check the internet connection and run this file again.
    pause
    exit /b 1
)
copy /y requirements-gui.txt ".venv\ready" >nul
:open
start "" ".venv\Scripts\pythonw.exe" "video_gui.py"
