# APP TRIAL launcher (AGHAT SETHU): same as run_netra.ps1, but the live feed goes to the app:
# camera frames only, in the app's JSON shape, with "Authorization: Bearer <CARLA_SHARED_SECRET>"
# (env var, else the private file .carla_shared_secret; never printed). No WebRTC/MediaMTX.
# run_netra.ps1 (Vivek) is unchanged and still works as before.
#
#   .\run_netra_app.ps1 -Session S9c -Seed 1201
#
# Before the run it checks <app>/health and stops if the app is not up.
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
    [string]$AppWs = "",       # the app's WebSocket (default: NETRA_APP_WS in .netra_servers.env)
    [string]$AppHost = "",     # its Tailscale machine name (default: NETRA_APP_HOST)
    [switch]$CheckOnly                                             # pre-checks only, nothing started
)
$Stream = $false   # this launcher never starts the WebRTC/MediaMTX stream

$root = $PSScriptRoot
# Private server addresses (git-ignored .netra_servers.env; see .netra_servers.env.example)
$serversFile = Join-Path $root ".netra_servers.env"
if (Test-Path $serversFile) {
    foreach ($line in Get-Content $serversFile) {
        if ($line -match '^\s*(NETRA_[A-Z_]+)\s*=\s*(.+?)\s*$' -and -not (Get-Item "env:$($Matches[1])" -ErrorAction SilentlyContinue)) { Set-Item "env:$($Matches[1])" $Matches[2] }
    }
}
if (-not $AppWs) { $AppWs = $env:NETRA_APP_WS }
if (-not $AppHost) { $AppHost = $env:NETRA_APP_HOST }
if (-not $AppWs -or -not $AppHost) { Write-Host "[NETRA APP] NETRA_APP_WS / NETRA_APP_HOST not set (.netra_servers.env). Run not started."; exit 1 }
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

# --- -Stream: H.264 -> RTSP -> MediaMTX -> WebRTC, plus the backend JPEG/evidence feed ---
# The STREAM_* settings (and the publisher password) are read from run_stream.ps1 so the
# password lives in one file only. Over a Tailscale DERP relay (~2.3 Mbit/s total) the
# bitrate and size are lowered as run_stream.ps1's own note says.
$streamPath = "off"

# --- APP TRIAL: AGHAT SETHU camera feed, WebRTC off ---------------------------------------
$env:STREAM_ENABLED = "0"
$env:NETRA_LIVE_FORMAT = "aghat"    # netra_full_run.py: app JSON shape, camera frames only, Bearer auth

# 1. Is the app machine's Tailscale address still the one in -AppWs?
$tsExe = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
if (-not $tsExe) { $tsExe = "C:\Program Files\Tailscale\tailscale.exe" }
$appUri = [Uri]$AppWs
try {
    $peers = (& $tsExe status --json | ConvertFrom-Json).Peer.PSObject.Properties.Value
    $peer = $peers | Where-Object { $_.HostName -eq $AppHost } | Select-Object -First 1
    if (-not $peer) { Write-Host "[NETRA APP] Tailscale has no peer named '$AppHost'. Run not started."; exit 1 }
    $currentIp = @($peer.TailscaleIPs | Where-Object { $_ -match '^\d+\.\d+\.\d+\.\d+$' })[0]
    if ($appUri.Host -notmatch '^\d+\.\d+\.\d+\.\d+$') {
        # A name (wss://<machine>.<tailnet>.ts.net): keep it - the TLS certificate is for the name.
        Write-Host "[NETRA APP] Tailscale: '$AppHost' is $currentIp (online: $($peer.Online)); using the name $($appUri.Host)"
    } elseif ($currentIp -ne $appUri.Host) {
        Write-Host "[NETRA APP] '$AppHost' is now $currentIp (not $($appUri.Host)) - using $currentIp"
        $AppWs = $AppWs.Replace($appUri.Host, $currentIp); $appUri = [Uri]$AppWs
    } else { Write-Host "[NETRA APP] Tailscale: '$AppHost' is still $currentIp (online: $($peer.Online))" }
} catch { Write-Host "[NETRA APP] could not read 'tailscale status' ($($_.Exception.Message)); using $($appUri.Host)" }
$env:CARLA_EVIDENCE_WS = $AppWs

