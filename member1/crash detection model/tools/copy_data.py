"""Copy the GPS/IMU/ground-truth files of every run into data/raw/ (never touches the originals),
verify each copy by SHA-256, and write data/MANIFEST.csv. Needs data/inventory.json (tools/inventory.py).

Copied per run: gps_raw_readings.csv, imu_all_vehicles_raw_readings.csv, collisions_truth.csv
(runs 39-43 only), crash_alerts.csv, collision_pair_associations.csv, imu_detection_results.csv
(old-model output, reference baseline), RUN_NOTES.txt, final_validation_summary.json,
netra_conditions.json (if present), console.log.
Not copied: the 3 MP4 videos per run, camera/RFID/box files (not needed for a GPS+IMU model) and
imu_raw_readings.csv (same rows as imu_all_vehicles_raw_readings.csv in a different order).
Reference code (copied to reference/): the rule-based detector as it ran in S10b (run_43).

    python tools/copy_data.py
"""
import csv
import hashlib
import json
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
SRC = HERE.parent / "member3" / "backend" / "runtime" / "recordings" / "netra_runs"
FILES = ["gps_raw_readings.csv", "imu_all_vehicles_raw_readings.csv", "collisions_truth.csv",
         "crash_alerts.csv", "collision_pair_associations.csv", "imu_detection_results.csv",
         "RUN_NOTES.txt", "final_validation_summary.json", "netra_conditions.json", "console.log"]


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    inv = {r["folder"]: r for r in json.load(open(HERE / "data" / "inventory.json"))}
    rows, bad = [], 0
    for folder, r in sorted(inv.items(), key=lambda kv: kv[1]["run"]):
        src_dir = SRC / folder
        dst_dir = HERE / "data" / "raw" / folder
        dst_dir.mkdir(parents=True, exist_ok=True)
        ev = r["ground_truth"]["events"]
        vv = sum(e["kind"] == "vehicle-vehicle" for e in ev)
        vs = sum(e["kind"] == "vehicle-static" for e in ev)
        crashes = (f"{vv} vehicle-vehicle, {vs} vehicle-static" if r["has_collisions_truth"]
                   else f"{vv} ego-vehicle hits (ego sensor only)")
        rate = "GPS {} Hz / IMU {} Hz".format(sorted({s["rate_hz"] for s in r["gps"].values()}),
                                              sorted({s["rate_hz"] for s in r["imu"].values()}))
        for name in FILES:
            s = src_dir / name
            if not s.exists():
                continue
            d = dst_dir / name
            if not (d.exists() and d.stat().st_size == s.stat().st_size):
                shutil.copy2(s, d)
            hs, hd = sha256(s), sha256(d)
            ok = hs == hd and s.stat().st_size == d.stat().st_size
            bad += not ok
            rows.append(dict(source_path=str(s), copied_path=str(d.relative_to(HERE)).replace("\\", "/"),
                             size_bytes=s.stat().st_size, sha256=hd, verified=ok, run=r["run"],
                             run_id=r["run_id"], run_type=r["type"], condition=r["condition"],
                             sampling_rate=rate, vehicles=len(r["vehicles"]), crashes=crashes))
        print(r["run"], "ok", flush=True)
    ref = HERE / "reference"
    ref.mkdir(exist_ok=True)
    code = SRC / "S10b_run_43" / "S10b_run_43" / "code" / "as_run" / "netra_full_run.py"
    d = ref / "netra_full_run_S10b_as_run.py"
    shutil.copy2(code, d)
    rows.append(dict(source_path=str(code), copied_path=str(d.relative_to(HERE)).replace("\\", "/"),
                     size_bytes=code.stat().st_size, sha256=sha256(d), verified=sha256(code) == sha256(d),
                     run="reference", run_id="", run_type="code", condition="", sampling_rate="",
                     vehicles="", crashes="rule-based detector as run in S10b"))
    with open(HERE / "data" / "MANIFEST.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} files, {sum(x['size_bytes'] for x in rows) / 1e6:.1f} MB, verification failures: {bad}")


if __name__ == "__main__":
    main()
