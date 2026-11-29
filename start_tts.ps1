param(
    [string]$Backend = "",
    [int]$Speaker = -1,
    [string]$IrodoriUrl = "",
    [string]$Voice = "",
    [string]$Caption = "",
    [int]$Port = 0,
    [switch]$NoWarmup
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$serverPy = Join-Path $scriptDir "server.py"
$configJson = Join-Path $scriptDir "config.json"

$cfg = Get-Content -Path $configJson -Raw -Encoding UTF8 | ConvertFrom-Json
if ([string]::IsNullOrWhiteSpace($Backend)) {
    $Backend = $cfg.backend
}

$effectiveIrodoriUrl = if (-not [string]::IsNullOrWhiteSpace($IrodoriUrl)) { $IrodoriUrl } else { [string]$cfg.irodori.url }
$isRemoteIrodori = ($Backend -eq "irodori") -and ($effectiveIrodoriUrl -notmatch '^https?://(127\.0\.0\.1|localhost)(:|/|$)')

function Test-Voicevox {
    try {
        $v = curl.exe -s --max-time 2 "http://127.0.0.1:50021/version"
        return ($null -ne $v -and $v.Trim().Length -gt 0)
    } catch {
        return $false
    }
}

function Test-Irodori {
    try {
        $h = curl.exe -s --max-time 2 "http://127.0.0.1:8088/health"
        return ($null -ne $h -and $h -match '"status"\s*:\s*"ok"')
    } catch {
        return $false
    }
}

$startedWslEngine = $false
$engineProc = $null

try {
    if ($Backend -eq "irodori") {
        if ($isRemoteIrodori) {
            Write-Host "[start_tts] Using remote Irodori-TTS-Server: $effectiveIrodoriUrl (skipping local WSL2 startup)"
        } elseif (Test-Irodori) {
            Write-Host "[start_tts] Irodori-TTS-Server is already running on 127.0.0.1:8088."
        } else {
            Write-Host "[start_tts] Starting WSL2 Irodori-TTS-Server (port 8088)..."
            $engineProc = Start-Process -FilePath "wsl.exe" `
                -ArgumentList 'bash -lc "cd ~/irodori-tts-server && PYTHONUNBUFFERED=1 ~/.local/bin/uv run --no-sync python -m irodori_openai_tts --host 0.0.0.0 --port 8088 >/tmp/irodori_start.log 2>&1"' `
                -PassThru -WindowStyle Hidden
            $startedWslEngine = $true

            $ready = $false
            for ($i = 0; $i -lt 60; $i++) {
                if (Test-Irodori) {
                    $ready = $true
                    break
                }
                Start-Sleep -Seconds 1
            }
            if (-not $ready) {
                $irLog = ""
                try { $irLog = (wsl.exe bash -lc "tail -n 25 /tmp/irodori_start.log 2>/dev/null || true") -join "`n" } catch {}
                throw "Irodori-TTS-Server did not respond on 127.0.0.1:8088 within 60 seconds.`n$irLog"
            }
            Write-Host "[start_tts] Irodori-TTS-Server ready on 127.0.0.1:8088."
        }
    } elseif ($Backend -eq "voicevox") {
        if (Test-Voicevox) {
            Write-Host "[start_tts] VOICEVOX is already running on 127.0.0.1:50021."
        } else {
            Write-Host "[start_tts] Starting WSL2 VOICEVOX engine (port 50021)..."
            $engineProc = Start-Process -FilePath "wsl.exe" `
                -ArgumentList 'bash -lc "cd ~/voicevox_engine/linux-cpu-x64 && ./run --host 0.0.0.0 --port 50021 >/tmp/voicevox_start.log 2>&1"' `
                -PassThru -WindowStyle Hidden
            $startedWslEngine = $true

            $ready = $false
            for ($i = 0; $i -lt 60; $i++) {
                if (Test-Voicevox) {
                    $ready = $true
                    break
                }
                Start-Sleep -Seconds 1
            }
            if (-not $ready) {
                $vvLog = ""
                try { $vvLog = (wsl.exe bash -lc "tail -n 20 /tmp/voicevox_start.log 2>/dev/null || true") -join "`n" } catch {}
                throw "VOICEVOX engine did not respond on 127.0.0.1:50021 within 60 seconds.`n$vvLog"
            }
            $ver = curl.exe -s --max-time 2 "http://127.0.0.1:50021/version"
            Write-Host "[start_tts] VOICEVOX ready ($ver)."
        }
    }

    $pyArgs = @($serverPy, "--backend", $Backend)
    if ($Speaker -ge 0) { $pyArgs += @("--speaker", "$Speaker") }
    if (-not [string]::IsNullOrWhiteSpace($IrodoriUrl)) { $pyArgs += @("--irodori-url", $IrodoriUrl) }
    if (-not [string]::IsNullOrWhiteSpace($Voice)) { $pyArgs += @("--voice", $Voice) }
    if (-not [string]::IsNullOrWhiteSpace($Caption)) { $pyArgs += @("--caption", $Caption) }
    if ($Port -gt 0) { $pyArgs += @("--port", "$Port") }
    if ($NoWarmup) { $pyArgs += @("--no-warmup") }

    Write-Host "[start_tts] Starting TTS bridge server (backend=$Backend, Ctrl+C to stop)..."
    & python @pyArgs
} finally {
    if ($startedWslEngine) {
        if ($Backend -eq "irodori") {
            Write-Host "[start_tts] Stopping WSL2 Irodori-TTS-Server..."
            try { wsl.exe bash -lc "pkill -f 'python -m irodori_openai_tts' 2>/dev/null || true" | Out-Null } catch {}
        } elseif ($Backend -eq "voicevox") {
            Write-Host "[start_tts] Stopping WSL2 VOICEVOX engine..."
            try { wsl.exe bash -lc "pkill -f 'voicevox_engine/linux-cpu-x64/run' 2>/dev/null || true" | Out-Null } catch {}
        }
        if ($engineProc -and -not $engineProc.HasExited) {
            try { $engineProc.Kill() } catch {}
        }
    }
    Write-Host "[start_tts] Stopped."
}
