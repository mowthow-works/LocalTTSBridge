<#
.SYNOPSIS
    Fetch and verify official VOICEVOX Engine (Windows CPU standalone) into %LOCALAPPDATA%\LocalTTSBridge\voicevox_engine.
.DESCRIPTION
    Downloads VOICEVOX Engine 0.26.2 (Windows CPU, ~1.8 GB) from official GitHub Releases,
    verifies its SHA256 digest, and extracts it into %LOCALAPPDATA%\LocalTTSBridge\voicevox_engine.

    Notice:
      - Download size is approximately 1.8 GB (extracted ~2.5 GB).
      - Generated audio is subject to each VOICEVOX character's Terms of Use
        and credit attribution requirements (see https://voicevox.hiroshiba.jp/).
#>
[CmdletBinding()]
param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"

$EngineVersion = "0.26.2"
$AssetName = "voicevox_engine-windows-cpu-0.26.2.7z.001"
$DownloadUrl = "https://github.com/VOICEVOX/voicevox_engine/releases/download/$EngineVersion/$AssetName"
$ExpectedSha256 = "55824CE0267A121C5D8F47C7D5D82A08B5C072F8417FDDD20DC4096AC47AEAAA"

$InstallRoot = Join-Path $env:LOCALAPPDATA "LocalTTSBridge\voicevox_engine"
$ExistingRunExe = Get-ChildItem -Path $InstallRoot -Filter "run.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1

if ($ExistingRunExe -and (-not $Force)) {
    Write-Host "[fetch_voicevox] VOICEVOX Engine is already installed at: $($ExistingRunExe.FullName)"
    exit 0
}

Write-Host "========================================================================"
Write-Host " VOICEVOX Engine $EngineVersion (Windows CPU Standalone) Installer"
Write-Host "  Download size : ~1.8 GB"
Write-Host "  Install path  : $InstallRoot"
Write-Host "  Terms of Use  : Generated voices follow each character's Terms of Use"
Write-Host "                  and credit rules (https://voicevox.hiroshiba.jp/)."
Write-Host "========================================================================"

$tmpBase = Join-Path $env:TEMP ("localttsbridge_vv_" + [guid]::NewGuid().ToString("N"))
$tmpArchive = Join-Path $tmpBase $AssetName

try {
    New-Item -ItemType Directory -Path $tmpBase -Force | Out-Null
    Write-Host "[fetch_voicevox] Downloading $DownloadUrl ..."
    if (Get-Command curl.exe -ErrorAction SilentlyContinue) {
        & curl.exe -fSL --retry 3 $DownloadUrl -o $tmpArchive
        if ($LASTEXITCODE -ne 0) {
            throw "curl.exe failed with exit code $LASTEXITCODE"
        }
    } else {
        Invoke-WebRequest -Uri $DownloadUrl -OutFile $tmpArchive -UseBasicParsing
    }

    Write-Host "[fetch_voicevox] Verifying SHA256 ..."
    $actualHash = (Get-FileHash -Path $tmpArchive -Algorithm SHA256).Hash
    if ($actualHash -ne $ExpectedSha256) {
        throw "SHA256 mismatch! expected=$ExpectedSha256 actual=$actualHash"
    }
    Write-Host "[fetch_voicevox] SHA256 verified: $actualHash"

    if (Test-Path $InstallRoot) {
        Remove-Item -Path $InstallRoot -Recurse -Force
    }
    New-Item -ItemType Directory -Path $InstallRoot -Force | Out-Null

    Write-Host "[fetch_voicevox] Extracting archive to $InstallRoot ..."
    $sevenZip = Get-Command 7z -ErrorAction SilentlyContinue
    if ($sevenZip) {
        & $sevenZip.Source x $tmpArchive "-o$InstallRoot" -y | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "7z extraction failed with exit code $LASTEXITCODE" }
    } elseif (Get-Command tar.exe -ErrorAction SilentlyContinue) {
        & tar.exe -xf $tmpArchive -C $InstallRoot
        if ($LASTEXITCODE -ne 0) {
            throw "tar.exe failed to extract .7z.001 (exit code $LASTEXITCODE). Please install 7-Zip or install official VOICEVOX from https://voicevox.hiroshiba.jp/."
        }
    } else {
        throw "Neither 7z nor tar.exe found. Please install 7-Zip or install official VOICEVOX from https://voicevox.hiroshiba.jp/."
    }

    $installedRun = Get-ChildItem -Path $InstallRoot -Filter "run.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $installedRun) {
        throw "run.exe was not found after extraction under $InstallRoot"
    }
    Write-Host "[fetch_voicevox] Installed successfully: $($installedRun.FullName)"
} finally {
    if (Test-Path $tmpBase) {
        Remove-Item -Path $tmpBase -Recurse -Force -ErrorAction SilentlyContinue
    }
}
