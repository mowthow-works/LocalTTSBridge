@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_tts.ps1" -Backend voicevox %*
pause
