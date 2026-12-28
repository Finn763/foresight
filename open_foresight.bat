@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Foresight requires a local installation. See README.zh-CN.md.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -I -X utf8 "scripts\pi_agent.py"
if errorlevel 1 (
  pause
  exit /b 1
)
