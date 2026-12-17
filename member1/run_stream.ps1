# Starts a simulation script with H.264 streaming to the website (MediaMTX on NETRA_TEAM_HOST).
# Run from PowerShell:   .\run_stream.ps1                      (netra_full_run.py)
# Also the shared STREAM_* settings file read by run_netra.ps1 / run_netra_app.ps1 -Stream.
# The publisher password is NOT stored here: env var STREAM_PUBLISH_PASS, else the private
# file .stream_publish_pass (git-ignored).
param([string]$Script = "netra_full_run.py")
if (-not $env:STREAM_PUBLISH_PASS) {
    $passFile = Join-Path $PSScriptRoot ".stream_publish_pass"
    if (Test-Path $passFile) { $env:STREAM_PUBLISH_PASS = (Get-Content $passFile -Raw).Trim() }
}

# Server address from the private .netra_servers.env. Set-Item (not "$env:X = ...") on purpose:
# run_netra.ps1 / run_netra_app.ps1 copy only the literal '$env:STREAM_X = "..."' lines below.
$serversFile = Join-Path $PSScriptRoot ".netra_servers.env"
if ((Test-Path $serversFile) -and -not $env:NETRA_TEAM_HOST) {
    $m = Select-String -Path $serversFile -Pattern '^\s*NETRA_TEAM_HOST\s*=\s*(.+?)\s*$' | Select-Object -First 1
    if ($m) { $env:NETRA_TEAM_HOST = $m.Matches[0].Groups[1].Value }
}
Set-Item env:STREAM_RTSP_BASE "rtsp://$($env:NETRA_TEAM_HOST):8554"
$env:STREAM_PUBLISH_USER = "carla"
# Keep above CARLA's 20 Hz; 30 carries every sim frame with fewer packets than 60.
$env:STREAM_FPS          = "30"
# Needs a DIRECT Tailscale connection (same hotspot/LAN): 3 cams x 3 Mbit/s.
# Over the DERP relay (~2.3 Mbit/s total) use 600 and STREAM_WIDTH/HEIGHT 960/540.
$env:STREAM_BITRATE_KBPS = "3000"
$env:STREAM_WIDTH        = "0"       # 0 = native 1280x720
$env:STREAM_HEIGHT       = "0"
$env:STREAM_ENCODER      = "auto"    # nvenc if it works, else x264
$env:STREAM_NVENC_PRESET = "p4"      # p1 fastest .. p7 best quality
# FFmpeg 8.0.1: its NVENC works with NVIDIA driver 577 (FFmpeg 9 needs driver 610+).
$env:STREAM_FFMPEG       = "C:\ffmpeg8\bin\ffmpeg.exe"

# Use the active venv's python if one is activated, else .venv312.
$python = if ($env:VIRTUAL_ENV) { "python" } else { Join-Path $PSScriptRoot ".venv312\Scripts\python.exe" }
Set-Location $PSScriptRoot
& $python $Script
