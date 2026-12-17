# NETRA — Crash Detection, Partner Identification and Hit-and-Run Alerts in a Simulated Smart City

Final-year project. Vehicles in the CARLA simulator carry an IMU, GNSS, an RFID tag and a number plate;
three junctions have cameras (ANPR) and RFID readers. A crash detector (Stage 1 ML model + physics rules,
frozen as **v1.8**) finds crashes, names the partner vehicle, detects hit-and-run, and streams everything
live to the AGHAT SETHU website/app. See `NETRA_Project_Summary.pdf` for the full write-up and results.

## Requirements

- Windows, **CARLA 0.9.16** (Town10HD) — not included in this repo
- **Python 3.12**
- **FFmpeg** on `PATH` (only for live H.264 streaming)
- Optional: Tailscale (for the team server targets)

## Setup

1. Download and extract CARLA 0.9.16 for Windows.
2. Copy the contents of this repository into the CARLA root folder (next to `CarlaUE4.exe`).
   The scripts find `PythonAPI/carla` and write output relative to their own location.
3. Create the virtual environment (the launchers expect it at `.venv312`):

   ```powershell
   py -3.12 -m venv .venv312
   .\.venv312\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv312\Scripts\python.exe -m pip install PythonAPI\carla\dist\carla-0.9.16-cp312-cp312-win_amd64.whl
   ```

4. Private settings (never committed):
   - `.netra_servers.env` — team server / app addresses; copy `.netra_servers.env.example` and fill in
   - `.demo_stream.env` — copy `.env.example` and fill in (used by `run_netra_demo.ps1`)
   - `.carla_shared_secret` — the app's Bearer secret (used by `run_netra_app.ps1`),
     or set the `CARLA_SHARED_SECRET` environment variable instead
   - `.stream_publish_pass` — the MediaMTX publisher password for the team server (`-Stream`),
     or set the `STREAM_PUBLISH_PASS` environment variable instead
5. `run_stream.ps1` holds the shared stream settings; set `STREAM_FFMPEG` there to your FFmpeg path.

## Running

One command checks the server, (re)starts CARLA and launches the run in its own window:

```powershell
.\start_run.ps1 aws      # public website (WebRTC + camera/evidence feed)  -> run_netra_demo.ps1
.\start_run.ps1 vivek    # team server over Tailscale                       -> run_netra.ps1 -Stream
.\start_run.ps1 app      # AGHAT SETHU app backend (camera frames, Bearer)  -> run_netra_app.ps1
```

All three targets run the same script, `netra_full_run.py`; one target per run
(`run_netra_app.ps1` switches it to the app format with `NETRA_LIVE_FORMAT=aghat`).

Options: `-Session S9c` (default; also `S9night`, `S9rain`, `S10`, `S10b`), `-Seed <n>`, `-Note "text"`,
`-CheckOnly`. Drive car A in the pygame window; close that window to finish the run.
Each run is saved to `netra_runs\run_NN\` (CSVs, MP4s, crash alerts, console log, `RUN_NOTES.txt`).

## Repository layout

| Path | Purpose |
|---|---|
| `netra_full_run.py` | The simulation + crash detector (v1.8) — website or app feed |
| `netra_sensor_upgrades.py`, `rfid_reader_model.py` | Sensor and UHF RFID reader models |
| `netra_real_traffic.py`, `ngsim_motion_profiles.csv` | Optional real-world (NGSIM) traffic speeds |
| `netra_plate_realism.py`, `assets/number_plates/` | Number-plate rendering |
| `netra_reader_positions.json` | RFID reader positions per junction |
| `streaming/h264_streamer.py` | FFmpeg H.264 → RTSP → MediaMTX (WebRTC) |
| `crash detection model/` | Stage 1 crash model: code, trained model (`models/stage1_clean.pkl`), results |
| `start_run.ps1` | One-command launcher (picks the target) |
| `run_netra.ps1`, `run_netra_demo.ps1`, `run_netra_app.ps1` | Per-target launchers (team server / website / app) |
| `run_stream.ps1` | Shared stream settings; can also start `netra_full_run.py` with streaming directly |

Not in the repo (see `.gitignore`): CARLA itself, virtual environments, run outputs (`netra_runs/`,
`debug_frames/`), the crash model's raw training data and feature cache, and all secrets.
To retrain the crash model, see `crash detection model/README.md` (raw data is listed in `data/MANIFEST.csv`).
