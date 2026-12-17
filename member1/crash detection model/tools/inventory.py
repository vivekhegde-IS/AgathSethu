"""Read-only inventory of every recorded CARLA run (GPS + IMU + collision ground truth).

Reads run folders under member3/backend/runtime/recordings/netra_runs (never writes there) and
writes crash detection model/data/inventory.json. Every rate is measured from timestamps.

    python tools/inventory.py
"""
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parents[1]
SRC = HERE.parent / "member3" / "backend" / "runtime" / "recordings" / "netra_runs"
VEH = set("ABCDEFGH")


def stream_stats(df, key):
    out = {}
    for v, g in df.groupby("vehicle_id"):
        t = np.sort(g["timestamp_sim"].to_numpy())
        dt = np.diff(t)
        dtp = dt[dt > 0]
        out[v] = dict(samples=int(len(t)), t0=float(t[0]), t1=float(t[-1]),
                      median_dt=float(np.median(dtp)) if len(dtp) else None,
                      rate_hz=round(1.0 / float(np.median(dtp)), 2) if len(dtp) else None,
                      gaps_over_0_2s=int((dt > 0.2).sum()), max_gap_s=float(dt.max()) if len(dt) else 0.0,
                      duplicate_timestamps=int((dt == 0).sum()))
    return out


def ground_truth(run, notes):
    f = run / "collisions_truth.csv"
    if f.exists():
        ct = pd.read_csv(f)
        ev = {}
        for _, r in ct.sort_values("timestamp_sim").iterrows():
            a, b = r["vehicle_id"], str(r["other"])
            key = tuple(sorted((a, b))) if b in VEH else (a, b)
            lst = ev.setdefault(key, [])
            t = float(r["timestamp_sim"])
            if lst and t - lst[-1]["t_end"] <= 2.0:
                lst[-1]["t_end"] = t
                lst[-1]["peak"] = max(lst[-1]["peak"], float(r["impulse_Ns"]))
            else:
                lst.append(dict(pair=list(key), t=t, t_end=t, peak=float(r["impulse_Ns"])))
        events = sorted((e for l in ev.values() for e in l), key=lambda e: e["t"])
        for e in events:
            o = e["pair"][1]
            e["kind"] = ("vehicle-vehicle" if o in VEH else
                         "vehicle-static" if o.startswith(("static", "traffic")) else "vehicle-other")
        return dict(source="collisions_truth.csv (collision sensor on every car)", complete=True, events=events)
    # older runs: only the ego collision sensor, written into RUN_NOTES
    hits = re.findall(r"A hit ([A-H]) @ t=([\d.]+)s", notes)
    m = re.search(r"Vehicles the ego hit[^:]*:\s*(.*)", notes)
    if m and m.group(1).strip().lower() != "none":
        hits += re.findall(r"([A-H]) @ t=([\d.]+)s", m.group(1))
    seen, events = set(), []
    for o, t in hits:
        k = (o, round(float(t), 1))
        if k not in seen:
            seen.add(k)
            events.append(dict(pair=["A", o], t=float(t), t_end=float(t), peak=None, kind="vehicle-vehicle"))
    return dict(source="RUN_NOTES ego collision sensor (ego vs vehicles only)", complete=False, events=events)


def main():
    runs = sorted({p.parent for p in SRC.rglob("RUN_NOTES.txt")
                   if "crash_model_files_x" not in str(p)}, key=lambda p: p.name)
    inv = []
    for run in runs:
        notes = (run / "RUN_NOTES.txt").read_text(encoding="utf-8-sig", errors="replace")
        rid = re.search(r"run_id ([0-9a-f-]+)", notes)
        weather = re.search(r"weather:\s*(\w+)", notes) or re.search(r"NETRA_WEATHER=(\w+)", notes)
        removed = re.findall(r"\[VEHICLE REMOVED\] ([A-H]) was destroyed", notes)
        gps = pd.read_csv(run / "gps_raw_readings.csv")
        imu = pd.read_csv(run / "imu_all_vehicles_raw_readings.csv")
        # clock: one simulation clock; check that all vehicles share IMU timestamps
        per_t = imu.groupby("timestamp_sim")["vehicle_id"].nunique()
        nveh = imu["vehicle_id"].nunique()
        frame_map_ok = bool((imu.groupby("frame")["timestamp_sim"].nunique() <= 1).all())
        gt = ground_truth(run, notes)
        kinds = {}
        for e in gt["events"]:
            kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
        ca = pd.read_csv(run / "crash_alerts.csv") if (run / "crash_alerts.csv").exists() else pd.DataFrame()
        rec = dict(
            run=run.name, folder=str(run.relative_to(SRC)).replace("\\", "/"),
            run_id=rid.group(1) if rid else None,
            weather=weather.group(1) if weather else "not stated (default ClearNoon)",
            duration_s=float(imu["timestamp_sim"].max() - imu["timestamp_sim"].min()),
            vehicles=sorted(imu["vehicle_id"].unique().tolist()), removed_by_carla=removed,
            gps_columns=gps.columns.tolist(), imu_columns=imu.columns.tolist(),
            gps=stream_stats(gps, "gps"), imu=stream_stats(imu, "imu"),
            gps_nan_cells=int(gps.isna().sum().sum()), imu_nan_cells=int(imu.isna().sum().sum()),
            imu_az_median_g=float(imu["az_g"].median()),
            clock=dict(imu_share_of_timestamps_with_all_vehicles=float((per_t == nveh).mean()),
                       frame_to_time_unique=frame_map_ok),
            ground_truth=gt, gt_counts=kinds,
            rule_alerts=int((~ca["status"].astype(str).str.endswith("PARTNER_ASSOCIATION")).sum()) if len(ca) else 0,
            has_collisions_truth=(run / "collisions_truth.csv").exists(),
        )
        night = "Night" in rec["weather"]
        rain = "Rain" in rec["weather"]
        rec["condition"] = "night" if night else "rain" if rain else "clear"
        rec["type"] = "crash" if gt["events"] else ("night" if night else "normal")
        inv.append(rec)
        print(rec["run"], rec["type"], rec["condition"], f"{rec['duration_s']:.0f}s", kinds, flush=True)
    out = HERE / "data" / "inventory.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(inv, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
