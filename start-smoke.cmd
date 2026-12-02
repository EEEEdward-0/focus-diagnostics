@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Create the project virtual environment and install requirements.txt first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -B -m scripts.smoke --model-db "..\focus-activity-replay.sqlite"
if errorlevel 1 pause
