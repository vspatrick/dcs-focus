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

rem Seed the portable build's settings only on the very first build, so a
rem rebuilt exe keeps the device/button/window choices made in the app.
if exist settings.json if not exist "dist\settings.json" copy /y settings.json "dist\settings.json" >nul

echo.
echo Built "dist\DCS Focus.exe"
