@echo off
rem SHP -> 3D Tiles Web launcher (same page as the Docker image, local ports)
where python >nul 2>nul
if %errorlevel% neq 0 (
    echo Python not found. Install Python 3 and put it in PATH.
    pause
    exit /b 1
)
start "3dtiles Web" /min python -u "%~dp0web_gui.py" --host 127.0.0.1 --port 8765
rem wait for the port before opening the browser
ping -n 3 127.0.0.1 >nul
start "" http://127.0.0.1:8765/
