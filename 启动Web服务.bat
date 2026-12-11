@echo off
setlocal EnableExtensions EnableDelayedExpansion
rem SHP -> 3D Tiles Web launcher (same page as the Docker image, local ports)
rem 一律用完整路径启动，避免 PATH 中畸形条目导致裸名搜索失败（详见 启动界面.bat）。

set "PY="

rem 1) 包内便携 Python（如有）
if exist "%~dp0python\python.exe" set "PY=%~dp0python\python.exe"

rem 2) where 搜索 PATH（跳过 WindowsApps 的商店占位程序）
if not defined PY for /f "delims=" %%i in ('where python 2^>nul') do (
    if not defined PY (
        set "CAND=%%i"
        if "!CAND:WindowsApps=!"=="!CAND!" set "PY=%%i"
    )
)

rem 3) py 启动器（官方安装包自带，装在 Windows 目录）
if not defined PY if exist "%SystemRoot%\py.exe" for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do if not defined PY set "PY=%%i"

rem 4) 常见安装位置
if not defined PY for /d %%d in ("%LocalAppData%\Programs\Python\Python3*") do if not defined PY if exist "%%d\python.exe" set "PY=%%d\python.exe"
if not defined PY for /d %%d in ("C:\Python3*") do if not defined PY if exist "%%d\python.exe" set "PY=%%d\python.exe"

if not defined PY (
    echo.
    echo 未找到 Python 3。请安装 Python 3.10 及以上（安装时勾选 Add to PATH），
    echo 下载地址: https://www.python.org/downloads/
    echo 也可将便携版 Python 放入本目录的 python\ 子文件夹后重试。
    pause
    exit /b 1
)

start "3dtiles Web" /min "%PY%" -u "%~dp0web_gui.py" --host 127.0.0.1 --port 8765
if errorlevel 1 (
    echo Web 服务启动失败，请检查上方错误信息。
    pause
    exit /b 1
)
rem wait for the port before opening the browser
ping -n 3 127.0.0.1 >nul
start "" http://127.0.0.1:8765/
endlocal