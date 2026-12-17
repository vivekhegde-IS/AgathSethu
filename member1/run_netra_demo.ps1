# DEMO launcher: as run_netra.ps1 -Stream, but to the public AGHAT SETHU demo server
# (WebRTC via its MediaMTX + camera/evidence WebSocket). Private values: .demo_stream.env.
#   .\run_netra_demo.ps1 -Session S9c -Seed 1241
#
# One NETRA data-collection run (member1_handoff\NETRA_MEMBER1_GUIDE.md, section 5).
#
#   .\run_netra.ps1 -Session S1 -Seed 101
#
# Before the run : moves the stale live_evidence_stream.jsonl / multimodal_errors.log aside
#                  (guide section 4) into debug_frames\_stale\<time>\
# During the run : netra_full_run.py with the session's settings, box log + frame index ON,
#                  H.264 viewing stream OFF (keeps the bandwidth for the backend feed)
# After the run  : copies multimodal_evidence + the 3 MP4 recordings + console log into the
#                  next free netra_runs\run_NN and writes RUN_NOTES.txt (guide section 6)
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8night", "S8rain", "LIVEcheck", "S9night", "S9rain", "S9c", "S10", "S10b")]
    [string]$Session,
    [Parameter(Mandatory = $true)][int]$Seed,
    [string]$Note = "",
    [switch]$Smoke,         # test run: same settings, nothing copied to netra_runs
    [switch]$NoOcclusion,   # S9c without the instance camera
    [switch]$CheckOnly      # run the demo-server pre-checks only, then stop (nothing started)
)

$root = $PSScriptRoot
$evidence = Join-Path $root "debug_frames\multimodal_evidence"
$runsDir = Join-Path $root "netra_runs"

# Session table (guide section 5). Sim minutes are SIMULATED time (~2x on the wall clock).
$sessions = @{
    "S1"      = @{ purpose = "calibration set (main result)";            minutes = "75 total, several runs"; env = @{} }
    "S2"      = @{ purpose = "test set - DIFFERENT DAY / seeds than S1"; minutes = "40 total";               env = @{} }
    "S3"      = @{ purpose = "ghost tags (stationary-tag null)";         minutes = "20";                     env = @{ RFID_GHOST_TAGS_PER_JUNCTION = "2"; RFID_GHOST_DISTANCE_M = "7" } }
    "S4"      = @{ purpose = "4 antennas per junction";                  minutes = "40";                     env = @{ RFID_ANTENNAS_PER_JUNCTION = "4"; RFID_ANTENNA_RADIUS_M = "6" } }
    "S5"      = @{ purpose = "short reports (negative evidence)";        minutes = "20";                     env = @{ RFID_REPORT_INTERVAL_S = "0.2" } }
    "S6"      = @{ purpose = "reader clock offsets";                     minutes = "20";                     env = @{ RFID_CLOCK_OFFSETS_S = '{"J01":0.3,"J02":-0.2,"J03":0.6}' } }
    "S7"      = @{ purpose = "stopped cars: NO positions file; also stop the ego 30-60 s within 5 m of a reader"; minutes = "20"; env = @{}; noPositions = $true }
    "S8night" = @{ purpose = "weather: ClearNight";                      minutes = "20 (2 runs x 10-11)";                     env = @{ NETRA_WEATHER = "ClearNight" } }
    "S8rain"  = @{ purpose = "weather: HardRainNoon";                    minutes = "20 (2 runs x 10-11)";                     env = @{ NETRA_WEATHER = "HardRainNoon" } }
    "LIVEcheck" = @{ purpose = "live-backend check, S8 setup, weather ClearNoon"; minutes = "5-6";                        env = @{ NETRA_WEATHER = "ClearNoon" } }
    "S9night" = @{ purpose = "crash fix + realistic plates, weather ClearNight"; minutes = "7-8";                         env = @{ NETRA_WEATHER = "ClearNight"; NETRA_PLATE_REAL = "1" } }
    "S9rain"  = @{ purpose = "crash fix + realistic plates, weather HardRainNoon"; minutes = "7-8";                       env = @{ NETRA_WEATHER = "HardRainNoon"; NETRA_PLATE_REAL = "1" } }
    "S9c"     = @{ purpose = "live check of the fixed crash detector + realistic plates, weather ClearNoon"; minutes = "7-8"; env = @{ NETRA_WEATHER = "ClearNoon"; NETRA_PLATE_REAL = "1"; NETRA_PLATE_OCCLUSION = "1" } }
    "S10"     = @{ purpose = "real-world traffic speeds (NGSIM), weather ClearNoon, no deliberate crashes"; minutes = "8"; env = @{ NETRA_WEATHER = "ClearNoon"; NETRA_PLATE_REAL = "1"; NETRA_REAL_TRAFFIC = "1"; NETRA_REAL_TRAFFIC_SEED = "$Seed" } }
    "S10b"    = @{ purpose = "real-world traffic speeds (NGSIM) at night, weather ClearNight, no deliberate crashes"; minutes = "8-10"; env = @{ NETRA_WEATHER = "ClearNight"; NETRA_PLATE_REAL = "1"; NETRA_REAL_TRAFFIC = "1"; NETRA_REAL_TRAFFIC_SEED = "$Seed" } }
}
$s = $sessions[$Session]

