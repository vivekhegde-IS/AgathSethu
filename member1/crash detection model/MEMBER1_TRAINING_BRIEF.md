# Brief: rebuild the crash-detection model (paste this into your AI assistant)

You are helping Member 1 of a final-year project rebuild a crash-detection model from CARLA
simulator logs. Read this whole brief before writing code. Do not invent numbers; every number
you report must come from running your code on the files below.

## 0. Context
- The old model (`crash_detector_v2.pkl`, RandomForest, July 2026) is retired. Reasons: its synthetic
  data generator is lost (not reproducible); VZCrash rows were in m/s² while synthetic rows were in g
  (the model could separate the sources by units); the code's VZCrash label mapping ('1' = crash)
  disagrees with the official one (0 = crash); its features assume 200 Hz; VZCrash is CC BY-NC 4.0.
  On our runs it scored AUC 0.787, worse than peak g-force alone (0.859).
- Your existing GPS + physics rules stay the primary detector (S10 + S10b: 6 of 6 crashes, 0 false
  alarms). The new model must beat or complement them, measured on the same runs.
- **All training and evaluation run on Member 1's laptop.** Vivek sends a small zip of the folder
  `crash detection model/` (documents, tools, manifest, reference code; no data). Work ONLY inside it.

## Step 0 – set up the data on your laptop (do this first)
1. Unzip `crash detection model/` anywhere on your laptop.
2. Rebuild `data/raw/` from YOUR original run folders (the folder that holds `NETRA_S1_runs_10-16`,
   `S2_runs_17-20`, …, `S10b_run_43` and `netra_runs/run_01…09`; on Vivek's side this was
   `member3/backend/runtime/recordings/netra_runs`):
   `python tools/setup_from_originals.py "<that folder>"`
   It copies 347 files (about 1 GB; originals are only read) and checks each one by SHA-256 against
   `data/MANIFEST.csv`. It must end with "347 files identical to the manifest, 0 missing, 0 different".
   If any file is missing or different, stop and tell Vivek. Do not train on different data.

## 1. The data (already copied and verified; read DATA_INVENTORY.md and data/MANIFEST.csv first)
- 40 runs in `data/raw/<original run folder>/run_XX/`, e.g. `data/raw/S10b_run_43/S10b_run_43/run_43/`,
  `data/raw/NETRA_S1_runs_10-16/run_10/`, `data/raw/netra_runs/run_01/`. 6.37 h of driving, 8 cars (A–H)
  per run = 50.97 vehicle-hours. A = ego (manual), B–H = CARLA Traffic Manager cars.
- Per run, the files to use:
  - `gps_raw_readings.csv`: `timestamp_sim, frame, vehicle_id, plate_number, epc, latitude, longitude,
    altitude, speed_kmh, heading_deg, world_x, world_y, world_z`
  - `imu_all_vehicles_raw_readings.csv`: `timestamp_sim, frame, vehicle_id, plate_number, epc, ax_g, ay_g,
    az_g, gx_deg_s, gy_deg_s, gz_deg_s, speed_kmh`
  - `collisions_truth.csv` (runs 39–43 only): `timestamp_sim, frame, vehicle_id, other, impulse_Ns`
    (`other` = vehicle letter or static actor type, e.g. `static.pole`, `traffic.traffic_light`; one row per
    car per contact frame)
  - `crash_alerts.csv` (rule alerts as they ran live), `imu_detection_results.csv` (old model output,
    one row per vehicle per second, column `crash_probability`), `RUN_NOTES.txt`, `console.log`.
