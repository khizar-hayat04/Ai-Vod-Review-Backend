@echo off
setlocal
cd /d "%~dp0"
if not exist worker.local.json (
  echo Copy worker.example.json to worker.local.json and set the gaming PC values.
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  echo Create the Python environment and install requirements first. See SETUP.md.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" worker.py worker.local.json
pause
