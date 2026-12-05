<#
.SYNOPSIS
    Build LocalTTSBridge-Setup.exe using PyInstaller + Inno Setup 6 (ISCC.exe).
#>
[CmdletBinding()]
param(
    [switch]$SkipExeBuild
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    if (-not $SkipExeBuild) {
        Write-Host "[build_installer] Building LocalTTSBridge.exe ..."
        & powershell -ExecutionPolicy Bypass -File (Join-Path $RepoRoot "scripts\build_exe.ps1")
        if ($LASTEXITCODE -ne 0) { throw "build_exe.ps1 failed" }
    }

    $isccCandidates = @(
        (Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source),
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "${env:ProgramFiles}\Inno Setup 6\ISCC.exe",
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
    ) | Where-Object { $_ -and (Test-Path $_) }

    if (-not $isccCandidates) {
        throw "Inno Setup 6 (ISCC.exe) not found. Install Inno Setup 6 or run the GitHub Actions workflow (.github/workflows/build-windows.yml)."
    }

    $iscc = $isccCandidates[0]
    $issPath = Join-Path $RepoRoot "installer\LocalTTSBridge.iss"
    Write-Host "[build_installer] Running ISCC: $iscc $issPath"
    & $iscc $issPath
    if ($LASTEXITCODE -ne 0) { throw "ISCC.exe failed with exit code $LASTEXITCODE" }

    $outSetup = Join-Path $RepoRoot "dist\installer\LocalTTSBridge-Setup.exe"
    if (-not (Test-Path $outSetup)) {
        throw "Expected installer not found: $outSetup"
    }
    Write-Host "[build_installer] Installer created: $outSetup"
} finally {
    Pop-Location
}