- Measured facts (do not assume otherwise):
  - **GPS and IMU are both exactly 20 Hz** (dt = 0.05 s) for every car in every run. There are no gaps
    > 0.2 s, no duplicate timestamps, and no NaNs. IMU in g with gravity included (az ≈ 1.000 at rest),
    gyro in deg/s, speed in km/h.
  - **One shared simulation clock**: all cars share `timestamp_sim`/`frame`, with no offsets.
  - Every car has GPS and IMU until CARLA removes it (run_39: E, F; run_41: C; run_43: H, G).
  - **All sensors are noise-free.** `world_x/y` and `heading_deg` are CARLA's exact vehicle transform,
    and the GNSS and IMU blueprints have no noise attributes. Treat this as an unrealistic best case (see 7).
  - The run code sets `IMU_SAMPLING_RATE = 200` / `IMU_SENSOR_TICK = 0.005`, but the 0.05 s world step
    caps it at 20 Hz. Never use 200 Hz anywhere.
- Ground truth:
  - **Full (collision sensor on every car): runs 39, 40, 41, 42, 43.** 33 events (same pair grouped,
    new event after 2 s): 17 vehicle–vehicle and 16 vehicle–static, 0 pedestrian/other. With peak impulse
    ≥ 100 N*s: **15 vehicle–vehicle, 15 vehicle–static**. Only 1 vehicle–vehicle event is between two
    background cars (run_43 D–E); only 1 static hit is by a background car (run_40 F–pole). The full event
    list is in DATA_INVENTORY.md.
  - **Ego-only: runs 01–35.** Only "A hit X @ t" from RUN_NOTES: 10 ego–vehicle hits in runs 01, 02,
    03, 04, 20, 21, 27, 33. No impulse values. Background-car contacts and static hits were NOT recorded
    (e.g. run_29 near t ≈ 619 s: a 19.9 g ego shock with speed 60 → 5 km/h and no vehicle hit, likely a static object, missing from the notes).
  - Conditions: run_34, run_39, run_43 night; run_35, run_40 rain; others clear. run_42/43 have real-world
    (NGSIM) traffic speeds.

## 2. Constraints
- Sensors: GPS and IMU only (accel, gyro, plus speed/heading/position from GPS). No camera, no RFID.
- Training data: our CARLA runs only. **No VZCrash, no synthetic generator.** VZCrash may later be used
  only as an optional external test of single-vehicle detection, with citation (Bianconcini et al.,
  "VZCrash: A Large-Scale IMU Dataset of Ego-Vehicle Crashes", IEEE ITSC 2026, arXiv:2606.06074),
  non-commercial (CC BY-NC 4.0), after someone accepts its terms on Hugging Face.
- Everything at the true 20 Hz. Jerk = Δa / 0.05 s. No feature assumes 200 Hz.
- Work only inside `crash detection model/`. Never edit `data/raw/`. Fixed random seeds, `config.yaml`,
  `requirements.txt` (pinned versions), and a `README.md` with exact commands that reproduce every
  number in RESULTS.md.
- Disclose in the README which parts were written with an AI assistant (name it).

## 3. Design: two stages
- **Stage 1, crash detection (per vehicle):** "did vehicle V crash at time t?"
- **Stage 2, crash type:** "two-vehicle crash (and with which vehicle) or single-vehicle crash?"

## 4. Labels (from ground truth only, never from IMU/GPS thresholds)
- Event list: group `collisions_truth.csv` rows by (vehicle, other) with a 2 s gap rule. An event is
  **significant** if peak impulse ≥ 100 N*s. Events below 100 N*s (3 in total: run_39 A–traffic light 0.6,
  run_40 A–D 20.1, run_41 A–E 7.5, a second touch 2.4 s after a big hit) are an IGNORE zone: neither
  positive nor negative. Put the threshold in config.
- Stage 1 positive window: a significant event of that vehicle starts inside the window. For a two-vehicle
  event, BOTH cars get a positive window.
- Ignore zone: windows that start within 3 s after an event (the car is still shaking or being pushed) are
  excluded from training and from false-alarm counting. Put this in config.
- Negatives: all other windows of runs 39–43, plus runs 01–35 with care. Runs 01–35 lack static and
  background-car ground truth, so (a) use their ego hits as positives for A and the hit car, (b) use them
  as negatives, but report false alarms on them separately and list every such alarm (time, vehicle,
  peak g) so Vivek can check whether it was an unrecorded real contact (like run_29 ≈ 619 s).
