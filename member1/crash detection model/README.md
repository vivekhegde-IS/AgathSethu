# Crash detection model (NETRA, CARLA runs)

A two-stage, GPS + IMU crash detector trained only on our own CARLA runs at the true 20 Hz.
Member 1's GPS + physics rules stay the primary detector; this folder measures whether a small
model beats or complements them. The results and an honest verdict are in `RESULTS.md`.

- **Stage 1** (per vehicle): did this car crash in the last 2 s? Gradient-boosted trees
  (scikit-learn `HistGradientBoostingClassifier`, depth 4) on 21 features of 2 s windows
  (40 samples, stride 0.25 s), with isotonic calibration.
- **Stage 2** (per detection): two-vehicle or single-vehicle crash, and with which car. These are
  transparent rules on pair features (simultaneous IMU peaks, opposite impact directions, partner
  speed change, footprint contact, closing speed), plus an optional logistic regression.

## Data
- `data/raw/` holds byte-identical copies of the 40 run folders (347 files; SHA-256 values in
  `data/MANIFEST.csv`). The originals are never written to. See `DATA_INVENTORY.md`.
- Labels come only from ground truth: `collisions_truth.csv` (runs 39–43, every car) and the ego
  hits written in `RUN_NOTES.txt` (runs 01–35, ego only). They never come from IMU thresholds.
- Not used: VZCrash, the old synthetic generator, and runs 36–38 (a backend check, a failed run
  and an aborted run; not part of the verified set).

## Reproduce every result
From this folder, on Windows (Git Bash or PowerShell):

```
# 1. environment (Python 3.12)
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt

# 2. data: copy from the original run folders and check every file against the manifest
.venv\Scripts\python tools\setup_from_originals.py "D:\FINAL_PROJECT\netra_runs"
#    must print: 347 files identical to the manifest, 0 missing, 0 different

# 3. features, rule replay, leave-one-run-out training, final model, test, Stage 2, plots
.venv\Scripts\python -m src.run_all              # clean and noisy variants
.venv\Scripts\python -m src.run_all --variant clean

# 4. rule variants without the old model, incl. the recommended "rules + new model as trigger"
.venv\Scripts\python -m src.rules_variant      # needs step 3 (feature cache + window scores)
```
Run times on the development laptop: about 25 min per variant for step 3 and about 15 min per
variant for step 4. Run one variant at a time if memory is short.

Delete `cache/` to rebuild the features from `data/raw/`. Every random choice uses `seed: 42`
from `config.yaml` (negative subsampling, model seeds, noise). Run k of the leave-one-run-out
loop uses seed 42 + 100·k, and run i's noise uses seed 42000 + i.

## Layout
| Path | What |
|---|---|
| `config.yaml` | every tunable number: window/stride, label rules, model, threshold target, Stage 2 limits, noise |
| `src/common.py` | loading, ground-truth events → incidents, noise, confidence intervals |
| `src/features.py` | Stage 1 window features and labels |
| `src/rules.py` | offline replay of Member 1's S10b rules (thresholds copied verbatim) |
| `src/stage2.py` | Stage 2 pair features and decision |
| `src/run_all.py` | training, leave-one-run-out evaluation, final model, test, reports |
| `src/rules_variant.py` | rules without the old model: lowered shock triggers, and the recommended "rules + new model as trigger" |
| `src/contact_eval.py` | footprint vs noise-tolerant mutual-IMU contact rule, clean and noisy, dev + run_43 + live runs 44–46 (`results/contact_rule/`) |
| `src/live_trigger.py` | sample-by-sample use of the saved model inside `netra_full_run.py` (wiring in `RESULTS.md`) |
| `models/stage1_<variant>.pkl/.json` | final model (trained on the 39 development runs), feature list, threshold, version, manifest hash |
| `results/<variant>/` | `summary.csv`, `metrics.json`, `per_run*.csv`, `incidents.csv`, `false_alarms.csv`, `stage2_*.csv`, `feature_importance.csv`, plot |
| `tools/` | inventory, copy and manifest scripts |

## Method (short)
- **Label unit:** a vehicle's collision events less than 3 s apart form one *incident*. An
  incident is significant if some contact is ≥ 100 N·s; weaker touches are an ignore zone.
- **Window labels:** positive if a significant incident of that car starts inside the window.
  Windows starting up to 3 s after an incident are ignored, as is the 1.5 s sensor warm-up.
  Everything else is negative, including hard braking, turns, kerbs and stop-and-go.
- **Ground-truth coverage:** in runs 01–35 only the ego's hits on other *vehicles* were recorded.
  The ego's own static hits are missing: A has 472 windows above 10 g there, up to 61 g with
  100 → 0 km/h, while the largest negative window in the fully labelled runs is 3.6 g. So the
  ego's windows in runs 01–35 are never negatives. Its alarms there are reported as *unverified*
  rather than false alarms, and its hours there are not false-alarm exposure. Its recorded vehicle
  hits stay positives, and cars B–H keep their negatives (config `ego_only_untrusted_vehicles`).
- **Partner propagation:** a car hit while held stopped often shows almost no IMU response
  (10 % of positive windows peak below 0.2 g). So when Stage 2 names a partner for a model or
  peak-g alarm, the partner is alarmed too, the same way the rules alarm both cars of a pair.
- **Splits:** by run, never by window. run_43 (night, real traffic speeds) is held out and
  touched once by the final model. Leave-one-run-out runs over the other 39 runs. Calibration and
  the alarm threshold are fitted only on each fold's training runs, using inner 5-fold grouped CV.
- **Threshold:** the lowest one that keeps training-run false alarms ≤ 0.05 per vehicle-hour.
- **Event-level metrics:** an alarm counts as a detection if it falls in [incident start − 1 s,
  incident end + 5 s] for the same car. Any other alarm is a false alarm. Results are reported as
  exact counts, with Wilson 95 % intervals for detection rates and Garwood intervals for
  false-alarm rates.
- **Setups compared on the same runs:**
  - the rules replayed without the old model (how they work once it is removed)
  - the rules replayed with the old model's logged probability, as they ran
  - the live `crash_alerts.csv`
  - the model alone
  - rules OR model
  - rules AND model
  - peak |a| alone
  - the old model (reference only)
- **Noise:** CARLA's sensors here are noise-free, so everything also runs on a *noisy* copy:
  - GPS: 2.5 m position, 0.5 km/h speed and 2° heading noise, held at 5 Hz
  - IMU: 0.02 g / 0.5 °/s white noise plus a constant bias per car

## Known limits
- The rule replay uses one footprint (4.6 × 2.0 m) for every car, because the real bounding
  boxes were not logged. This changes a few contact gaps: run_43 D–E is 0.29 m in the replay but
  was 0.00 m live. The live `crash_alerts.csv` is reported alongside for that reason.
- Runs 01–35 also never recorded contacts between background cars, so any such contact counts
  as a false alarm on B–H. Every false or unverified alarm is listed in `false_alarms.csv` with
  its peak g and speed so it can be checked.

## AI assistance
The code in `src/`, `tools/`, this README, `RESULTS.md`, `DATA_INVENTORY.md` and
`MEMBER1_TRAINING_BRIEF.md` were written with an AI assistant (Claude, Anthropic's Claude Code,
model Claude Opus 5.5). The rule logic in `src/rules.py` is a port of Member 1's
`netra_full_run.py` rules, which were also written with Claude Code. The authors chose the design,
checked the outputs, and are responsible for the results.
