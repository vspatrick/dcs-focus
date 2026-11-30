@echo off
rem Launch DCS Focus: the built exe if present, otherwise the Python script.
cd /d "%~dp0"
if exist "dist\DCS Focus.exe" (
    start "" "dist\DCS Focus.exe"
    exit /b 0
)
where pythonw.exe >nul 2>nul
if errorlevel 1 (
    start "" python "dcs_focus.py"
) else (
    start "" pythonw "dcs_focus.py"
)
