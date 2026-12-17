"""Shared helpers: config, run list, per-vehicle signals, ground truth, noise."""
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
G = 9.81


def load_config(path=None):
    with open(path or ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_runs(cfg):
    """Run metadata from data/inventory.json (written by tools/inventory.py)."""
    inv = json.load(open(ROOT / cfg["data"]["inventory"], encoding="utf-8"))
    return sorted(inv, key=lambda r: r["run"])


def run_dir(cfg, run):
    return ROOT / cfg["data"]["raw_dir"] / run["folder"]


# --------------------------------------------------------------------------- signals

def load_signals(cfg, run):
    """One DataFrame per vehicle on the IMU clock (20 Hz): t, ax, ay, az (g, gravity included),
    gx, gy, gz (deg/s), speed (GPS km/h), heading (deg), x, y (CARLA world m)."""
    d = run_dir(cfg, run)
    imu = pd.read_csv(d / "imu_all_vehicles_raw_readings.csv",
                      usecols=["timestamp_sim", "frame", "vehicle_id", "ax_g", "ay_g", "az_g",
                               "gx_deg_s", "gy_deg_s", "gz_deg_s"])
    gps = pd.read_csv(d / "gps_raw_readings.csv",
                      usecols=["frame", "vehicle_id", "speed_kmh", "heading_deg", "world_x", "world_y"])
    out = {}
    for vid, im in imu.groupby("vehicle_id"):
        im = im.sort_values("frame").drop_duplicates("frame")
        gp = gps[gps.vehicle_id == vid].sort_values("frame").drop_duplicates("frame")
        m = im.merge(gp.drop(columns="vehicle_id"), on="frame", how="left")
        # GPS misses one 20 Hz sample now and then (max gap 0.10 s): hold the last fix
        m[["speed_kmh", "heading_deg", "world_x", "world_y"]] = \
            m[["speed_kmh", "heading_deg", "world_x", "world_y"]].ffill().bfill()
        out[vid] = pd.DataFrame({
            "t": m.timestamp_sim.to_numpy(), "frame": m.frame.to_numpy(),
            "ax": m.ax_g.to_numpy(), "ay": m.ay_g.to_numpy(), "az": m.az_g.to_numpy(),
            "gx": m.gx_deg_s.to_numpy(), "gy": m.gy_deg_s.to_numpy(), "gz": m.gz_deg_s.to_numpy(),
            "speed": m.speed_kmh.to_numpy(), "heading": m.heading_deg.to_numpy(),
            "x": m.world_x.to_numpy(), "y": m.world_y.to_numpy(),
        })
    return out


def add_noise(cfg, signals, seed):
    """Realistic sensor noise (CARLA logs are noise-free). Fixed seed per run.
    IMU: white noise + a constant bias per car. GPS: held at gps_rate_hz, with position,
    speed and heading noise on every new fix."""
    nz = cfg["noise"]
    rng = np.random.default_rng(seed)
    hold = max(1, int(round(cfg["data"]["rate_hz"] / nz["gps_rate_hz"])))
    out = {}
    for vid in sorted(signals):
        s = signals[vid].copy()
        n = len(s)
        for c in ("ax", "ay", "az"):
            s[c] = s[c] + rng.normal(0, nz["imu_accel_bias_sigma_g"]) + rng.normal(0, nz["imu_accel_sigma_g"], n)
        for c in ("gx", "gy", "gz"):
            s[c] = s[c] + rng.normal(0, nz["imu_gyro_bias_sigma_deg_s"]) + rng.normal(0, nz["imu_gyro_sigma_deg_s"], n)
        fix = np.arange(n) // hold * hold          # index of the last GPS fix
        noisy = {
            "x": s.x.to_numpy() + rng.normal(0, nz["gps_pos_sigma_m"], n),
            "y": s.y.to_numpy() + rng.normal(0, nz["gps_pos_sigma_m"], n),
            "speed": np.maximum(0, s.speed.to_numpy() + rng.normal(0, nz["gps_speed_sigma_kmh"], n)),
            "heading": s.heading.to_numpy() + rng.normal(0, nz["gps_heading_sigma_deg"], n),
        }
        for c, v in noisy.items():
            s[c] = v[fix]
        out[vid] = s
    return out


# --------------------------------------------------------------------------- ground truth

# "A hit B @ t=53.23s" (runs 01-09) and "Vehicles the ego hit (...): F @ t=463.46s" (later runs)
EGO_HIT = re.compile(r"\b([A-H]) @ t=([0-9.]+)s")


def collision_events(cfg, run):
    """Per-vehicle collision events: vehicle, other, t_start, t_end, peak_ns (NaN = unknown),
    two_vehicle. Runs 39-43: collisions_truth.csv on every car. Older runs: the ego's hits from
    RUN_NOTES ("A hit X @ t=..s"), given to both cars, no impulse."""
    d = run_dir(cfg, run)
    rows = []
    truth = d / "collisions_truth.csv"
    if truth.exists():
        ct = pd.read_csv(truth).sort_values("timestamp_sim")
        gap = cfg["labels"]["event_gap_s"]
        for (vid, other), g in ct.groupby(["vehicle_id", "other"]):
            t = g.timestamp_sim.to_numpy()
            imp = g.impulse_Ns.to_numpy()
            start = 0
            for i in range(1, len(t) + 1):
                if i == len(t) or t[i] - t[i - 1] > gap:
                    rows.append(dict(vehicle=vid, other=other, t_start=t[start], t_end=t[i - 1],
                                     peak_ns=imp[start:i].max(), two_vehicle=bool(re.fullmatch("[A-H]", other))))
                    start = i
        source = "full"
    else:
        notes = (d / "RUN_NOTES.txt").read_text(encoding="utf-8-sig", errors="replace")
        for other, t in sorted({(o, float(t)) for o, t in EGO_HIT.findall(notes)}):
            rows.append(dict(vehicle="A", other=other, t_start=t, t_end=t, peak_ns=np.nan, two_vehicle=True))
            rows.append(dict(vehicle=other, other="A", t_start=t, t_end=t, peak_ns=np.nan, two_vehicle=True))
        source = "ego_only"
    ev = pd.DataFrame(rows, columns=["vehicle", "other", "t_start", "t_end", "peak_ns", "two_vehicle"])
    return ev.sort_values(["vehicle", "t_start"]).reset_index(drop=True), source


def incidents(cfg, events):
    """Merge each vehicle's events closer than incident_merge_s into one crash incident.
    significant: some event >= significant_impulse_ns (unknown impulse counts as significant).
    kind: two-vehicle if a significant event hit a vehicle; partners = every such vehicle
    (';'-joined; a car can be hit twice within seconds, e.g. run_43 E by A then D)."""
    thr = cfg["labels"]["significant_impulse_ns"]
    merge = cfg["labels"]["incident_merge_s"]
    out = []
    for vid, g in events.groupby("vehicle"):
        group = []
        for r in g.sort_values("t_start").itertuples():
            if group and r.t_start > max(x.t_end for x in group) + merge:
                out.append(_incident(vid, group, thr))
                group = []
            group.append(r)
        if group:
            out.append(_incident(vid, group, thr))
    cols = ["vehicle", "t_start", "t_end", "peak_ns", "significant", "kind", "partners", "others"]
    return pd.DataFrame(out, columns=cols).sort_values(["t_start", "vehicle"]).reset_index(drop=True)


def _incident(vid, group, thr):
    sig = [x for x in group if np.isnan(x.peak_ns) or x.peak_ns >= thr]
    veh = [x for x in sig if x.two_vehicle]
    peaks = [x.peak_ns for x in group if not np.isnan(x.peak_ns)]
    return dict(vehicle=vid, t_start=min(x.t_start for x in group), t_end=max(x.t_end for x in group),
                peak_ns=max(peaks) if peaks else np.nan, significant=bool(sig),
                kind="two-vehicle" if veh else "single-vehicle",
                partners=";".join(sorted({x.other for x in veh})),
                others=";".join(sorted({x.other for x in group})))


def wilson(k, n, z=1.96):
    """95 % Wilson interval for k successes out of n."""
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, c - h), min(1.0, c + h))


def poisson_rate_ci(k, exposure_h):
    """95 % exact (Garwood) interval for a rate of k events over exposure_h hours."""
    from scipy.stats import chi2
    lo = 0.0 if k == 0 else chi2.ppf(0.025, 2 * k) / 2
    hi = chi2.ppf(0.975, 2 * k + 2) / 2
    return (lo / exposure_h, hi / exposure_h)
