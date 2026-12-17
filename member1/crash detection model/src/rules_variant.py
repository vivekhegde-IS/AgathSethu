"""Proposed fix for the rules once the old model is removed. Without the model, a pair check is
queued only by a physical shock >= 3.5 g, so gentle contacts are never checked. This replays the
rules with the partner's IMU evidence needing only the physical shock channels (no old-model
probability) and with lower physical triggers (config rules.physics_trigger_grid_g). The trigger
is chosen on the dev runs only; run_43 is reported for every value. Same runs, matching and
metrics as src/run_all.py. Run after src.run_all (uses its feature cache).

    python -m src.rules_variant --variant clean
"""
import argparse

import pandas as pd

from . import rules
from .common import ROOT, load_config, load_runs
from .run_all import apply_coverage, match, merge_alarms, prepare, signals_for, summarise

METHOD = "rules_physics_partner"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", choices=["clean", "noisy"], action="append")
    args = ap.parse_args()
    cfg = load_config()
    test = cfg["evaluation"]["test_runs"]
    target = cfg["stage1"]["threshold_max_fa_per_vehicle_hour"]
    for variant in args.variant or ["clean", "noisy"]:
        out = ROOT / "results" / variant
        data = prepare(cfg, variant)
        untrusted = apply_coverage(cfg, data)
        meta, inc = data["meta"], data["incidents"]
        dev = [r for r in meta.run if r not in test]
        sigs = {r["run"]: signals_for(cfg, r, int(meta[meta.run == r["run"]].idx.iloc[0]), variant) for r in load_runs(cfg)}
        rows, alarms, s2_all = [], [], []
        for trig in cfg["rules"]["physics_trigger_grid_g"]:
            name = f"{METHOD}_trigger_{trig:g}g"
            al = pd.concat([rules.replay(cfg, r, sigs[r["run"]], "physics_partner", trig).assign(run=r["run"])
                            for r in load_runs(cfg)], ignore_index=True)
            im, am = match(cfg, merge_alarms(al, cfg["stage1"]["alarm_merge_s"]), inc, untrusted)
            for s, runs in (("dev_loro", dev), ("test", test)):
                rows.append(dict(summarise(name, s, im, am, meta, runs), trigger_g=trig))
            alarms.append(am.assign(method=name))
            det = im[im.detected & im.significant]
            s2 = pd.DataFrame([dict(method=name, run=x.run, vehicle=x.vehicle, gt_kind=x.kind, gt_partners=x.partners,
                                    pred_kind=am.loc[int(x.alarm_idx)].kind, pred_partner=am.loc[int(x.alarm_idx)].partner)
                               for x in det.itertuples()])
            s2["partner_correct"] = [bool(p) and p in str(g).split(";") for p, g in zip(s2.pred_partner, s2.gt_partners)]
            s2_all.append(s2)
        # rules + new model: the new model's out-of-fold probability (final model on run_43) takes the
        # old model's place as the trigger for a pair / single-vehicle check; all rule thresholds unchanged
        sc = pd.read_csv(out / "window_scores.csv.gz", usecols=["run", "vehicle", "t_end", "prob_loro"])
        name = "rules_new_model_trigger"
        al = []
        for r in load_runs(cfg):
            ev = rules.evidence_recomputed(cfg, sigs[r["run"]])
            s_run = sc[sc.run == r["run"]]
            for vid, e in ev.items():
                s = s_run[s_run.vehicle == vid].sort_values("t_end")
                p = [s.prob_loro[(s.t_end > t - 1.0) & (s.t_end <= t)].max() for t in e.t]
                e["p"] = pd.Series(p, index=e.index).fillna(0.0)
                e["status"] = ["IMU_IMPACT_CANDIDATE" if x >= rules.CRASH_CANDIDATE_MIN_PROB else "NORMAL" for x in e.p]
            al.append(rules.Replay(cfg, sigs[r["run"]], ev, partner_min_prob=0.0).run().assign(run=r["run"]))
        al = pd.concat(al, ignore_index=True)
        im, am = match(cfg, merge_alarms(al, cfg["stage1"]["alarm_merge_s"]), inc, untrusted)
        for s, runs in (("dev_loro", dev), ("test", test)):
            rows.append(dict(summarise(name, s, im, am, meta, runs), trigger_g=float("nan")))
        alarms.append(am.assign(method=name))
        det = im[im.detected & im.significant]
        s2 = pd.DataFrame([dict(method=name, run=x.run, vehicle=x.vehicle, gt_kind=x.kind, gt_partners=x.partners,
                                pred_kind=am.loc[int(x.alarm_idx)].kind, pred_partner=am.loc[int(x.alarm_idx)].partner)
                           for x in det.itertuples()])
        s2["partner_correct"] = [bool(p) and p in str(g).split(";") for p, g in zip(s2.pred_partner, s2.gt_partners)]
        s2_all.append(s2)

        summ = pd.DataFrame(rows)
        d = summ[(summ.split == "dev_loro") & summ.trigger_g.notna()].copy()
        d["recall"] = d.detected_full.map(lambda x: int(x.split("/")[0])) + d.detected_ego_only.map(lambda x: int(x.split("/")[0]))
        ok = d[d.FA_per_vh_all <= target]
        chosen = (ok if len(ok) else d).sort_values(["recall", "trigger_g"], ascending=[False, False]).iloc[0].trigger_g
        summ["chosen_on_dev"] = summ.trigger_g == chosen
        summ.to_csv(out / f"{METHOD}_summary.csv", index=False)
        pd.concat(alarms).to_csv(out / f"{METHOD}_alarms.csv", index=False)
        s2 = pd.concat(s2_all)
        s2.to_csv(out / f"{METHOD}_stage2.csv", index=False)
        print(variant, "chosen trigger on dev:", chosen, "g")
        print(summ[["method", "split", "detected_full", "detected_full_two-vehicle", "detected_full_single-vehicle",
                    "detected_ego_only", "FA_all", "FA_per_vh_all", "FA_per_vh_all_ci95", "latency_median_s",
                    "chosen_on_dev"]].to_string())
        for mname in (f"{METHOD}_trigger_{chosen:g}g", name):
            c = s2[s2.method == mname]
            print(mname, pd.crosstab(c.gt_kind, c.pred_kind).to_dict(), "partner correct",
                  int(c.partner_correct.sum()), "/", int((c.gt_kind == "two-vehicle").sum()))


if __name__ == "__main__":
    main()
