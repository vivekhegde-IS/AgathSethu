# One command for a whole NETRA run: server check -> (re)start CARLA -> launch the run in its own window.
#
#   .\start_run.ps1 aws            public AGHAT SETHU website (WebRTC + camera/evidence feed)   -> run_netra_demo.ps1
#   .\start_run.ps1 vivek          Vivek's server over Tailscale (WebRTC + backend)              -> run_netra.ps1 -Stream
#   .\start_run.ps1 app            Kaustubh's AGHAT SETHU app backend (camera frames, Bearer)    -> run_netra_app.ps1
#
# Options: -Session S9c (default; also S9night, S9rain, S10, S10b)  -Seed <n> (default: next unused)
#          -Note "text"   -CheckOnly (only test the server, start nothing)
# Only ONE target per run. Finish a run by closing the pygame window (not the console window).
param(
    [Parameter(Mandatory = $true, Position = 0)][ValidateSet("aws", "vivek", "app")][string]$Target,
    [string]$Session = "S9c",
    [int]$Seed = 0,
    [string]$Note = "",
    [switch]$CheckOnly
)
$root = $PSScriptRoot
# Private server addresses (git-ignored .netra_servers.env; see .netra_servers.env.example)
$serversFile = Join-Path $root ".netra_servers.env"
if (Test-Path $serversFile) {
    foreach ($line in Get-Content $serversFile) {
        if ($line -match '^\s*(NETRA_[A-Z_]+)\s*=\s*(.+?)\s*$' -and -not (Get-Item "env:$($Matches[1])" -ErrorAction SilentlyContinue)) { Set-Item "env:$($Matches[1])" $Matches[2] }
    }
}
$launcher = @{ aws = "run_netra_demo.ps1"; vivek = "run_netra.ps1"; app = "run_netra_app.ps1" }[$Target]
$extra = if ($Target -eq "vivek") { @("-Stream") } else { @() }

# 1. Server check (nothing is started if it fails)
if ($Target -eq "vivek") {
    if (-not $env:NETRA_TEAM_HOST) { Write-Host "[START] NETRA_TEAM_HOST not set (.netra_servers.env) - nothing started."; exit 1 }
    $ok = $true
    foreach ($p in 8554, 8001) {
        if (-not (Test-NetConnection $env:NETRA_TEAM_HOST -Port $p -WarningAction SilentlyContinue).TcpTestSucceeded) {
            Write-Host "[START] Vivek's server port $p is not reachable - ask Vivek to start MediaMTX + backend."; $ok = $false
        }
    }
    if (-not $ok) { exit 1 }
    Write-Host "[START] Vivek's server reachable (8554 video, 8001 backend)"
} else {
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root $launcher) -Session $Session -Seed 1 -CheckOnly
    if ($LASTEXITCODE -ne 0) { Write-Host "[START] server check failed - nothing started."; exit 1 }
}
if ($CheckOnly) { Write-Host "[START] check only - nothing started."; exit 0 }

# 2. Seed: next unused (largest seed in any RUN_NOTES + 10)
if ($Seed -le 0) {
    $used = Get-ChildItem (Join-Path $root "netra_runs") -Directory -Filter "run_*" -ErrorAction SilentlyContinue |
        ForEach-Object { Join-Path $_.FullName "RUN_NOTES.txt" } | Where-Object { Test-Path $_ } |
        ForEach-Object { $m = Select-String -Path $_ -Pattern 'seed:\s*(\d+)' | Select-Object -First 1; if ($m) { $m.Matches[0].Groups[1].Value } } |
        Where-Object { $_ } | ForEach-Object { [int]$_ }
    $Seed = [int](($used | Measure-Object -Maximum).Maximum) + 10
}

# 3. (Re)start CARLA and wait for its port
Get-Process CarlaUE4* -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 3
Start-Process (Join-Path $root "CarlaUE4.exe")
Write-Host "[START] CARLA starting..."
Start-Sleep 25
$ready = $false
for ($i = 0; $i -lt 40; $i++) {
    if ((Test-NetConnection 127.0.0.1 -Port 2000 -WarningAction SilentlyContinue).TcpTestSucceeded) { $ready = $true; break }
    Start-Sleep 3
}
if (-not $ready) { Write-Host "[START] CARLA did not open port 2000 - nothing started."; exit 1 }
Start-Sleep 10

# 4. Launch the run in its own window
if (-not $Note) { $Note = "$Target run via start_run.ps1; v1.8 frozen" }
$argsList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-NoExit", "-File", "`"$(Join-Path $root $launcher)`"",
              "-Session", $Session, "-Seed", "$Seed", "-Note", "`"$($Note -replace '"', "'")`"") + $extra   # quoted: Start-Process joins args with spaces
Start-Process powershell -ArgumentList $argsList
Write-Host "[START] $Target run started: session $Session, seed $Seed ($launcher). Drive in the pygame window; close it to finish."
