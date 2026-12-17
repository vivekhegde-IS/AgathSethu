"""Tune the combined contact rule (mutual IMU, else gap test to a standing partner) on the 39 dev
runs ONLY, clean and noisy, with the new model as the rules' trigger (out-of-fold probabilities).
Grid and pre-set targets: config rules.combined_tuning. Writes results/contact_rule/tuning.csv
and prints the setting the pre-set rule selects. run_43-46 are not used here.

    python -m src.contact_tune
"""
import copy

import pandas as pd

from . import rules
from .common import ROOT, add_noise, load_config, load_signals
from .contact_eval import trigger_evidence
from .run_all import apply_coverage, match, merge_alarms, prepare, run_meta


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--round", type=int, default=1)
    args = ap.parse_args()
    cfg = load_config()
    tune = cfg["rules"]["combined_tuning"]
    test = cfg["evaluation"]["test_runs"]
    if args.round == 2:
        return round2(cfg, test)
    combos = [(g, d) for g in tune["min_g_grid"] for d in tune["max_dist_grid_m"]]
    rows = []
    for variant in ("clean", "noisy"):
        data = prepare(cfg, variant)
        untrusted = apply_coverage(cfg, data)
        meta, inc_all = data["meta"], data["incidents"]
        dev = [r for r in meta.run if r not in test]
        sc = pd.read_csv(ROOT / "results" / variant / "window_scores.csv.gz", usecols=["run", "vehicle", "t_end", "prob_loro"])
        al = {c: [] for c in combos}
        for r in dev:
            run = run_meta(cfg, r)
            sig = load_signals(cfg, run)
            if variant == "noisy":
                sig = add_noise(cfg, sig, cfg["seed"] * 1000 + int(meta[meta.run == r].idx.iloc[0]))
            probs = {v: g.rename(columns={"prob_loro": "p"})[["t_end", "p"]].sort_values("t_end")
                     for v, g in sc[sc.run == r].groupby("vehicle")}
            ev = trigger_evidence(cfg, sig, probs)
            fps = rules.load_footprints(cfg, run)
            for g, d in combos:
                c = copy.deepcopy(cfg)
                c["rules"]["mutual_imu"].update(min_g=g, max_dist_m=d)
                al[(g, d)].append(rules.Replay(c, sig, ev, partner_min_prob=0.0, footprints=fps,
                                               contact_mode="combined").run().assign(run=r))
            print(variant, r, flush=True)
        full_runs = set(meta[meta.source == "full"].run) & set(dev)
        hours = meta[meta.run.isin(dev)].trusted_vehicle_hours.sum()
        for (g, d), lst in al.items():
            im, am = match(cfg, merge_alarms(pd.concat(lst, ignore_index=True), cfg["stage1"]["alarm_merge_s"]),
                           inc_all[inc_all.run.isin(dev)], untrusted)
            s = im[im.significant]
            f = s[s.run.isin(full_runs)]
            fa = int((am.status == "FA").sum())
            rows.append(dict(variant=variant, min_g=g, max_dist_m=d, full_found=int(f.detected.sum()), full_n=len(f),
                             two_found=int(f[f.kind == "two-vehicle"].detected.sum()), two_n=int((f.kind == "two-vehicle").sum()),
                             single_found=int(f[f.kind == "single-vehicle"].detected.sum()),
                             ego_found=int(s[~s.run.isin(full_runs)].detected.sum()), ego_n=int((~s.run.isin(full_runs)).sum()),
                             false_alarms=fa, FA_per_vh=round(fa / hours, 3)))
    t = pd.DataFrame(rows)
    out = ROOT / "results" / "contact_rule"
    out.mkdir(parents=True, exist_ok=True)
    t.to_csv(out / "tuning.csv", index=False)
    wide = t.pivot_table(index=["min_g", "max_dist_m"], columns="variant",
                         values=["full_found", "two_found", "ego_found", "false_alarms", "FA_per_vh"]).reset_index()
    wide.columns = ["_".join(str(x) for x in col if x) for col in wide.columns]
    ok = wide[(wide.FA_per_vh_clean <= tune["target_max_fa_per_vh"]) & (wide.full_found_clean >= tune["target_min_full_found"])
              & (wide.two_found_clean >= tune["target_min_two_found"])]
    pd.set_option("display.width", 250)
    print(wide.to_string(index=False))
    if ok.empty:
        print("\nNO setting meets the pre-set clean targets.")
    else:
        best = ok.sort_values(["false_alarms_noisy", "min_g", "max_dist_m"], ascending=[True, False, True]).iloc[0]
        print(f"\nSELECTED (pre-set rule): min_g={best.min_g} max_dist_m={best.max_dist_m}")