# --- environment: start clean, then common + session settings -------------------------
Get-ChildItem env: | Where-Object { $_.Name -like "RFID_*" -or $_.Name -like "NETRA_*" } |
    ForEach-Object { Remove-Item "env:$($_.Name)" }
$env:RFID_RNG_SEED = "$Seed"
$env:NETRA_BOX_LOG = "1"
$env:NETRA_FRAME_INDEX = "1"
$env:STREAM_ENABLED = "0"
$env:PYTHONUNBUFFERED = "1"
if (-not $s.noPositions) { $env:RFID_READER_POSITIONS_FILE = "netra_reader_positions.json" }
foreach ($k in $s.env.Keys) { Set-Item "env:$k" $s.env[$k] }
if ($NoOcclusion) { Remove-Item env:NETRA_PLATE_OCCLUSION -ErrorAction SilentlyContinue }

# --- DEMO SERVER: WebRTC (MediaMTX) + camera/evidence WebSocket on the public AGHAT SETHU server ---
# The 4 private values (RTSP base, publisher user + password, wss URL with ?token=) come from
# .demo_stream.env (KEY=value lines); they are never printed. The token sits INSIDE the wss URL
# and netra_full_run.py prints that URL, so after the run the token is masked in the logs.
$Stream = $true
$streamPath = "internet"
$envFile = Join-Path $root ".demo_stream.env"
if (-not (Test-Path $envFile)) { Write-Host "[NETRA DEMO] $envFile not found. Run not started."; exit 1 }
foreach ($line in Get-Content $envFile) {
    if ($line -match '^\s*(STREAM_RTSP_BASE|STREAM_PUBLISH_USER|STREAM_PUBLISH_PASS|CARLA_EVIDENCE_WS)\s*=\s*(.+?)\s*$') {
        Set-Item "env:$($Matches[1])" $Matches[2]
    }
}
foreach ($k in "STREAM_RTSP_BASE", "STREAM_PUBLISH_USER", "STREAM_PUBLISH_PASS", "CARLA_EVIDENCE_WS") {
    if (-not (Get-Item "env:$k" -ErrorAction SilentlyContinue)) { Write-Host "[NETRA DEMO] $k missing in $envFile. Run not started."; exit 1 }
}
$wsShown = $env:CARLA_EVIDENCE_WS -replace 'token=[^&]+', 'token=*****'
# Non-secret stream settings as in run_stream.ps1 (encoder, ffmpeg path, 30 fps).
foreach ($line in Get-Content (Join-Path $root "run_stream.ps1")) {
    if ($line -match '^\s*\$env:(STREAM_(FPS|ENCODER|NVENC_PRESET|FFMPEG))\s*=\s*"([^"]*)"') { Set-Item "env:$($Matches[1])" $Matches[3] }
}
$env:STREAM_ENABLED = "1"
# Public internet, no Tailscale: a moderate start so a normal upload link copes.
# WebRTC 3 x 1000 kbit/s at 960x540 (~3 Mbit/s); backend JPEGs 1280x720 q65 (boxes stay in native
# pixels), 1 per 2 s per camera (~1.5 Mbit/s).
$env:STREAM_BITRATE_KBPS = "1000"; $env:STREAM_WIDTH = "960"; $env:STREAM_HEIGHT = "540"
$env:NETRA_LIVE_JPEG_QUALITY = "65"; $env:NETRA_LIVE_JPEG_INTERVAL_S = "2.0"