- Stage 2 label from `other`: a vehicle letter → two-vehicle (partner = that letter); `static.*` /
  `traffic.*` → single-vehicle. For ego-only runs: two-vehicle with the noted partner.
- Hard negatives exist naturally: hard braking, turns, kerbs, stop-and-go (Traffic Manager), slow
  real-speed traffic (run_42, run_43). Do not generate synthetic negatives.

## 5. Stage 1 features (per vehicle, sliding window)
- Window **2.0 s = 40 samples, stride 0.25 s = 5 samples** (justify any change in README). A CARLA impact
  shows as a 1–3-sample spike at 20 Hz; the speed drop and post-event stillness need about 1 s before and
  after; 2 s covers both while keeping latency low.
- Features: peak and RMS of |a| (gravity removed: use a − (0, 0, 1) g in the sensor frame), peak
  longitudinal (ax) and lateral (ay) g, peak jerk (Δa / 0.05), peak |yaw rate| (gz) and peak yaw-rate
  change, GPS speed drop Δv over the window and max deceleration (from `speed_kmh`), heading change,
  post-event stillness (speed < 1 km/h for N s, N in config), and agreement between IMU-integrated
  Δv (∫ ax dt) and GPS Δv.
- Report feature importances. Report a single-feature baseline (peak |a|) on the same windows.

## 6. Stage 2: two-vehicle vs single-vehicle
For each Stage 1 detection on vehicle A at time t:
1. Candidates: all vehicles B whose GPS position is within R of A (R in config, start 10 m, tune on
   training runs only) in t ± 1 s. Use footprint gap if you can (CARLA car about 4.6 × 1.9 m; your rule code
   already computes footprint gaps; reuse it), else centre distance.
2. Pair features per B:
   - |t_peak(A) − t_peak(B)| of IMU impact peaks. One shared clock, so a real contact gives peaks within
     about 0–2 samples (0–0.1 s).
   - Impulse directions in the world frame: rotate (ax, ay) by `heading_deg`. A real two-vehicle contact gives
     roughly opposite directions (report the angle).
   - Simultaneous speed change of both cars (momentum exchange); B's Δv must not be about 0. A stopped car
     that gets hit still shows a jolt.
   - Distance / footprint gap shrinking to about 0 at t; closing speed in the 1 s before t.
3. Decision: if some B has a simultaneous, roughly opposite, mutual impact signature → two-vehicle crash
   with partner B; if no candidate or none matches → single-vehicle crash. If a candidate B exists but has
   no IMU/GPS at t (e.g. removed by CARLA, or in a real deployment not equipped) → output
   **"single-vehicle or unknown partner"**, never a confident wrong type.
4. Build it first as transparent rules. Then, optionally, a small classifier on the pair features. Report both.
   There are only 15 significant two-vehicle events. A learned Stage 2 will be weak; say so.

## 7. Noise (required)
All CARLA sensors here are noise-free. Every result must be reported twice: (a) clean, and (b) with
noise added at feature-extraction time (fixed seed; parameters in config). Suggested starting values:
GPS position σ = 2.5 m and speed σ = 0.5 km/h, GPS downsampled to 5 Hz (hold last fix); IMU accel σ = 0.02 g,
gyro σ = 0.5 deg/s, small constant bias per car. Never train on clean data and test only clean.

## 8. Model
- Small and interpretable: gradient boosting (e.g. sklearn HistGradientBoosting / LightGBM) or
  RandomForest with limited depth (≤ 6–8). Class weights for imbalance; probability calibration
  (isotonic or Platt) fitted inside the training folds only.
- The rules stay primary. Evaluate three setups: (1) rules alone, (2) model alone, (3) rules + model
  (e.g. the model confirms rule alarms, or flags candidates the rules missed). Say which you recommend and why.

