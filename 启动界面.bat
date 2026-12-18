@echo off
setlocal EnableExtensions EnableDelayedExpansion
rem SHP -> 3D Tiles GUI launcher
rem 一律用完整路径启动：裸名依赖 Windows 的 PATH 搜索，若 PATH 里有畸形条目
rem （例如末尾多一个引号），排在它后面的解释器会搜不到，即使 where 能找到。

set "PYW="
set "PY="

rem 1) 项目虚拟环境（依赖随项目管理，优先于系统 Python）
if exist "%~dp0.temp\venv\Scripts\pythonw.exe" set "PYW=%~dp0.temp\venv\Scripts\pythonw.exe"
if exist "%~dp0.temp\venv\Scripts\python.exe" set "PY=%~dp0.temp\venv\Scripts\python.exe"

rem 2) 包内便携 Python（如有）
if exist "%~dp0python\pythonw.exe" set "PYW=%~dp0python\pythonw.exe"
if exist "%~dp0python\python.exe" set "PY=%~dp0python\python.exe"

rem 3) where 搜索 PATH（跳过 WindowsApps 的商店占位程序）
if not defined PYW for /f "delims=" %%i in ('where pythonw 2^>nul') do (
    if not defined PYW (
        set "CAND=%%i"
        if "!CAND:WindowsApps=!"=="!CAND!" set "PYW=%%i"
    )
)
if not defined PY for /f "delims=" %%i in ('where python 2^>nul') do (
    if not defined PY (
        set "CAND=%%i"
        if "!CAND:WindowsApps=!"=="!CAND!" set "PY=%%i"
    )
)

rem 4) py 启动器（官方安装包自带，装在 Windows 目录）
if not defined PY if exist "%SystemRoot%\py.exe" for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do if not defined PY set "PY=%%i"

rem 5) 常见安装位置
if not defined PY for /d %%d in ("%LocalAppData%\Programs\Python\Python3*") do if not defined PY if exist "%%d\python.exe" set "PY=%%d\python.exe"
if not defined PY for /d %%d in ("C:\Python3*") do if not defined PY if exist "%%d\python.exe" set "PY=%%d\python.exe"

rem 由 python.exe 推出同目录的 pythonw.exe（无控制台窗口）
if not defined PYW if defined PY set "PYW=%PY:python.exe=pythonw.exe%"
if defined PYW if not exist "%PYW%" set "PYW="

if defined PYW (
    start "" "%PYW%" "%~dp0build_3dtiles_gui.py"
    if not errorlevel 1 goto :done
    echo pythonw 启动失败，改用控制台方式重试以显示错误信息...
)
if defined PY (
    "%PY%" "%~dp0build_3dtiles_gui.py"
    if errorlevel 1 (
        echo.
        echo 界面异常退出，请查看上面的错误信息。
        pause
    )
    goto :done
)

echo.
echo 未找到 Python 3。请安装 Python 3.10 及以上（安装时勾选 Add to PATH），
echo 下载地址: https://www.python.org/downloads/
echo 也可将便携版 Python 放入本目录的 python\ 子文件夹后重试。
pause
:done
endlocal