@echo off
rem Build a standalone dist\DCS Focus.exe (no Python needed on the target PC).
setlocal
cd /d "%~dp0"

python -m PyInstaller --noconfirm --clean --onefile --noconsole ^
    --name "DCS Focus" ^
    --icon icon.ico ^
    --version-file version.txt ^
    dcs_focus.py
if errorlevel 1 (
    echo.
    echo Build failed.
    exit /b 1
)

if exist settings.json copy /y settings.json "dist\settings.json" >nul

echo.
echo Built "dist\DCS Focus.exe"
