<#
.SYNOPSIS
    Build LocalTTSBridge Windows --onedir executable with bundled lame.exe.
.DESCRIPTION
    1. Fetches and verifies bin/lame.exe via scripts/fetch_lame.ps1.
    2. Ensures .venv exists and installs requirements-gui.txt.
    3. Builds dist/LocalTTSBridge/LocalTTSBridge.exe via PyInstaller (--onedir).
    4. Copies bin/lame.exe, config.json, pronunciation.json, LICENSE, and
       THIRD_PARTY_LICENSES.txt into dist/LocalTTSBridge/.
#>
[CmdletBinding()]
param(
    [switch]$SkipVenvInstall
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    Write-Host "[build_exe] Step 1: Fetching & verifying bin/lame.exe ..."
    & powershell -ExecutionPolicy Bypass -File (Join-Path $RepoRoot "scripts\fetch_lame.ps1")
    if ($LASTEXITCODE -ne 0) { throw "fetch_lame.ps1 failed" }

    $VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        Write-Host "[build_exe] Step 2: Creating .venv ..."
        python -m venv .venv
    }
    if (-not $SkipVenvInstall) {
        Write-Host "[build_exe] Step 2: Installing requirements-gui.txt ..."
        & $VenvPython -m pip install -r requirements-gui.txt -q
        if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
    }

    if (-not (Test-Path (Join-Path $RepoRoot "assets\icon.ico"))) {
        Write-Host "[build_exe] Generating icons ..."
        & $VenvPython (Join-Path $RepoRoot "scripts\generate_icon.py")
    }

    Write-Host "[build_exe] Step 3: Running PyInstaller (--onedir) ..."
    & $VenvPython -m PyInstaller --noconfirm --clean LocalTTSBridge.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

    $DistDir = Join-Path $RepoRoot "dist\LocalTTSBridge"
    $DistBin = Join-Path $DistDir "bin"
    New-Item -ItemType Directory -Path $DistBin -Force | Out-Null

    Write-Host "[build_exe] Step 4: Bundling runtime files into $DistDir ..."
    Copy-Item (Join-Path $RepoRoot "bin\lame.exe") (Join-Path $DistBin "lame.exe") -Force
    Copy-Item (Join-Path $RepoRoot "config.json") (Join-Path $DistDir "config.json") -Force
    Copy-Item (Join-Path $RepoRoot "pronunciation.json") (Join-Path $DistDir "pronunciation.json") -Force
    Copy-Item (Join-Path $RepoRoot "LICENSE") (Join-Path $DistDir "LICENSE") -Force
    Copy-Item (Join-Path $RepoRoot "THIRD_PARTY_LICENSES.txt") (Join-Path $DistDir "THIRD_PARTY_LICENSES.txt") -Force

    Write-Host "[build_exe] Build completed: $(Join-Path $DistDir 'LocalTTSBridge.exe')"
} finally {
    Pop-Location
}
