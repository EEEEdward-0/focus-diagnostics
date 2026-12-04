param()
$ErrorActionPreference = "Stop"
Push-Location $PSScriptRoot
try {
    & .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --onefile --windowed --name DesktopPet `
        --collect-data opencc --collect-data pykakasi --collect-submodules winrt launch_pet.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)." }
}
finally {
    Pop-Location
}
