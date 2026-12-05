param(
    [string]$Python = "python.exe",
    [ValidatePattern('^[A-Fa-f0-9]{40}$')]
    [string]$SigningThumbprint,
    [string]$SignTool
)

$ErrorActionPreference = "Stop"
$runtime = & $Python -c "import platform, sys; print(platform.python_implementation(), platform.python_version(), sys.platform, platform.machine())"
if ($LASTEXITCODE -ne 0 -or $runtime -ne "CPython 3.13.15 win32 AMD64") {
    throw "Use Windows x64 CPython 3.13.15 to build Desktop Pet."
}
if ($SigningThumbprint -and -not $SignTool) {
    throw "Provide the absolute path to the Windows SDK signtool.exe."
}
if ($SigningThumbprint -and -not [IO.Path]::IsPathFullyQualified($SignTool)) {
    throw "Use an absolute Windows SDK SignTool path."
}

$tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
$buildEnv = Join-Path $tempRoot ("desktop-pet-build-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $buildEnv | Out-Null
$buildEnv = (Resolve-Path -LiteralPath $buildEnv).Path
Push-Location $PSScriptRoot
try {
    & $Python -m venv $buildEnv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the build environment." }
    $buildPython = Join-Path $buildEnv "Scripts\python.exe"
    & $buildPython -m pip install --require-hashes -r requirements-build.lock
    if ($LASTEXITCODE -ne 0) { throw "Could not install the locked wheels." }
    & $buildPython -m PyInstaller --noconfirm --clean --onefile --windowed --name DesktopPet `
        --collect-data opencc --collect-data pykakasi --collect-submodules winrt launch_pet.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)." }

    if ($SigningThumbprint) {
        $exe = (Resolve-Path -LiteralPath "dist\DesktopPet.exe").Path
        & $SignTool sign /sha1 $SigningThumbprint /fd SHA256 /tr https://timestamp.digicert.com /td SHA256 $exe
        if ($LASTEXITCODE -ne 0) { throw "Executable signing failed." }
        $signature = Get-AuthenticodeSignature -LiteralPath $exe
        if ($signature.Status -ne "Valid" -or $signature.SignerCertificate.Thumbprint -ne $SigningThumbprint -or
                -not $signature.TimeStamperCertificate) {
            throw "Executable signature or timestamp verification failed."
        }
    }
}
finally {
    Pop-Location
    if ([IO.Path]::GetDirectoryName($buildEnv) -eq $tempRoot -and
            [IO.Path]::GetFileName($buildEnv) -match '^desktop-pet-build-[a-f0-9]{32}$') {
        Remove-Item -LiteralPath $buildEnv -Recurse -Force
    }
}
