"""Rebuild data/raw/ on another laptop (Member 1) from that laptop's own run folders, and check that
every file is byte-identical to Vivek's copy (SHA-256 in data/MANIFEST.csv).

    python tools/setup_from_originals.py "<folder that contains the run folders>"

The argument is the folder holding NETRA_S1_runs_10-16/, S2_runs_17-20/, ..., S10b_run_43/ and
netra_runs/run_01.. (Vivek's copy came from member3/backend/runtime/recordings/netra_runs/).
Files are COPIED (never moved); the originals are only read. Prints missing / mismatching files and
exits with code 1 if anything does not match, so training never starts on different data.
"""
import csv
import hashlib
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    src_root = Path(sys.argv[1])
    rows = list(csv.DictReader(open(HERE / "data" / "MANIFEST.csv", encoding="utf-8")))
    ok = missing = mismatch = 0
    for r in rows:
        dst = HERE / r["copied_path"]
        if r["run"] == "reference":            # shipped inside the folder already
            continue
        rel = Path(r["copied_path"]).relative_to("data/raw")
        src = src_root / rel
        if not src.exists():                   # flat layout: <root>/run_XX/<file> (Member 1's netra_runs/)
            src = src_root / r["run"] / rel.name
        if not src.exists():
            print("MISSING  ", src)
            missing += 1
            continue
        if not (dst.exists() and dst.stat().st_size == src.stat().st_size):
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        if sha256(dst) == r["sha256"]:
            ok += 1
        else:
            print("MISMATCH ", src, "(differs from Vivek's copy)")
            mismatch += 1
    print(f"{ok} files identical to the manifest, {missing} missing, {mismatch} different")
    sys.exit(1 if (missing or mismatch) else 0)


if __name__ == "__main__":
    main()
