@echo off
rem SHP -> 3D Tiles GUI launcher
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "3dtiles GUI" pythonw "%~dp0build_3dtiles_gui.py"
) else (
    python "%~dp0build_3dtiles_gui.py"
)
