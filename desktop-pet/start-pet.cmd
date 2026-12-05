@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -B -m desktop_pet.notch
) else (
    where pythonw.exe >nul 2>&1
    if errorlevel 1 (
        echo Python with Tkinter is required. Try python -m desktop_pet.notch in PowerShell.
        pause
        exit /b 1
    )
    start "" pythonw.exe -B -m desktop_pet.notch
)
