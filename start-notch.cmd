@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -B -m focus.notch
) else (
    where pythonw.exe >nul 2>&1
    if errorlevel 1 (
        echo Python with Tkinter is required. Try python -m focus.notch in PowerShell.
        pause
        exit /b 1
    )
    start "" pythonw.exe -B -m focus.notch
)
