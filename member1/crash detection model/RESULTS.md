# Results: crash detection model vs Member 1's rules

> **FROZEN 2026-10-19 (v1.3): runs recorded after this date are a blind test of this exact setup.**
> - **Live script:** `D:\FINAL_PROJECT\netra_full_run.py`, identical to
>   `reference/netra_full_run_newmodel.py`.
> - **Model and trigger:** the new Stage 1 model `models/stage1_clean.pkl` is the rules' trigger
>   (`CRASH_CANDIDATE_MIN_PROB = 0.35`).
> - **Partner and contact rules:** `IMU_PARTNER_MIN_PROB = 0.0`; **footprint contact rule
>   unchanged** (gap ≤ 0.30 m etc.).
> - **Logging:** collisions and car sizes on every car.
>
> Runs 39–46 have all been seen. The noise-tolerant contact candidates (mutual IMU, combined
> rounds 1–2) were tried on the dev runs and **not adopted**: none met the targets fixed
> beforehand (see "Noise-tolerant contact rule" below). The GPS-noise problem (19 false alarms
> under noise) and the run_46 A/D case (a standing car 0.27 m away taken as partner) remain open.

## Blind test of frozen v1.3 (runs recorded after the freeze, 2026-10-19)
The live script was hash-checked before each run: `8f940839…`, identical to
`reference/netra_full_run_newmodel.py`. Ground truth is `collisions_truth.csv` on every car, and
each car's real size is in `vehicle_footprints.csv`. The scoring is the same as everywhere else in
this report (incident = a car's contacts < 3 s apart, significant ≥ 100 N·s, an alarm matches
within [start − 1 s, end + 5 s]).

| Run | Session | Significant vehicle-incidents (truth) | Found live | False alarms | Crash type wrong |
|---|---|---|---|---|---|
| run_47 | S9night, seed 991 | 5 single-vehicle (building, vegetation, pole ×2, static) | **5/5** | 0 | 0 |
| run_48 | S9rain, seed 992 | 13: 9 single-vehicle + 2 two-car crashes (A–E twice, both cars) | **11/13** | 2 | 2 |
| **Total** | | **18** | **16/18** | **2** | **2** |

Latency on the 16 found: 0.0–1.5 s, mostly ≤ 0.55 s.

**The 2 misses (run_48)** are quick follow-up hits on the same car a few seconds after a bigger
crash: a light 822 N·s knock at 448.1 s, and a building at 481.9 s. The rules suppress repeat
alerts on one car for a few seconds (`CRASH_CONFIRMATION_COOLDOWN_S`,
`SINGLE_VEHICLE_AFTER_CRASH_S`).

**The 2 false alarms and 2 type errors (run_48) are the known run_46 weakness, now seen blind:**
- **360.3 s:** A hit a building; the rules raised "A–E two-vehicle", and E got a false alarm. E
  was not hit then (it was hit later, at 368.2 s, and that crash was caught). The live footprint
  test saw a 0.00 m gap to E about 1 s before A's building hit.
- **395.6 s:** A hit a traffic light; 4 s later the rules raised "A–G two-vehicle", and G got a
  false alarm. G was never hit.

**Reading:** on blind data the frozen setup finds crashes well, including every single-vehicle
hit that wasn't a quick repeat (14/16 single-vehicle found, 2/2 two-car crashes on both cars).
But the footprint contact rule still takes a nearby car as the partner of a single-vehicle crash:
3 cases so far (run_46 seen; run_48 twice, blind). That makes it the main thing to fix. A fix
needs a new approach, because the combined rule (rounds 1–2) didn't meet its targets. Once runs
47–48 are used to design that fix, they become seen data too.

All numbers below come from `python -m src.run_all` and `python -m src.rules_variant` (README),
2026-10-18. They are CARLA simulation results with very few crashes, so read them as exact
counts, not as general accuracy.