# Pre-checks before CARLA is touched: RTSP port open, wss handshake accepted with the token.
$rtspUri = [Uri]$env:STREAM_RTSP_BASE
if (-not (Test-NetConnection $rtspUri.Host -Port $rtspUri.Port -WarningAction SilentlyContinue).TcpTestSucceeded) {
    Write-Host "[NETRA DEMO] RTSP $($rtspUri.Host):$($rtspUri.Port) not reachable. Run not started."; exit 1
}
$wsPython = Join-Path $root ".venv312\Scripts\python.exe"
$wsCheck = & $wsPython -I -c "import os, websocket`ntry:`n    websocket.create_connection(os.environ['CARLA_EVIDENCE_WS'], timeout=10).close(); print('OK')`nexcept Exception as e:`n    c = getattr(e, 'status_code', None)`n    print('HTTP %s (token rejected?)' % c if c else type(e).__name__)" 2>&1
if ("$wsCheck" -ne "OK") { Write-Host "[NETRA DEMO] WebSocket $wsShown refused: $wsCheck. Run not started."; exit 1 }
Write-Host ("[NETRA DEMO] stream ON: WebRTC -> {0} ({1} kbit/s per camera, {2}x{3}); camera/evidence feed -> {4} (handshake OK)" -f `
    $env:STREAM_RTSP_BASE, $env:STREAM_BITRATE_KBPS, $env:STREAM_WIDTH, $env:STREAM_HEIGHT, $wsShown)
if ($CheckOnly) { Write-Host "[NETRA DEMO] checks only - nothing started."; exit 0 }

# --- guide section 4: move stale cumulative files aside -------------------------------
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$stale = Join-Path $root "debug_frames\_stale\$stamp"
foreach ($f in "live_evidence_stream.jsonl", "multimodal_errors.log", "traffic_speeds.csv") {   # traffic_speeds.csv: only S10 runs write it
    $p = Join-Path $evidence $f
    if (Test-Path $p) {
        New-Item -ItemType Directory -Force $stale | Out-Null
        Move-Item $p $stale
        Write-Host "[NETRA RUN] moved stale $f -> $stale"
    }
}

# --- next run folder --------------------------------------------------------------------
New-Item -ItemType Directory -Force $runsDir | Out-Null
$last = Get-ChildItem $runsDir -Directory -Filter "run_*" |
    ForEach-Object { [int]($_.Name -replace "\D", "") } | Sort-Object | Select-Object -Last 1
$runName = "run_{0:D2}" -f ([int]$last + 1)
$dst = Join-Path $runsDir $runName

Write-Host "[NETRA RUN] $runName  session $Session ($($s.purpose)), target $($s.minutes) sim min, seed $Seed"
Get-ChildItem env: | Where-Object { $_.Name -like "RFID_*" -or $_.Name -like "NETRA_*" } |
    ForEach-Object { Write-Host "   $($_.Name)=$($_.Value)" }

# --- run --------------------------------------------------------------------------------
$python = if ($env:VIRTUAL_ENV) { "python" } else { Join-Path $root ".venv312\Scripts\python.exe" }
$log = Join-Path $root "debug_frames\netra_console_$stamp.log"
Set-Location $root
& cmd /c "`"$python`" netra_full_run.py 2>&1" | Tee-Object -FilePath $log

# netra_conditions.json records every STREAM_* variable, including the MediaMTX publisher password:
# blank it before anything is copied into the run folder.
$cond = Join-Path $evidence "netra_conditions.json"
if (Test-Path $cond) {
    $c = [System.IO.File]::ReadAllText($cond)
    [System.IO.File]::WriteAllText($cond, ($c -replace '"STREAM_PUBLISH_PASS":\s*"[^"]*"', '"STREAM_PUBLISH_PASS": "*****"'))
}

# netra_full_run.py printed the wss URL (with its token): mask it before anything is copied.
$token = ([regex]::Match($env:CARLA_EVIDENCE_WS, 'token=([^&]+)')).Groups[1].Value
if ($token -and (Test-Path $log)) {
    $text = [System.IO.File]::ReadAllText($log)
    [System.IO.File]::WriteAllText($log, $text.Replace($token, "*****"), [System.Text.Encoding]::Unicode)
}
$env:CARLA_EVIDENCE_WS = $wsShown     # RUN_NOTES below shows the masked URL only

# --- save (guide section 6) -------------------------------------------------------------
if ($Smoke) { Write-Host "[NETRA RUN] smoke test - not saved (files left in $evidence, log $log)"; exit 0 }
if (Test-Path $dst) { Write-Host "[NETRA RUN] $dst already exists - NOT saving"; exit 1 }
Copy-Item $evidence $dst -Recurse
foreach ($n in 1, 2, 3) {
    $mp4 = Join-Path $root "debug_frames\camera_junction_${n}_v22_final_visible_anpr_recording.mp4"
    if (Test-Path $mp4) { Copy-Item $mp4 $dst }
}
Copy-Item $log (Join-Path $dst "console.log")

$out = Get-Content $log
$i = ($out | Select-String "FINAL VALIDATION" | Select-Object -First 1).LineNumber
$summary = if ($i) { $out[$i..($i + 8)] | Where-Object { $_ -notmatch "^=+$" } } else { @("(no FINAL VALIDATION block - run ended early; see console.log)") }
$runId = ([regex]::Match(($out -join "`n"), "run_id=([0-9a-f-]+)")).Groups[1].Value
$removed = ($out | Select-String "VEHICLE REMOVED" | ForEach-Object { $_.Line }) -join "; "
$envLines = Get-ChildItem env: | Where-Object { $_.Name -like "RFID_*" -or $_.Name -like "NETRA_*" } |
    ForEach-Object { "  $($_.Name)=$($_.Value)" }
# Ego contacts from the ground-truth collision sensors (a new contact = >1 s after the last row)
$contacts = @()
$truth = Join-Path $dst "collisions_truth.csv"
if (Test-Path $truth) {
    $last = @{}
    foreach ($r in (Import-Csv $truth | Where-Object { $_.vehicle_id -eq "A" })) {
        $t = [double]$r.timestamp_sim
        if (-not $last.ContainsKey($r.other) -or $t - $last[$r.other] -gt 1.0) {
            $contacts += ("  t={0:N2}s  A hit {1}  impulse {2} N*s" -f $t, $r.other, $r.impulse_Ns)
        }
        $last[$r.other] = $t
    }
    if (-not $contacts) { $contacts = @("  none") }
} else { $contacts = @("  (no collisions_truth.csv)") }
$collisionLines = $out | Select-String "^\[COLLISION\]" | ForEach-Object { "  $($_.Line)" }
if (-not $collisionLines) { $collisionLines = @("  none") }
$notes = @(
    "$runName  ($(Get-Date -Format 'yyyy-MM-dd HH:mm'), run_id $runId)",
    "session: $Session - $($s.purpose) (session target $($s.minutes) sim min)",
    "script: netra_full_run.py + netra_sensor_upgrades.py, rfid_reader_model.py from member1_handoff",
    "weather: $(if ($env:NETRA_WEATHER) { $env:NETRA_WEATHER } else { 'default (map weather)' })   seed: $Seed",
    "note: $Note",
    "env:") + $envLines + @(
    "  STREAM_ENABLED=$env:STREAM_ENABLED   (H.264/RTSP viewing stream only - see streams: below)",
    "  stream: $(if ($Stream) { "WebRTC ON via $env:STREAM_RTSP_BASE, Tailscale path $streamPath, $env:STREAM_BITRATE_KBPS kbit/s per camera, $($env:STREAM_WIDTH)x$($env:STREAM_HEIGHT) (0 = native), $env:STREAM_FPS fps, encoder $env:STREAM_ENCODER; backend $env:CARLA_EVIDENCE_WS, backend JPEGs $(if ($env:NETRA_LIVE_JPEG_INTERVAL_S) { "1280x720 quality $env:NETRA_LIVE_JPEG_QUALITY, 1 per $env:NETRA_LIVE_JPEG_INTERVAL_S s per camera (lowered for the relay; MP4s stay full 1280x720 ~20 fps)" } else { 'native 1280x720, 5 per s per camera' })" } else { 'off' })",
    "vehicles removed by CARLA: $(if ($removed) { $removed } else { 'none' })",
    "plates: $(if ($env:NETRA_PLATE_REAL -eq '1') { 'REALISTIC (0.52 x 0.12 m, scene-lit, no outline); ' + $(if ($env:NETRA_PLATE_OCCLUSION -eq '1') { 'instance camera ON - plates hidden behind other cars' } else { 'instance camera OFF - plates are NOT hidden behind other cars' }) } else { 'painted 1.20 x 0.30 m white (old)' })",
    "streams: STREAM_ENABLED only switches the H.264/RTSP -> WebRTC VIEWING stream (MediaMTX); the backend camera feed (camera_frame JPEGs + evidence over the WebSocket) runs whenever CARLA_EVIDENCE_WS is set (console: [LIVE WS] endpoint configured)",
    "traffic: $(if ($env:NETRA_REAL_TRAFFIC -eq '1') { "REAL speeds ON (netra_real_traffic.py, NGSIM urban, seed $env:NETRA_REAL_TRAFFIC_SEED); speed call: tm.set_desired_speed(vehicle, kmh) at release + at each junction reader-field entry; log traffic_speeds.csv ($((Import-Csv (Join-Path $dst 'traffic_speeds.csv') -ErrorAction SilentlyContinue | Measure-Object).Count) settings)" } else { 'Traffic Manager default (10% below the speed limit)' })",
    "ego contacts (collisions_truth.csv, ground truth):") + $contacts + @(
    "detector alerts ([COLLISION] lines):") + $collisionLines + @(
    "summary:") + ($summary | ForEach-Object { "  $_" }) + @(
    "files: multimodal_evidence (incl. vehicle_boxes.csv, camera_frames_index.csv, netra_conditions.json, collisions_truth.csv, traffic_speeds.csv when S10), 3 MP4s, console.log")
$notes | Set-Content (Join-Path $dst "RUN_NOTES.txt") -Encoding utf8

$size = (Get-ChildItem $dst -File | Measure-Object Length -Sum).Sum / 1MB
Write-Host ("[NETRA RUN] saved {0} ({1:N0} MB)" -f $dst, $size)
foreach ($f in "vehicle_boxes.csv", "camera_frames_index.csv", "netra_conditions.json") {
    $p = Join-Path $dst $f
    Write-Host ("   {0,-26} {1}" -f $f, $(if (Test-Path $p) { "{0:N0} bytes" -f (Get-Item $p).Length } else { "MISSING" }))
}
