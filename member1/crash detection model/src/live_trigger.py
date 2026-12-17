"""Live use of the Stage 1 model as the rules' trigger (the setup measured as
"rules_new_model_trigger" in RESULTS.md). Feed every 20 Hz sample of every car; ask for the
probability when the rules need it.

    from live_trigger import LiveCrashTrigger           # with this src/ folder on sys.path
    trig = LiveCrashTrigger(r"...\\crash detection model\\models\\stage1_clean.pkl")
    trig.add_sample("A", t, ax, ay, az, gx, gy, gz, speed_kmh, heading_deg)   # every sample
    p = trig.probability_at("A", t)                     # max over windows ending in (t - 1 s, t]

Wiring into netra_full_run.py, exactly as measured (rule thresholds unchanged):
  - where the IMU worker gets `result` from IMUCrashDetectorV2 (crash_probability, ~line 3485),
    use probability = trig.probability_at(name, timestamp) and
    status = "IMU_IMPACT_CANDIDATE" if probability >= CRASH_CANDIDATE_MIN_PROB else "NORMAL";
    keep the detector's g_force_peak / jerk_peak / rotational_shock features as they are;
  - the partner check (line 3102) was measured WITHOUT the probability part
    (IMU_PARTNER_MIN_PROB effectively 0.0, the two physical channels only). Keeping 0.20 with the new,
    calibrated probabilities is untested and would mostly disable the dual-IMU path.
Features are computed by src/features.py (the same code as training), so live and offline agree.
"""
import pickle
import sys
from collections import deque
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.features import window_features  # noqa: E402


class LiveCrashTrigger:
    def __init__(self, model_path, rate_hz=20.0, warmup_s=1.5):
        pk = pickle.load(open(model_path, "rb"))
        self.model, self.iso, self.features = pk["model"], pk["iso"], pk["features"]
        self.threshold = pk["threshold"]
        self.cfg = {"data": {"rate_hz": rate_hz},
                    "stage1": {"window_s": pk["window_s"], "stride_s": pk["stride_s"],
                               "stillness_kmh": 1.0, "stillness_tail_s": 1.0}}
        self.W = int(round(pk["window_s"] * rate_hz))
        self.S = int(round(pk["stride_s"] * rate_hz))
        self.warmup_s = warmup_s
        self.buf, self.count, self.t0, self.probs = {}, {}, {}, {}

    def add_sample(self, vehicle, t, ax, ay, az, gx, gy, gz, speed_kmh, heading_deg):
        """ax, ay, az in g with gravity (CARLA IMU), gyro in deg/s, GPS speed km/h, heading deg."""
        b = self.buf.setdefault(vehicle, deque(maxlen=self.W))
        self.t0.setdefault(vehicle, t)
        b.append((t, ax, ay, az, gx, gy, gz, speed_kmh, heading_deg))
        n = self.count[vehicle] = self.count.get(vehicle, 0) + 1
        # same window ends as offline: every stride once the 2 s window is full, after warm-up
        if len(b) == self.W and (n - self.W) % self.S == 0 and b[0][0] >= self.t0[vehicle] + self.warmup_s:
            s = pd.DataFrame(list(b), columns=["t", "ax", "ay", "az", "gx", "gy", "gz", "speed", "heading"])
            f = window_features(self.cfg, s)
            raw = self.model.predict_proba(f[self.features].to_numpy(np.float32))[:, 1]
            p = float(self.iso.predict(raw)[0])
            self.probs.setdefault(vehicle, deque(maxlen=64)).append((t, p))
            return p
        return None

    def probability_at(self, vehicle, t, span_s=1.0):
        return max([p for tt, p in self.probs.get(vehicle, ()) if t - span_s < tt <= t] or [0.0])

    def alarm(self, vehicle, t):
        """Model-alone decision (not the recommended use): probability >= the trained threshold."""
        return self.probability_at(vehicle, t) >= self.threshold