## Verdict
1. **Keep the rules as the primary detector, and use the new model as their trigger.** Without
   the old model, the rules start a pair / single-vehicle check only after a ≥ 3.5 g shock. That
   misses half of the gentle two-car contacts (13 of 26). Putting the new model's probability
   where the old model's was, with every rule threshold unchanged, gives **29/33 crashes in the
   fully labelled dev runs and 20/20 ego hits, with 2 false alarms in 44.2 vehicle-hours**. On
   the held-out run_43 it finds 4/5 with 0 false alarms. This is close to the rules *with* the
   retired old model (32/33, 3 false alarms) without depending on it.
2. **The model alone is not good enough.** It finds 12/33, below plain peak-g (19/33).
3. **Stage 2 works on clean CARLA data.** Given the true crash time, the rules call the crash
   type right for 55/58 incidents and name the right partner in 46/49 two-vehicle ones.
   Realistic GPS noise brings that down to 51/58 and 42/49. If the partner car carries no
   sensors, Stage 2 cannot know a partner existed (49/49 then become "single-vehicle"). A
   deployment must therefore report "single-vehicle **or unknown partner**"
   (`stage2.fleet_fully_equipped: false`).
4. **Noise is the biggest open problem.** With 2.5 m GPS noise at 5 Hz plus IMU noise, the
   recommended setup falls to 22/33 crashes with 19 false alarms (0.43 per vehicle-hour). All 19
   are two-vehicle pair confirmations: metre-level GPS fakes the rules' footprint-contact test
   (gap ≤ 0.30 m). Every number that matters for a real deployment is the noisy one.

## Data actually used
- 40 runs: 6.37 h, 8 cars each. Development = 39 runs; **test = run_43** (night, real NGSIM
  speeds), held out and touched once.
- Incident = a car's contacts less than 3 s apart; significant if some contact is ≥ 100 N·s.
  - **Full ground truth (runs 39–43):** 38 significant vehicle-incidents (29 two-vehicle,
    9 single-vehicle) and 3 ignored touches. In dev that is 33 (26 two-vehicle, 7 single);
    in test, 5 (3 two-vehicle, 2 single).
  - **Ego-only ground truth (runs 01–35):** 20 vehicle-incidents (10 ego hits × 2 cars), all
    two-vehicle.
- False-alarm exposure counts only vehicles whose ground truth is complete:
  - dev: 44.15 vehicle-hours; test: 1.15 vehicle-hours
  - the ego car in runs 01–35 is excluded, because its static hits were never recorded (README)

## Stage 1: crash detection (clean, i.e. CARLA's noise-free sensors)
Dev = leave-one-run-out over 39 runs. FA = false alarms on cars with full ground truth.
Intervals are 95 % (Wilson for detection, Garwood for false-alarm rates).

