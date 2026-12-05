<#
.SYNOPSIS
    Fetch and verify Windows x64 LAME (lame.exe) into bin/lame.exe.
.DESCRIPTION
    Downloads LAME 3.100.1 (64-bit Windows build) from RareWares, verifies
    both the archive SHA256 and extracted lame.exe SHA256, and places
    lame.exe into the repository's bin/ directory.
#>
[CmdletBinding()]
param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"

$LameVersion = "3.100.1"
$DownloadUrl = "https://www.rarewares.org/files/mp3/lame3.100.1-x64.zip"
$ExpectedZipSha256 = "9A9C815203316E5203847E93100C6ACF0D5D7A5BE7744C9018825DED037052E7"
$ExpectedExeSha256 = "CDEE20466AC2D1B6442FE83EDE488586683BBACAC0FC653900637292E735B97B"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$BinDir = Join-Path $RepoRoot "bin"
$TargetExe = Join-Path $BinDir "lame.exe"

if ((Test-Path $TargetExe) -and (-not $Force)) {
    $currentHash = (Get-FileHash -Path $TargetExe -Algorithm SHA256).Hash
    if ($currentHash -eq $ExpectedExeSha256) {
        Write-Host "[fetch_lame] bin/lame.exe (LAME $LameVersion) is already present and verified."
        exit 0
    }
    Write-Warning "[fetch_lame] Existing bin/lame.exe hash mismatch ($currentHash). Re-downloading..."
}

New-Item -ItemType Directory -Path $BinDir -Force | Out-Null

$tmpBase = Join-Path $env:TEMP ("localttsbridge_lame_" + [guid]::NewGuid().ToString("N"))
$tmpZip = Join-Path $tmpBase "lame.zip"
$tmpExtract = Join-Path $tmpBase "extract"

try {
    New-Item -ItemType Directory -Path $tmpBase -Force | Out-Null
    Write-Host "[fetch_lame] Downloading LAME $LameVersion from $DownloadUrl ..."
    if (Get-Command curl.exe -ErrorAction SilentlyContinue) {
        & curl.exe -fSL --retry 3 $DownloadUrl -o $tmpZip
        if ($LASTEXITCODE -ne 0) {
            throw "curl.exe failed with exit code $LASTEXITCODE"
        }
    } else {
        Invoke-WebRequest -Uri $DownloadUrl -OutFile $tmpZip -UseBasicParsing
    }

    $actualZipHash = (Get-FileHash -Path $tmpZip -Algorithm SHA256).Hash
    if ($actualZipHash -ne $ExpectedZipSha256) {
        throw "ZIP SHA256 mismatch! expected=$ExpectedZipSha256 actual=$actualZipHash"
    }
    Write-Host "[fetch_lame] Archive SHA256 verified: $actualZipHash"

    Expand-Archive -Path $tmpZip -DestinationPath $tmpExtract -Force
    $extractedExe = Join-Path $tmpExtract "lame.exe"
    if (-not (Test-Path $extractedExe)) {
        throw "lame.exe not found inside archive."
    }

    $actualExeHash = (Get-FileHash -Path $extractedExe -Algorithm SHA256).Hash
    if ($actualExeHash -ne $ExpectedExeSha256) {
        throw "lame.exe SHA256 mismatch! expected=$ExpectedExeSha256 actual=$actualExeHash"
    }

    Copy-Item -Path $extractedExe -Destination $TargetExe -Force
    Write-Host "[fetch_lame] Installed and verified: $TargetExe (SHA256=$actualExeHash)"
} finally {
    if (Test-Path $tmpBase) {
        Remove-Item -Path $tmpBase -Recurse -Force -ErrorAction SilentlyContinue
    }
}
