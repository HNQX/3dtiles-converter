@echo off
setlocal EnableExtensions EnableDelayedExpansion
rem SHP -> 3D Tiles Web launcher (same page as the Docker image, local ports)
rem 一律用完整路径启动，避免 PATH 中畸形条目导致裸名搜索失败（详见 启动界面.bat）。
rem 浏览器由 web_gui.py 绑定成功后自己打开（--open-browser），不再固定等 2 秒抢跑；
rem 端口已有本服务时自动复用；前台运行，出错信息留在窗口里可见。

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

rem 前台运行：服务运行期间窗口保持打开，关闭该窗口即停止服务
"%PY%" -u "%~dp0web_gui.py" --host 127.0.0.1 --port 8765 --open-browser
if errorlevel 1 (
    echo.
    echo Web 服务异常退出，请查看上方错误信息。
    pause
)
endlocal