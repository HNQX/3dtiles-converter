@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo   3dtiles-converter 发版脚本
echo   打 tag + 推送 main + 推送 tag（自动触发 GitHub Release）
echo ============================================================
echo.

REM ---------- 1. 找 git ----------
set "GIT="
for /f "delims=" %%g in ('where git 2^>nul') do if not defined GIT set "GIT=%%g"
if not defined GIT (
    for /d %%d in ("%LOCALAPPDATA%\GitHubDesktop\app-*") do (
        if exist "%%~fd\resources\app\git\cmd\git.exe" set "GIT=%%~fd\resources\app\git\cmd\git.exe"
    )
)
if not defined GIT (
    for /d %%d in ("%LOCALAPPDATA%\github-copilot-git-*") do (
        if exist "%%~fd\cmd\git.exe" set "GIT=%%~fd\cmd\git.exe"
    )
)
if not defined GIT if exist "%ProgramFiles%\Git\cmd\git.exe" set "GIT=%ProgramFiles%\Git\cmd\git.exe"
if not defined GIT (
    echo [错误] 找不到 git.exe。装 Git for Windows 后重试，或把 git 加入 PATH。
    goto :fail
)
echo 使用 git：%GIT%

REM ---------- 2. 确认在仓库里 ----------
if not exist ".git" (
    echo [错误] 当前目录不是 git 仓库：%CD%
    goto :fail
)
if not exist "build_3dtiles.py" (
    echo [错误] 这里不像 3dtiles-converter 仓库根目录：%CD%
    goto :fail
)
for /f "delims=" %%b in ('"%GIT%" rev-parse --abbrev-ref HEAD') do set "BRANCH=%%b"
echo 当前分支：%BRANCH%
if not "%BRANCH%"=="main" (
    echo [错误] 请在 main 分支上发版，当前是 %BRANCH%
    goto :fail
)
echo.

REM ---------- 3. 检查是否有未提交改动 ----------
"%GIT%" status --porcelain > "%TEMP%\_3dt_status.txt" 2>nul
set "DIRTY="
for /f "usebackq delims=" %%s in ("%TEMP%\_3dt_status.txt") do set "DIRTY=1"
del "%TEMP%\_3dt_status.txt" >nul 2>&1
if defined DIRTY (
    echo [警告] 工作区有未提交的改动，发出去的 tag 不会包含这些内容。
    "%GIT%" status --short
    echo.
    set "CONT="
    set /p "CONT=仍然继续？(y/N): "
    if /i not "%CONT%"=="y" goto :cancel
)
echo.

REM ---------- 4. 输入 tag ----------
echo 版本号格式：v主版本.次版本.修订号，例如 v1.0.4
set "TAG="
set /p "TAG=请输入 tag："
if not defined TAG goto :cancel
echo %TAG%| findstr /r "^v[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*$" >nul
if errorlevel 1 (
    echo [错误] tag 格式不对，应为 v1.2.3 这种形式：%TAG%
    goto :fail
)

"%GIT%" rev-parse -q --verify "refs/tags/%TAG%" >nul 2>&1
if not errorlevel 1 (
    echo [错误] 本地已存在 tag %TAG%。换一个版本号，或先删掉：
    echo        "%GIT%" tag -d %TAG%
    goto :fail
)
echo.

REM ---------- 5. 输入 token ----------
echo 需要一个 GitHub classic token（勾 repo 权限）。
echo   https://github.com/settings/tokens
echo 输入时不回显；只在本次命令里用作一次性地址，不写进 .git\config 或磁盘。
echo.
set "TOKEN="
set "TOKENTMP=%TEMP%\_3dt_token.tmp"
powershell -NoProfile -Command "$s=Read-Host -AsSecureString; $b=[Runtime.InteropServices.Marshal]::SecureStringToBSTR($s); $v=[Runtime.InteropServices.Marshal]::PtrToStringBSTR($b).Trim(); [IO.File]::WriteAllText('%TOKENTMP%',$v,[Text.Encoding]::ASCII)"
if not exist "%TOKENTMP%" (
    echo [错误] 没取到 token。
    goto :fail
)
set /p TOKEN=<"%TOKENTMP%"
del /f /q "%TOKENTMP%" >nul 2>&1
if not defined TOKEN (
    echo [错误] token 为空。
    goto :fail
)
echo.
REM ---------- 6. 代理（可选） ----------
set "PROXY="
echo 需要走本地代理才能连 GitHub 的话，填地址（例如 http://127.0.0.1:10808）。
set /p "PROXY=代理（留空=直连）："
set "PROXYARG="
if defined PROXY set "PROXYARG=-c http.proxy=%PROXY% -c https.proxy=%PROXY%"
echo.

REM ---------- 7. 确认 ----------
echo 将要执行：
echo   1) 推送 main 到 origin
echo   2) 在 HEAD 上创建附注 tag %TAG%
echo   3) 推送 %TAG%，触发 Actions 打包 Release
echo.
echo   仓库：https://github.com/HNQX/3dtiles-converter
echo   提交：
"%GIT%" log -1 --oneline
echo.
set "GO="
set /p "GO=确认发版？(y/N): "
if /i not "%GO%"=="y" goto :cancel
echo.

set "REMOTEURL=https://x-access-token:%TOKEN%@github.com/HNQX/3dtiles-converter.git"
set "GIT_TERMINAL_PROMPT=0"

echo [1/3] 推送 main…
"%GIT%" %PROXYARG% push "%REMOTEURL%" main
if errorlevel 1 (
    echo.
    echo [失败] main 推送失败，未创建 tag。常见原因：
    echo        - token 无效或被撤销 / 权限不够（需要 repo）
    echo        - 连不上 github，需要代理
    echo        - 远端有新提交，先 "%GIT%" pull --rebase 再试
    goto :fail
)

echo.
echo [2/3] 创建 tag %TAG%…
"%GIT%" tag -a "%TAG%" -m "3dtiles-converter %TAG%"
if errorlevel 1 (
    echo [失败] 创建 tag 失败。
    goto :fail
)

echo.
echo [3/3] 推送 tag %TAG%…
"%GIT%" %PROXYARG% push "%REMOTEURL%" "%TAG%"
if errorlevel 1 (
    echo.
    echo [失败] tag 推送失败。本地 tag 已创建，可以修好网络后单独重推：
    echo        "%GIT%" %PROXYARG% push origin %TAG%
    goto :fail
)

echo.
echo ============================================================
echo   完成：%TAG%
echo   Actions 会开始打包，几分钟后可在这里下载：
echo   https://github.com/HNQX/3dtiles-converter/releases/tag/%TAG%
echo.
echo   记得去 https://github.com/settings/tokens 撤销刚才的 token
echo ============================================================
echo.
pause
endlocal
exit /b 0

:cancel
echo.
echo 已取消，什么都没做。
pause
endlocal
exit /b 1

:fail
echo.
echo 已中止。
pause
endlocal
exit /b 1