# 2. Shared secret: environment variable, else the local private file (one line). Never printed.
if (-not $env:CARLA_SHARED_SECRET) {
    $secretFile = Join-Path $root ".carla_shared_secret"
    if (Test-Path $secretFile) { $env:CARLA_SHARED_SECRET = (Get-Content $secretFile -Raw).Trim() }
}
if (-not $env:CARLA_SHARED_SECRET) {
    Write-Host "[NETRA APP] no CARLA_SHARED_SECRET (env var or $root\.carla_shared_secret). Run not started."
    exit 1
}
Write-Host "[NETRA APP] shared secret loaded ($($env:CARLA_SHARED_SECRET.Length) characters, not shown)"
$appHealth = "$(if ($appUri.Scheme -eq 'wss') { 'https' } else { 'http' })://$($appUri.Host):$($appUri.Port)/health"
try {
    $h = Invoke-WebRequest -Uri $appHealth -UseBasicParsing -TimeoutSec 10
    Write-Host "[NETRA APP] $appHealth -> HTTP $($h.StatusCode) $($h.Content)"
} catch {
    Write-Host "[NETRA APP] $appHealth is NOT reachable ($($_.Exception.Message)) - start the app first. Run not started."
    exit 1
}
# /health can be OK while the WebSocket is refused (run_70: 403 Forbidden on every handshake),
# so open (and close) one WebSocket before starting anything.
$wsPython = Join-Path $root ".venv312\Scripts\python.exe"
# The secret goes to the child through its environment (CARLA_SHARED_SECRET), not the command line.
$wsCheck = & $wsPython -I -c "import os, sys, websocket`ntry:`n    websocket.create_connection(sys.argv[1], timeout=5, header={'Authorization': 'Bearer ' + os.environ['CARLA_SHARED_SECRET']}).close(); print('OK')`nexcept Exception as e:`n    s = getattr(e, 'status_code', None)`n    print('authentication rejected (HTTP %s) - check CARLA_SHARED_SECRET' % s if s in (401, 403) else type(e).__name__ + ': ' + str(e).split(' -+-+-')[0])" $AppWs 2>&1
if ("$wsCheck" -ne "OK") {
    Write-Host "[NETRA APP] WebSocket $AppWs refused: $wsCheck. Run not started."
    exit 1
}
Write-Host "[NETRA APP] authenticated WebSocket handshake OK: $AppWs (no frame sent yet)"
$ping = (& $tsExe ping --c 3 $(if ($currentIp) { $currentIp } else { $appUri.Host }) 2>&1) -join " "
$appPath = if ($ping -match "via DERP") { "relay" } elseif ($ping -match "pong") { "direct" } else { "unknown" }
# The app stores every frame, so start modestly (spec: about 2-4 FPS): 1280x720 quality 65
# (~90-125 KB per JPEG), 1 frame per 1.0 s per camera = 3 FPS total on a direct link,
# 1 per 1.5 s per camera = 2 FPS total (~1.9 Mbit/s) over the ~2.3 Mbit/s DERP relay.
$env:NETRA_LIVE_JPEG_QUALITY = "65"
$env:NETRA_LIVE_JPEG_INTERVAL_S = if ($appPath -eq "direct") { "1.0" } else { "1.5" }
Write-Host ("[NETRA APP] live feed -> {0} (Tailscale path {1}); JPEGs {2}" -f $AppWs, $appPath, `
    $(if ($env:NETRA_LIVE_JPEG_INTERVAL_S) { "1280x720 q$env:NETRA_LIVE_JPEG_QUALITY, 1 per $env:NETRA_LIVE_JPEG_INTERVAL_S s per camera" } else { "native, 5 per s per camera" }))
if ($CheckOnly) { Write-Host "[NETRA APP] checks only - nothing started."; exit 0 }

if ($Stream) {
    foreach ($line in Get-Content (Join-Path $root "run_stream.ps1")) {
        if ($line -match '^\s*\$env:(STREAM_[A-Z_]+)\s*=\s*"([^"]*)"') { Set-Item "env:$($Matches[1])" $Matches[2] }
    }
    $passFile = Join-Path $root ".stream_publish_pass"   # private, git-ignored
    if (-not $env:STREAM_PUBLISH_PASS -and (Test-Path $passFile)) { $env:STREAM_PUBLISH_PASS = (Get-Content $passFile -Raw).Trim() }
    $env:STREAM_ENABLED = "1"
    if (-not $env:NETRA_TEAM_HOST) { Write-Host "[NETRA APP] NETRA_TEAM_HOST not set (.netra_servers.env). Run not started."; exit 1 }
    $env:STREAM_RTSP_BASE = "rtsp://$($env:NETRA_TEAM_HOST):8554"
    $env:CARLA_EVIDENCE_WS = "ws://$($env:NETRA_TEAM_HOST):8001/ws/carla/cameras"
    $tsExe = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
    if (-not $tsExe) { $tsExe = "C:\Program Files\Tailscale\tailscale.exe" }
    $ping = (& $tsExe ping --c 3 $env:NETRA_TEAM_HOST 2>&1) -join " "
    $streamPath = if ($ping -match "via DERP") { "relay" } elseif ($ping -match "pong") { "direct" } else { "unknown" }
    if ($streamPath -ne "direct") {
        # ~2.3 Mbit/s budget: WebRTC 3 x 450 kbit/s (~1.35) + backend JPEGs ~0.75 Mbit/s.
        # Backend frames stay 1280x720 (the 'vehicles' boxes are in native pixels); measured
        # ~120 KB base64 per frame at quality 65 -> 1 frame per 4 s per camera.
        $env:STREAM_BITRATE_KBPS = "450"; $env:STREAM_WIDTH = "960"; $env:STREAM_HEIGHT = "540"
        $env:NETRA_LIVE_JPEG_QUALITY = "65"; $env:NETRA_LIVE_JPEG_INTERVAL_S = "4.0"
    }
    Write-Host ("[NETRA RUN] stream ON: WebRTC via {0}, Tailscale path {1} -> {2} kbit/s per camera, {3}x{4}; backend feed {5}" -f `
        $env:STREAM_RTSP_BASE, $streamPath, $env:STREAM_BITRATE_KBPS, $env:STREAM_WIDTH, $env:STREAM_HEIGHT, $env:CARLA_EVIDENCE_WS)
}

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
    "script: netra_full_run.py (single script, app mode NETRA_LIVE_FORMAT=aghat) +netra_sensor_upgrades.py, rfid_reader_model.py from member1_handoff",
    "weather: $(if ($env:NETRA_WEATHER) { $env:NETRA_WEATHER } else { 'default (map weather)' })   seed: $Seed",
    "note: $Note",
    "env:") + $envLines + @(
    "  STREAM_ENABLED=$env:STREAM_ENABLED   (H.264/RTSP viewing stream only - see streams: below)",
    "  APP TRIAL (AGHAT SETHU): camera_frame JSON {type, camera_id CAM-J0x, junction_id, image_base64, event_time} ONLY, Bearer auth from CARLA_SHARED_SECRET (not stored here); no evidence, no crash alerts (app sends no acks) -> $AppWs (health OK + authenticated handshake OK at start, Tailscale path $appPath); JPEGs $(if ($env:NETRA_LIVE_JPEG_INTERVAL_S) { "1280x720 quality $env:NETRA_LIVE_JPEG_QUALITY, 1 per $env:NETRA_LIVE_JPEG_INTERVAL_S s per camera" } else { 'native 1280x720, 5 per s per camera' }); WebRTC/MediaMTX OFF; launcher run_netra_app.ps1",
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
