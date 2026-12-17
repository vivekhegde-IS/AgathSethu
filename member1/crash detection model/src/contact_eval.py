"""Footprint-contact rule (live rules: footprint gap <= 0.30 m) vs the noise-tolerant mutual-IMU
contact rule (config rules.mutual_imu), clean and noisy, on the 39 dev runs (new-model
probabilities out of fold), the held-out run_43 and the live runs 44-46 recorded with the new
model (read-only from netra_runs/; real car footprints for run_45 on). Run after src.run_all.

    python -m src.contact_eval
"""
import argparse

import numpy as np
import pandas as pd

from . import rules
from .common import ROOT, add_noise, collision_events, incidents, load_config, load_signals
from .live_trigger import LiveCrashTrigger
from .run_all import apply_coverage, match, merge_alarms, prepare, run_meta

LIVE_RUNS = ["run_44", "run_45", "run_46"]
LIVE_DIR = ROOT.parent / "netra_runs"


def trigger_evidence(cfg, sig, probs):
    """Live-detector features with the new model's probability as the trigger (as wired live)."""
    ev = rules.evidence_recomputed(cfg, sig)
    for v, e in ev.items():
        pp = probs.get(v)
        if pp is None or pp.empty:
            e["p"] = 0.0
        else:
            t_end, p = pp.t_end.to_numpy(), pp.p.to_numpy()
            e["p"] = [p[(t_end > t - 1.0) & (t_end <= t)].max(initial=0.0) for t in e.t]
        e["status"] = np.where(e.p >= rules.CRASH_CANDIDATE_MIN_PROB, "IMU_IMPACT_CANDIDATE", "NORMAL")
    return ev


def score(cfg, al, inc, untrusted, hours):
    im, am = match(cfg, merge_alarms(al, cfg["stage1"]["alarm_merge_s"]), inc, untrusted)
    sig = im[im.significant]
    det = sig[sig.detected]
    kinds = [am.loc[int(i)] for i in det.alarm_idx]
    type_ok = sum(k.kind == g for k, g in zip(kinds, det.kind))
    tv = [(k, p) for k, p, g in zip(kinds, det.partners, det.kind) if g == "two-vehicle"]
    partner_ok = sum(bool(k.partner) and k.partner in str(p).split(";") for k, p in tv)
    n_fa = int((am.status == "FA").sum())
    return dict(found=f"{len(det)}/{len(sig)}", false_alarms=n_fa, FA_per_vh=round(n_fa / hours, 3) if hours else np.nan,
                type_correct=f"{type_ok}/{len(det)}", partner_correct=f"{partner_ok}/{len(tv)}",
                single_found=f"{int(det.kind.eq('single-vehicle').sum())}/{int(sig.kind.eq('single-vehicle').sum())}",
                two_found=f"{int(det.kind.eq('two-vehicle').sum())}/{int(sig.kind.eq('two-vehicle').sum())}"), im, am


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", choices=["clean", "noisy"], action="append")
    args = ap.parse_args()
    cfg = load_config()
    test = cfg["evaluation"]["test_runs"]
    rows, alarms = [], []
    for variant in args.variant or ["clean", "noisy"]:
        data = prepare(cfg, variant)
        untrusted = apply_coverage(cfg, data)
        meta = data["meta"]
        sc = pd.read_csv(ROOT / "results" / variant / "window_scores.csv.gz", usecols=["run", "vehicle", "t_end", "prob_loro"])
        groups = {"dev_loro": [r for r in meta.run if r not in test], "test_run_43": test, "live_44_46": LIVE_RUNS}
        per, hours = {}, {}
        for r in list(meta.run) + LIVE_RUNS:
            if r in LIVE_RUNS:
                run = {"run": r, "folder": str(LIVE_DIR / r)}
                sig = load_signals(cfg, run)
                if variant == "noisy":
                    sig = add_noise(cfg, sig, cfg["seed"] * 1000 + 100 + LIVE_RUNS.index(r))
                trig = LiveCrashTrigger(ROOT / "models" / f"stage1_{variant}.pkl")
                probs = {}
                for v, s in sig.items():
                    out = [(row[0], p) for row in s[["t", "ax", "ay", "az", "gx", "gy", "gz", "speed", "heading"]].itertuples(index=False, name=None)
                           if (p := trig.add_sample(v, *row)) is not None]
                    probs[v] = pd.DataFrame(out, columns=["t_end", "p"])
                inc = incidents(cfg, collision_events(cfg, run)[0]).assign(run=r)
                hours[r] = sum(s.t.iloc[-1] - s.t.iloc[0] for s in sig.values()) / 3600
            else:
                run = run_meta(cfg, r)
                sig = load_signals(cfg, run)
                if variant == "noisy":
                    sig = add_noise(cfg, sig, cfg["seed"] * 1000 + int(meta[meta.run == r].idx.iloc[0]))
                probs = {v: g.rename(columns={"prob_loro": "p"})[["t_end", "p"]].sort_values("t_end")
                         for v, g in sc[sc.run == r].groupby("vehicle")}
                inc = data["incidents"][data["incidents"].run == r]
                hours[r] = float(meta[meta.run == r].trusted_vehicle_hours.iloc[0])
            fps = rules.load_footprints(cfg, run)
            ev_model = trigger_evidence(cfg, sig, probs)
            ev_plain = rules.evidence_recomputed(cfg, sig)
            for contact in ("footprint", "mutual_imu", "combined"):
                for setup, ev in (("rules+new_model", ev_model), ("rules_alone", ev_plain)):
                    al = rules.Replay(cfg, sig, ev, partner_min_prob=0.0, footprints=fps, contact_mode=contact).run().assign(run=r)
                    per.setdefault((setup, contact), []).append((al, inc))
            print(variant, r, "done", flush=True)
        for (setup, contact), lst in per.items():
            al = pd.concat([a for a, _ in lst], ignore_index=True)
            inc = pd.concat([i for _, i in lst], ignore_index=True)
            for gname, gruns in groups.items():
                res, im, am = score(cfg, al[al.run.isin(gruns)], inc[inc.run.isin(gruns)], untrusted,
                                    sum(hours[r] for r in gruns))
                rows.append(dict(variant=variant, setup=setup, contact=contact, runs=gname, **res))
                alarms.append(am.assign(variant=variant, setup=setup, contact=contact, runs=gname))
    out = pd.DataFrame(rows)
    d = ROOT / "results" / "contact_rule"
    d.mkdir(parents=True, exist_ok=True)
    out.to_csv(d / "summary.csv", index=False)
    pd.concat(alarms).to_csv(d / "alarms.csv", index=False)
    pd.set_option("display.width", 250)
    print(out.to_string(index=False))


if __name__ == "__main__":
    main()
