"""Stage 1 windows: per vehicle, 2 s sliding windows (40 samples at 20 Hz), stride 0.25 s.
Every feature uses dt = 0.05 s (the measured rate); nothing assumes 200 Hz."""
import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view as swv

from .common import G

FEATURES = [
    "amag_peak", "amag_rms", "ax_peak", "ay_peak", "az_dyn_peak", "jerk_peak",
    "yaw_rate_peak", "yaw_acc_peak", "rollpitch_peak",
    "v_start", "v_end", "v_max", "v_min", "dv_gps", "v_drop", "decel_peak_g",
    "heading_change", "heading_rate_peak", "still_tail", "dv_imu", "dv_mismatch",
]


def window_features(cfg, s):
    """Features of every window of one vehicle. s: DataFrame from common.load_signals."""
    hz = cfg["data"]["rate_hz"]
    dt = 1.0 / hz
    W = int(round(cfg["stage1"]["window_s"] * hz))
    S = int(round(cfg["stage1"]["stride_s"] * hz))
    lag = S                                    # 0.25 s differences for speed / heading rates
    tail = int(round(cfg["stage1"]["stillness_tail_s"] * hz))
    if len(s) < W:
        return pd.DataFrame(columns=["t_start", "t_end"] + FEATURES)
    idx = np.arange(W - 1, len(s), S)          # window end indices

    def win(col):
        return swv(np.asarray(col, dtype=np.float64), W)[idx - W + 1]

    ax, ay, az = win(s.ax), win(s.ay), win(s.az - 1.0)          # gravity removed (az = 1 g at rest)
    amag = np.sqrt(ax ** 2 + ay ** 2 + az ** 2)
    jerk = np.sqrt(np.diff(ax) ** 2 + np.diff(ay) ** 2 + np.diff(az) ** 2) / dt
    gx, gy, gz = win(s.gx), win(s.gy), win(s.gz)
    v = win(s.speed)
    hd = win(np.degrees(np.unwrap(np.radians(s.heading))))
    dv_gps = v[:, -1] - v[:, 0]
    dv_imu = ax.sum(axis=1) * dt * G * 3.6                       # km/h, integrated longitudinal accel
    f = {
        "t_start": s.t.to_numpy()[idx - W + 1], "t_end": s.t.to_numpy()[idx],
        "amag_peak": amag.max(1), "amag_rms": np.sqrt((amag ** 2).mean(1)),
        "ax_peak": np.abs(ax).max(1), "ay_peak": np.abs(ay).max(1), "az_dyn_peak": np.abs(az).max(1),
        "jerk_peak": jerk.max(1),
        "yaw_rate_peak": np.abs(gz).max(1), "yaw_acc_peak": (np.abs(np.diff(gz)) / dt).max(1),
        "rollpitch_peak": np.sqrt(gx ** 2 + gy ** 2).max(1),
        "v_start": v[:, 0], "v_end": v[:, -1], "v_max": v.max(1), "v_min": v.min(1),
        "dv_gps": dv_gps, "v_drop": (np.maximum.accumulate(v, axis=1) - v).max(1),
        "decel_peak_g": np.maximum(0, -(v[:, lag:] - v[:, :-lag]) / 3.6 / (lag * dt) / G).max(1),
        "heading_change": np.abs(hd[:, -1] - hd[:, 0]),
        "heading_rate_peak": (np.abs(hd[:, lag:] - hd[:, :-lag]) / (lag * dt)).max(1),
        "still_tail": (v[:, -tail:] < cfg["stage1"]["stillness_kmh"]).mean(1),
        "dv_imu": dv_imu, "dv_mismatch": np.abs(dv_imu - dv_gps),
    }
    return pd.DataFrame(f)


def label_windows(cfg, w, inc_v, t0):
    """label 1 = a significant incident of this vehicle starts inside the window; 0 = negative;
    -1 = ignore (insignificant touch, the seconds after an incident, or sensor warm-up)."""
    lab = np.zeros(len(w), dtype=np.int8)
    inc_id = np.full(len(w), -1)
    ts, te = w.t_start.to_numpy(), w.t_end.to_numpy()
    after = cfg["labels"]["ignore_after_s"]
    for i, r in inc_v.iterrows():
        contains = (ts <= r.t_start) & (r.t_start <= te)
        later = (ts > r.t_start) & (ts <= r.t_end + after)
        if r.significant:
            lab[later & (lab == 0)] = -1
            lab[contains] = 1
            inc_id[contains] = i
        else:
            lab[(contains | later) & (lab == 0)] = -1
    lab[ts < t0 + cfg["rules"]["imu_warmup_s"]] = -1
    return lab, inc_id


def run_windows(cfg, run_name, signals, inc):
    out = []
    for vid, s in signals.items():
        w = window_features(cfg, s)
        if w.empty:
            continue
        w["label"], w["incident"] = label_windows(cfg, w, inc[inc.vehicle == vid], s.t.iloc[0])
        w.insert(0, "vehicle", vid)
        w.insert(0, "run", run_name)
        out.append(w)
    df = pd.concat(out, ignore_index=True)
    df[FEATURES] = df[FEATURES].astype(np.float32)
    return df