## 9. Evaluation (this decides whether we keep the model)
- Split BY RUN, never by random windows. **Hold out run_43 entirely as the final test** (night, real
  speeds; 2 two-vehicle events including the only background-car crash D–E, and 3 static hits). Do
  leave-one-run-out cross-validation on the rest (runs with ground-truth events: 01–04, 20, 21, 27, 33,
  39–42; all 40 runs contribute negatives). Choose thresholds only on training folds. Touch run_43 once.
- Event-level metrics: crashes detected / total (exact counts, e.g. "13/15"); false alarms per hour of
  driving per vehicle, separately for clear, rain and night runs, and separately for full-GT vs ego-only runs;
  detection latency (s from ground-truth start to alarm); crash-type accuracy (two-vehicle vs single) and
  partner correctly identified. Confusion matrix for crash type. Wilson or Clopper-Pearson intervals for every rate.
- Baselines on the same splits:
  1. **Your rules**, re-run offline with the current code (`reference/netra_full_run_S10b_as_run.py`,
     i.e. the S9c post_run rules) on every run. Do not just reuse `crash_alerts.csv`, because older runs ran
     older rule versions. Use your replay tool, and state its version.
  2. Peak |a| threshold alone (threshold chosen on training folds).
  3. The old model, for reference only, from `imu_detection_results.csv` (`crash_probability`, 1 s steps).
- Per-run results table (runs as rows) and the noise / no-noise comparison.

## 10. Deliverables (send back as a real .zip, with its size in bytes)
`crash detection model/` containing `src/` (features, labels, train, eval, stage2), `config.yaml`,
`requirements.txt`, `README.md`, `models/` (saved model + feature list + version + training data hash),
`results/` (per-run tables, metrics JSON, plots, list of all false alarms), and `RESULTS.md`: an honest
summary of where the model helps, where the rules are better, and what more data is needed. Do not include
`data/raw/` in the zip (Vivek has the same files; the manifest proves it). Vivek will re-run your README
commands to check that the numbers reproduce.

Also send, separately: **`crash_model_files.zip` from the old July project** (the old model
`crash_detector_v2.pkl`, its training/feature code and every data-preparation script, including any VZCrash
loading code), placed in `netra_runs/`. Do not edit these files before zipping. Vivek needs them to confirm
whether the old model was trained with the VZCrash labels flipped (official: 0 = crash, 1 = near-miss).

## 11. Before you start, answer these (short, in RESULTS.md or a separate note)
1. The exact rule thresholds in force now, and where they live. Vivek read these from
   `reference/netra_full_run_S10b_as_run.py`; confirm or correct: `GPS_CONTACT_GAP_M = 0.30`,
   `GPS_PAIR_MAX_GAP_M = 1.5`, `GPS_EITHER_PRE_SPEED_MIN_KMH = 2.0`, `GPS_RELATIVE_SPEED_COLLISION_MIN_KMH = 8.0`,
   `SINGLE_IMU_STRONG_G = 3.0`, `SINGLE_IMU_HIGH_PROB = 0.55`, `IMU_IMPACT_G_MIN = 1.50`,
   `PAIR_REPEAT_SUPPRESS_S = 6.0`, `PAIR_CHECK_MAX_WAIT_S = 6.0`, `SINGLE_VEHICLE_AFTER_CRASH_S = 5.0`, and the
   single-vehicle rule (≥ 3.5 g with speed loss / near-stop). Which of them depend on the old model's
   probability, and how will the rules work once the old model is removed?
2. Vivek measured one shared clock and 20 Hz for every car. Confirm nothing in your replay changes that.
3. Vivek measured IMU + GPS on every car until removal. Confirm no car lacks a sensor.
4. Can you record more crash runs with full ground truth (target ≥ 40 two-vehicle and ≥ 40 single-vehicle
   significant events, including background-car crashes and different drivers)? Stage 2 needs them.
