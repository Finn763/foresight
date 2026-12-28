@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Foresight: run uv sync --locked first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -I -X utf8 "scripts\ensure_dashboard.py" --open
if errorlevel 1 (
    echo Unable to start Foresight. See data\dashboard-ensure.log.
    pause
    exit /b 1
)