def round2(cfg, test):
    """Round 2: standing-partner gap x mutual peak window (min_g / max_dist from round 1), dev only."""
    from .contact_eval import score
    t1, t2 = cfg["rules"]["combined_tuning"], cfg["rules"]["combined_tuning_round2"]
    combos = [(g, w) for g in t2["standing_max_gap_grid_m"] for w in t2["peak_window_grid_s"]]
    rows = []
    for variant in ("clean", "noisy"):
        data = prepare(cfg, variant)
        untrusted = apply_coverage(cfg, data)
        meta, inc_all = data["meta"], data["incidents"]
        dev = [r for r in meta.run if r not in test]
        sc = pd.read_csv(ROOT / "results" / variant / "window_scores.csv.gz", usecols=["run", "vehicle", "t_end", "prob_loro"])
        al = {c: [] for c in combos + ["footprint"]}
        for r in dev:
            run = run_meta(cfg, r)
            sig = load_signals(cfg, run)
            if variant == "noisy":
                sig = add_noise(cfg, sig, cfg["seed"] * 1000 + int(meta[meta.run == r].idx.iloc[0]))
            probs = {v: g.rename(columns={"prob_loro": "p"})[["t_end", "p"]].sort_values("t_end")
                     for v, g in sc[sc.run == r].groupby("vehicle")}
            ev = trigger_evidence(cfg, sig, probs)
            fps = rules.load_footprints(cfg, run)
            for key in al:
                c = copy.deepcopy(cfg)
                mode = "footprint"
                if key != "footprint":
                    c["rules"]["mutual_imu"].update(standing_max_gap_m=key[0], peak_window_s=key[1])
                    mode = "combined"
                al[key].append(rules.Replay(c, sig, ev, partner_min_prob=0.0, footprints=fps, contact_mode=mode).run().assign(run=r))
            print(variant, r, flush=True)
        full_runs = set(meta[meta.source == "full"].run) & set(dev)
        hours = meta[meta.run.isin(dev)].trusted_vehicle_hours.sum()
        inc_dev = inc_all[inc_all.run.isin(dev)]
        for key, lst in al.items():
            res, im, _ = score(cfg, pd.concat(lst, ignore_index=True), inc_dev, untrusted, hours)
            s = im[im.significant]
            f = s[s.run.isin(full_runs)]
            tc, tn = map(int, res["type_correct"].split("/"))
            pc, pn = map(int, res["partner_correct"].split("/"))
            rows.append(dict(variant=variant, setting="footprint (current)" if key == "footprint" else f"gap<={key[0]} window={key[1]}s",
                             full_found=int(f.detected.sum()), two_found=int(f[f.kind == "two-vehicle"].detected.sum()),
                             ego_found=int(s[~s.run.isin(full_runs)].detected.sum()), false_alarms=res["false_alarms"],
                             FA_per_vh=res["FA_per_vh"], type_errors=tn - tc, partner_errors=pn - pc,
                             standing_gap=None if key == "footprint" else key[0], window=None if key == "footprint" else key[1]))
    t = pd.DataFrame(rows)
    t.to_csv(ROOT / "results" / "contact_rule" / "tuning_round2.csv", index=False)
    pd.set_option("display.width", 250)
    print(t.drop(columns=["standing_gap", "window"]).to_string(index=False))
    c, n = t[t.variant == "clean"].set_index("setting"), t[t.variant == "noisy"].set_index("setting")
    ok = c[(c.FA_per_vh <= t1["target_max_fa_per_vh"]) & (c.full_found >= t1["target_min_full_found"])
           & (c.two_found >= t1["target_min_two_found"]) & (c.type_errors <= t2["target_max_type_errors"])
           & (c.partner_errors <= t2["target_max_partner_errors"]) & c.standing_gap.notna()]
    if ok.empty:
        print("\nNO combined setting meets the pre-set targets -> freeze the footprint rule unchanged.")
    else:
        ok = ok.assign(noisy_fa=n.loc[ok.index, "false_alarms"]).sort_values(["noisy_fa", "standing_gap", "window"])
        b = ok.iloc[0]
        print(f"\nSELECTED (pre-set rule): standing_max_gap_m={b.standing_gap} peak_window_s={b.window}")


if __name__ == "__main__":
    main()