| Setup | Dev: found, full-GT runs (two-veh / single) | Dev: ego hits found | Dev FA (per vehicle-h) | Median latency | Test run_43: found, FA |
|---|---|---|---|---|---|
| **Rules + new model as trigger** (recommended) | **29/33** (23/26, 6/7), 0.72–0.95 | **20/20** | **2 (0.045, 0.005–0.164)** | 0.45 s | 4/5, 0 |
| Rules + old model (as they ran in S10b; replay, reference only) | 32/33 (26/26, 6/7) | 20/20 | 3 (0.068) | 0.35 s | 4/5, 0 |
| Rules without old model (replay) | 19/33 (13/26, 6/7), 0.41–0.73 | 20/20 | 1 (0.023) | 0.55 s | 4/5, 0 |
| Rules, no model, shock trigger lowered to 2.5 g | 29/33 (23/26, 6/7) | 19/20 | 9 (0.204) | 0.38 s | 4/5, 0 |
| New model alone | 12/33 (9/26, 3/7), 0.22–0.53 | 12/20 | 6 (0.136) | 0.10 s | 5/5, 0 |
| Peak \|a\| alone (threshold ≈ 3 g, set on training folds) | 19/33 (13/26, 6/7) | 20/20 | 4 (0.091) | 0.10 s | 5/5, 0 |
| Rules (no model) OR model | 19/33 | 20/20 | 6 (0.136) | 0.20 s | 5/5, 0 |
| Rules (no model) AND model | 12/33 | 12/20 | 1 (0.023) | 0.45 s | 4/5, 0 |
| Live `crash_alerts.csv` (each run's own older rule version) | 23/33 | 4/20 | 15 (0.340) | 0.70 s | 5/5, 0 |

Notes:
- **Lowered trigger:** a 2.5 g trigger matches the recall of the recommended setup but has
  4.5× the false alarms. That breaks the 0.05 / vehicle-hour target fixed before the run, so the
  pre-set rule keeps 3.5 g.
- **The one test miss (run_43 D–E)** is a replay artefact. With the default 4.6 × 2.0 m
  footprint the gap is 0.29 m instead of the live 0.00 m, so the closing-speed waiver doesn't
  apply. The live detector caught it (5/5).
- **The old model's own `is_crash` flag never fired** in any of the 40 runs, even though its
  probability reached 0.79, so as a detector on its own it finds 0 crashes. Its probability only
  mattered as the rules' trigger. It is retired and not part of any recommendation.
- **The "OR" and "AND" combinations** are simple alarm merges. They add nothing over the
  trigger design.
- **Most important model feature:** the peak roll/pitch rate (`rollpitch_peak`), followed by the
  peak jerk. See `results/*/feature_importance.csv` and the plot in `results/*/`.

### Dev misses of the recommended setup (4 of 33)
- **run_40 A–H (409 N·s) and A–F (984 N·s):** slow side scrapes, closing speed < 3 km/h. Both
  cars are counted for A–H.
- **run_41 A static, 415 N·s:** a low-energy scrape along a building.

### False alarms of the recommended setup (dev)
- **run_01 E at 144.0 s and run_22 H at 1184.9 s:** both are "two-vehicle with A" in ego-only
  runs. Checked on 2026-10-19 in the raw data:
  - **run_01 E: probably a real, unrecorded second hit on E.** A takes a 36 g shock and goes
    104 → 0 km/h at 143.6 s, at a 0.00 m footprint gap next to E. E is stopped (0.96 g),
    having been hit at 116.1 s. RUN_NOTES for run_01 list one hit per partner. To confirm,
    look at the run_01 video at t ≈ 143.6 s.
  - **run_22 H: a false alarm.** The ego's collision sensor recorded no vehicle hit in run_22
    ("no ego hits"). H is parked and its IMU shows 0.00 g. The 0.00 m gap comes from the default
    footprint while A passes at 35 km/h; A's 4.2 g at 1187.6 s is A braking to a stop.
- **Unverified ego alarms:** 67 rule alarms on the ego in runs 01–35 are *unverified*, not false
  alarms. Most are 12–61 g shocks with near-total speed loss, i.e. unrecorded wall or pole hits.

## Stage 1 with realistic noise (`results/noisy/`)

| Setup | Dev found, full-GT | Dev ego hits | Dev FA (per vehicle-h) | Test |
|---|---|---|---|---|
| Rules + new model as trigger | 22/33 | 20/20 | 19 (0.430, 0.259–0.672) | 5/5, 0 FA |
| Rules without old model | 18/33 | 18/20 | 8 (0.181) | 5/5, 1 FA |
| Rules (no model) AND model | 10/33 | 14/20 | **0 (0–0.084)** | 4/5, 0 FA |
| New model alone | 11/33 | 15/20 | 5 (0.113) | 4/5, 0 FA |
| Peak \|a\| alone | 17/33 | 19/20 | 7 (0.159) | 5/5, 0 FA |
| Rules, no model, trigger 2.5 g | 27/33 | 18/20 | 785 (17.8) | 5/5, 8 FA |

Noise here means: GPS 2.5 m / 0.5 km/h / 2° held at 5 Hz, and IMU 0.02 g / 0.5 °/s plus a bias
per car. Under noise, no lowered trigger meets the false-alarm target, so the 2.5 g row is only
the script's fallback, not a recommendation. The recommended setup keeps its recall advantage
over rules alone (22 vs 18), but needs noise-aware contact rules before it would be usable.

## Stage 2: two-vehicle vs single-vehicle

| Test of Stage 2 | Crash type correct | Partner correct (two-vehicle) |
|---|---|---|
| Given the true crash time, rules (`stage2_oracle.csv`), clean, all runs | 55/58 | 46/49 |
| … full-GT runs only | 35/38 | 26/29 |
| … test run_43 | 5/5 | 3/3 |
| … logistic regression on the pair features, leave-one-run-out, clean | 56/58 | 47/49 |
| Given the true crash time, rules, noisy | 51/58 | 42/49 |
| On the detections of the recommended setup, clean | 52/53 | 44/45 |
| On the detections of the recommended setup, noisy | 42/47 | 33/39 |
| Partner car removed (not equipped), clean | 49/49 → "single-vehicle" | – |

- **Errors are one-sided.** Every Stage 2 error, clean or noisy, calls a two-vehicle crash
  single-vehicle, never the reverse. Single-vehicle crashes were always called single-vehicle
  (9/9 given the true time).
- **What the evidence was** (clean, full-GT runs, given the true time): mutual IMU impact 14,
  GPS footprint contact only 12, no partner 12. The "GPS contact only" cases exist because CARLA
  cars that are hit while held stopped show almost no IMU response (0.05–0.12 g). A real car
  would show a jolt, so mutual-IMU confirmation should be stronger in real data. That needs to
  be checked.
- **The classifier is not worth the complexity.** It is only 1 incident better than the rules on
  clean data and 1 worse on noisy data, from 49 two-vehicle incidents. With this little data,
  keep the transparent rules.

## How to wire the recommended setup into `netra_full_run.py`
`D:\FINAL_PROJECT\netra_full_run.py` is byte-identical to `reference/netra_full_run_S10b_as_run.py`
(SHA-256 `ff4415f7…`). Use `src/live_trigger.py` with `models/stage1_clean.pkl`. It reproduces
the offline test probabilities on all 16,415 run_43 windows (largest difference 1e-16).

| What | Line in `netra_full_run.py` | Change |
|---|---|---|
| old model loaded (`joblib.load`) | 1814; path search 5195–5210 | load `LiveCrashTrigger(".../models/stage1_clean.pkl")` instead, and feed it every IMU + GPS sample of every car |
| model probability / status taken from the detector | ~3485 (`result["crash_probability"]`) | `probability = trig.probability_at(name, timestamp)`; `status = "IMU_IMPACT_CANDIDATE" if probability >= CRASH_CANDIDATE_MIN_PROB else "NORMAL"`; keep the detector's g / jerk / rotational features |
| `CRASH_CANDIDATE_MIN_PROB = 0.35` | 157 (used at 2869, 3125) | unchanged |
| `IMU_PARTNER_MIN_PROB = 0.20` | 169 (used at 3102) | **set to 0.0 to match what was measured** (see below) |

- **The 0.20 partner check:** the 29/33 result was measured with the partner check using only
  the two physical shock channels (probability gate 0.0). The new model's probabilities are
  calibrated, so a partner car's value is almost always near 0. Keeping 0.20 would therefore
  mostly switch off the dual-IMU path. That combination is untested.
- **Which model file:** `stage1_noisy.pkl` was trained on noise-added data. It has not been
  measured as a trigger on clean data.

## Live check in CARLA: run_44 (2026-10-19, new model wired in)
`netra_full_run.py` was changed as in the table above:
- the new model is loaded; `crash_detector_v2.pkl` is not loaded
- `IMU_PARTNER_MIN_PROB` set to 0.0
- the single-vehicle alert text changed to "single-vehicle or unknown partner"
- a backup is kept as `netra_full_run_before_newmodel.py`; the diff is
  `reference/netra_full_run_newmodel.patch`

The run was one manual drive: session S9c, ClearNoon, seed 961, 428 s, 8 cars, every car at
20 Hz, with collision ground truth on every car.

| | Vehicle-incidents found (truth: 5 two-car crashes = 10, plus 2 single-vehicle) | False alarms | Crash type / partner |
|---|---|---|---|
| **Live, new model as trigger** | **12/12** (median latency 0.45 s; max 3.5 s on the gentle A–C) | **0** | 12/12 correct, every partner right |
| Offline replay of the same setup | 12/12 | 0 | same alerts |
| Rules alone, no model (replay) | 10/12: misses the gentle A–C at 332.5 s (243 N·s, closing 0.7 km/h) on both cars | 0 | – |

The live model probabilities match the offline recomputation on 3,377 logged evidence rows
(largest difference 0.015, 1 row above 0.01; the live heading comes from the last GPS fix). One
manual run is a smoke test, not new evidence of accuracy, but it shows the wired-in model
behaves like the offline results.

### More live runs with the new model (2026-10-19)
From run_45 on, `netra_full_run.py` also writes `vehicle_footprints.csv`: each car's blueprint
and real bounding box (lengths 3.7–5.4 m, widths 1.79–2.24 m, so the 4.6 × 2.0 m default was
wrong for most cars).

| Run | Session | Truth (significant vehicle-incidents) | Live found | False alarms | Crash type wrong | Rules alone (replay) |
|---|---|---|---|---|---|---|
| run_44 | S9c, day | 12 (5 two-car crashes + 2 single) | 12/12 | 0 | 0 | 10/12 |
| run_45 | S9night | 8 (3 two-car + 2 single) | 8/8 | 0 | 0 | 7/8 |
| run_46 | S9rain | 8 (4 two-car crashes; 1 building/pole hit merged into A's incident with a later hit on G) | 8/8 | 1 | 1 | 6/8 |
| **Total** | | **28** | **28/28** | **1** | **1** | 23/28 |

**The run_46 error (t ≈ 216 s):** A drove into a building and a pole. The live rules paired the
crash with D, which was passing 0.27 m away and was never hit. A's crash was still detected,
but its type came out "two-vehicle with D" instead of single-vehicle, and D got a false alarm.
This happened with real car sizes and no GPS noise. It is the weakness of the 0.30 m
footprint-contact test, and the main reason to build the noise-tolerant contact rule (mutual IMU
first, then distance).

## Noise-tolerant contact rule: first test (`python -m src.contact_eval`, `results/contact_rule/`)
**The rule ("mutual IMU first").** A two-car crash needs both cars' IMU peaks ≥ 0.3 g within
0.15 s of each other, with GPS centres ≤ 5 m apart; there is no footprint-gap test. The
single-vehicle check uses the same test to rule out a partner. The thresholds were set before
testing (`config.yaml` → `rules.mutual_imu`). The replay now uses real car sizes from
`vehicle_footprints.csv` (run_45 on).

| Rules + new model as trigger | Dev, 39 runs: found (two-car / single) | Dev false alarms | Live runs 44–46: found | Live false alarms |
|---|---|---|---|---|
| Footprint contact, clean | 49/53 (43/46, 6/7) | 2 | 27/28 | 1 (run_46 D) |
| **Mutual IMU, clean** | 37/53 (31/46, 6/7) | 5 | 26/28 | **0** |
| Footprint contact, noisy | 42/53 (36/46, 6/7) | **19** | 28/28 | 2 |
| **Mutual IMU, noisy** | 35/53 (29/46, 6/7) | **11** | 27/28 | **0** |

On run_43 (test) both rules find 5/5 with 0 false alarms, clean and noisy. "Dev found" counts
the 33 fully labelled incidents plus the 20 ego hits together.

**What this shows:**
- **It fixes the run_46 error** (A's building hit no longer paired with D). It removes every
  live false alarm, and it cuts the noisy dev false alarms from 19 to 11.
- **It loses two-car crashes in CARLA:** 46 → 31 found on dev. A car that is hit while held
  stopped barely shakes in CARLA (0.05–0.12 g), so the pair is never confirmed. The striking car
  is still detected, but as "single-vehicle", and the struck car is missed. A real car would
  feel the jolt, so this loss is largely a simulator artefact. It still means the rule can't be
  judged fairly on this data.
- **Its remaining false alarms** are two cars jolting at the same moment within 5 m. These
  include partners near A's own crashes, a possible unrecorded crash between background cars
  (run_06 D–H), and, under noise, run_42 C–H twice. 0.3 g is too permissive.

**Next:**
- tune `min_g` (for example 0.3 → 1.0 g) and `max_dist_m` on the dev runs only, then re-test once
  on run_43 and runs 44–46
- or combine the two rules: mutual IMU when both cars felt it, footprint contact only when the
  GPS is good

Not yet adopted in `netra_full_run.py`, which still uses footprint contact.

### Combined rule, tuned on the 39 dev runs (`python -m src.contact_tune`; `results/contact_rule/tuning.csv`)
**The rule:** mutual IMU when both cars felt the impact, otherwise the footprint gap test, but
only to a partner that was standing (≤ 2 km/h over the 1.25 s before).

**Tuning:** a grid of min_g {0.3, 0.5, 0.8, 1.0, 1.5} g × max_dist {3, 5, 8} m. The targets were
fixed before looking: clean dev false alarms ≤ 0.05 per vehicle-hour, and full-GT found ≥ 29/33
with two-car ≥ 23/26. The pre-set rule selected **min_g = 1.0 g, max_dist = 3.0 m**: clean dev
29/33 (23/26), 2 false alarms (0.045 / vehicle-h); noisy 22/33 with 11 false alarms, where the
footprint rule had 19.

**Check on the runs already seen** (run_43–46; not a blind test, because run_46 motivated the
change). Rules + new model as trigger:

| Runs | Contact rule | Found | False alarms | Type correct | Partner correct |
|---|---|---|---|---|---|
| dev, clean | footprint | 49/53 | 2 | 48/49 | 42/43 |
| dev, clean | **combined** | 48/53 | 2 | **40/48** | **34/42** |
| dev, noisy | footprint | 42/53 | 19 | 37/42 | 30/36 |
| dev, noisy | **combined** | 41/53 | **11** | 29/41 | 22/35 |
| run_44–46, clean | footprint | 27/28 | 1 | 26/27 | 21/23 |
| run_44–46, clean | **combined** | **23/28** | 1 | 17/23 | 12/19 |
| run_43, clean | both | 4/5 | 0 | | |

**The run_46 A/D case at t ≈ 216 s:** ground truth is A hitting a building and a pole; D is
never hit. D was standing at a red light 0.27 m from A (real footprints).
- **Footprint rule:** A becomes "two-vehicle with D", and D gets a false alarm.
- **Mutual IMU alone:** A becomes single-vehicle (correct), with no false alarm.
- **Combined:** the same error as the footprint rule, because D was standing, so the gap path
  accepts it.

**Decision: not adopted, nothing frozen.** It only helps the noisy false-alarm count, and costs
crash-type and partner accuracy plus live recall. A likely cause: the mutual check takes A's
biggest shock anywhere in the 5 s evidence window, which can belong to an earlier impact.

**What could separate the cases:** for the true partners in all runs, the footprint gap at the
true crash time is 0.00 m in 48 of 49 (max 0.29 m), while D was at 0.27 m.

### Combined rule, round 2 (`python -m src.contact_tune --round 2`; `results/contact_rule/tuning_round2.csv`)
**Setup:** min_g 1.0 g and max_dist 3.0 m kept from round 1; grid of standing-partner gap
{0.05, 0.15, 0.30} m × impact-peak window {1.5, 5.0} s; dev runs only.

**Targets, fixed before looking:** the round-1 targets, plus at most 1 crash-type error and at
most 1 partner error on clean dev detections (the footprint rule's level).

| Clean dev | Found, full GT (two-car) | Ego hits | False alarms | Type errors | Partner errors |
|---|---|---|---|---|---|
| Footprint (current) | 29/33 (23/26) | 20/20 | 2 | **1** | **1** |
| Combined, gap ≤ 0.15–0.30, any window | 29/33 (23/26) | 19/20 | 2 | 8 | 8 |
| Combined, gap ≤ 0.05, any window | 27/33 (21/26) | 19/20 | 2 | 8 | 8 |

With noise, every combined setting gets 11–12 false alarms (footprint: 19), 12 type errors
(footprint: 5) and the same 22/33 found.

**Result:** no combined setting meets the targets, so under the pre-set rule **the footprint rule
is frozen unchanged**. The 8 type/partner errors don't depend on the gap or the window, so they
come from another part of the combined logic, most likely the mutual path choosing or rejecting
partners. That is the place to look next, on the dev runs and with targets fixed first.

## Answers to the brief's questions (from the code and data; Member 1 should confirm)
1. **Rule thresholds** live in `netra_full_run.py`, lines 144–217; the S10b copy is in
   `reference/`. The values are copied verbatim into `src/rules.py`.
   - **They depend on the old model in two places:**
     - a pair check is queued by `crash_probability ≥ 0.35` (`CRASH_CANDIDATE_MIN_PROB`) with an
       impact signature, otherwise only by a ≥ 3.5 g shock
     - the partner's IMU evidence needs probability ≥ 0.20 (`IMU_PARTNER_MIN_PROB`)
   - **What removing the old model does:** the first dependency costs 13 of the 32 dev
     detections. Dropping the second alone changes nothing (19/33 either way).
2. **Clock:** one shared simulation clock for every car (`timestamp_sim` / `frame`), with no
   offsets.
3. **Sensors:** every car has IMU and GPS at 20 Hz until CARLA removes it. The live detector's
   "0.5 s" window is really 5 s at 20 Hz; recomputed and logged features match exactly.

## Limits (please read before quoting any number)
- **Very few crashes:** 33 dev + 5 test fully labelled vehicle-incidents and 20 ego-only, from
  one manual driver. The 95 % intervals are wide: for 29/33 they are 0.72–0.95.
- **Simulator artefacts:** noise-free sensors; hit cars held stopped show no IMU response; and
  the replay uses one footprint for all cars.
- **Development choices were made after looking at dev data.** That covers the Stage 2 rule
  structure (two evidence levels) and the trigger grid. run_43 was not used for any choice. The
  recommended setup reuses the rules' own 0.35 threshold untuned.
- **Ego-only runs:** background-car contacts there were never recorded, so a few "false alarms"
  may be real.

## What would make this decision firmer
- **More fully labelled crash runs:** `collisions_truth.csv` on every car, ideally ≥ 40
  two-vehicle and ≥ 40 single-vehicle significant incidents, including crashes between
  background cars, more drivers and moving struck cars.
- **Log each car's bounding box** (blueprint extent), so the replay uses real footprints.
- **Retune on noisy data,** or replace footprint contact with a noise-tolerant test (for example
  mutual IMU first, then GPS distance < 5 m), and re-measure.
- **Optionally run an external test on VZCrash** (single-vehicle only), after accepting its
  CC BY-NC 4.0 terms and citing Bianconcini et al., IEEE ITSC 2026.
