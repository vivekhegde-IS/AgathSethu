"""Build features, train Stage 1 with leave-one-run-out CV, evaluate every setup at event level,
run Stage 2, train the final model on all development runs and test it once on the held-out run.

    python -m src.run_all                 # both variants (clean, noisy)
    python -m src.run_all --variant clean
"""
import argparse
import hashlib
import json
import pickle
import time

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from . import rules, stage2
from .common import (ROOT, add_noise, collision_events, incidents, load_config, load_runs, load_signals,
                     poisson_rate_ci, run_dir, wilson)
from .features import FEATURES, run_windows

VERSION = "1.0.0"
FULL_GT_RUNS = ["run_39", "run_40", "run_41", "run_42", "run_43"]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# --------------------------------------------------------------------------- data

def run_meta(cfg, name):
    return next(r for r in load_runs(cfg) if r["run"] == name)


def signals_for(cfg, run, idx, variant):
    s = load_signals(cfg, run)
    return add_noise(cfg, s, cfg["seed"] * 1000 + idx) if variant == "noisy" else s


def prepare(cfg, variant):
    cache = ROOT / cfg["data"]["cache_dir"] / f"{variant}.pkl"
    if cache.exists():
        return pickle.load(open(cache, "rb"))
    W, I, A, meta = [], [], [], []
    for idx, r in enumerate(load_runs(cfg)):
        sig = signals_for(cfg, r, idx, variant)
        ev, source = collision_events(cfg, r)
        inc = incidents(cfg, ev)
        w = run_windows(cfg, r["run"], sig, inc)
        # deployment also skips the sensor warm-up, so those windows are never scored
        warm = np.zeros(len(w), bool)
        for vid, s in sig.items():
            warm |= (w.vehicle.to_numpy() == vid) & (w.t_start.to_numpy() < s.t.iloc[0] + cfg["rules"]["imu_warmup_s"])
        W.append(w[~warm])
        inc["run"] = r["run"]
        I.append(inc)
        al = {"rules_no_model": rules.replay(cfg, r, sig, "no_model")}
        if variant == "clean":
            al["rules_as_run_old_prob"] = rules.replay(cfg, r, sig, "as_run")
            al["rules_live_log"] = rules.live_alerts(cfg, r)
            om = pd.read_csv(run_dir(cfg, r) / "imu_detection_results.csv", usecols=["timestamp_sim", "vehicle_id", "is_crash"])
            om = om[om.is_crash == 1]
            al["old_model"] = pd.DataFrame({"vehicle": om.vehicle_id, "t": om.timestamp_sim, "kind": "", "partner": ""})
        for m, d in al.items():
            A.append(d.assign(run=r["run"], method=m))
        vh = sum(s.t.iloc[-1] - s.t.iloc[0] for s in sig.values()) / 3600
        meta.append(dict(run=r["run"], idx=idx, condition=r["condition"], type=r["type"], source=source,
                         vehicle_hours=vh, duration_s=r["duration_s"]))
        log(variant, r["run"], len(w), "windows,", int((w.label == 1).sum()), "positive")
    data = dict(windows=pd.concat(W, ignore_index=True), incidents=pd.concat(I, ignore_index=True),
                alerts=pd.concat(A, ignore_index=True), meta=pd.DataFrame(meta))
    cache.parent.mkdir(exist_ok=True)
    pickle.dump(data, open(cache, "wb"))
    return data


# --------------------------------------------------------------------------- alarms and matching

def _first_of_groups(run, vehicle, t, merge):
    key = np.char.add(np.char.add(run.astype(str), "/"), vehicle.astype(str))
    new = np.ones(len(t), bool)
    new[1:] = (key[1:] != key[:-1]) | (t[1:] - t[:-1] > merge)
    return new


def episodes(df, score, thr, merge):
    """Alarm episodes: windows with score >= thr, one vehicle's alarms closer than merge s merged;
    the alarm time is the first window's end (when the decision can be made)."""
    m = score >= thr
    if not m.any():
        return pd.DataFrame(columns=["run", "vehicle", "t"])
    d = df.loc[m, ["run", "vehicle", "t_end"]].sort_values(["run", "vehicle", "t_end"])
    new = _first_of_groups(d.run.to_numpy(), d.vehicle.to_numpy(), d.t_end.to_numpy(), merge)
    return pd.DataFrame({"run": d.run.to_numpy()[new], "vehicle": d.vehicle.to_numpy()[new], "t": d.t_end.to_numpy()[new]})


def merge_alarms(al, merge):
    if al.empty:
        return al.reset_index(drop=True)
    al = al.sort_values(["run", "vehicle", "t"]).reset_index(drop=True)
    return al[_first_of_groups(al.run.to_numpy(), al.vehicle.to_numpy(), al.t.to_numpy(), merge)].reset_index(drop=True)


def apply_coverage(cfg, data):
    """Ground-truth coverage (config labels.ego_only_untrusted_vehicles): those vehicles' windows in
    ego-only runs are never negatives, their alarms there are 'unverified', and their hours are not
    false-alarm exposure. Returns the set of untrusted (run, vehicle) pairs."""
    meta, w = data["meta"], data["windows"]
    ego_runs = set(meta[meta.source == "ego_only"].run)
    veh = set(cfg["labels"]["ego_only_untrusted_vehicles"])
    sel = w.run.isin(ego_runs) & w.vehicle.isin(veh)
    w.loc[sel & (w.label == 0), "label"] = -1
    span = w[sel].groupby("run").apply(lambda g: (g.t_end.max() - g.t_start.min()) / 3600, include_groups=False)
    meta["trusted_vehicle_hours"] = meta.vehicle_hours - meta.run.map(span).fillna(0.0)
    return frozenset((r, v) for r in ego_runs for v in veh)


def match(cfg, alarms, inc, untrusted=frozenset()):
    """Event-level matching. An alarm in [incident start - match_before_s, end + match_after_s] of
    a significant incident of the same vehicle is a TP; near an insignificant touch it is ignored;
    on a vehicle without full ground truth it is unverified; otherwise it is a false alarm.
    Returns (incidents with detected / latency / alarm index, alarms with status)."""
    ev = cfg["evaluation"]
    inc = inc.copy()
    inc["detected"], inc["latency_s"], inc["alarm_idx"] = False, np.nan, -1
    al = alarms.reset_index(drop=True).copy()
    status = np.array(["FA"] * len(al), dtype=object)
    by = {k: g for k, g in inc.groupby(["run", "vehicle"])}
    for i, (run, veh, t) in enumerate(zip(al.run, al.vehicle, al.t)):
        g = by.get((run, veh))
        if (run, veh) in untrusted:
            status[i] = "unverified"
        if g is None:
            continue
        hit = g[(g.t_start - ev["match_before_s"] <= t) & (t <= g.t_end + ev["match_after_s"])]
        if hit.empty:
            continue
        status[i] = "FA"
        sig = hit[hit.significant]
        if sig.empty:
            status[i] = "ignored"
            continue
        status[i] = "TP"
        for j in sig.index:
            if not inc.at[j, "detected"]:
                inc.loc[j, ["detected", "latency_s", "alarm_idx"]] = [True, t - inc.at[j, "t_start"], i]
    al["status"] = status
    return inc, al


def fa_rate(al, meta, runs):
    n = int(((al.status == "FA") & al.run.isin(runs)).sum())
    return n, n / meta[meta.run.isin(runs)].trusted_vehicle_hours.sum()


def choose_threshold(cfg, df, score, inc, meta, runs, untrusted):
    """Lowest threshold whose alarms on the TRAINING runs stay under the false-alarm target."""
    target = cfg["stage1"]["threshold_max_fa_per_vehicle_hour"]
    grid = np.unique(np.quantile(score[df.label.to_numpy() == 1], np.linspace(0, 1, 41)))
    grid = np.unique(np.concatenate([grid, np.linspace(0.05, 0.99, 48)])) if score.max() <= 1 else grid
    inc_t = inc[inc.run.isin(runs)]
    for thr in grid:
        _, al = match(cfg, episodes(df, score, thr, cfg["stage1"]["alarm_merge_s"]), inc_t, untrusted)
        if fa_rate(al, meta, runs)[1] <= target:
            return float(thr)
    return float(grid[-1])


# --------------------------------------------------------------------------- Stage 1 model

def fit_hgb(cfg, X, y, seed):
    m = cfg["stage1"]["model"]
    clf = HistGradientBoostingClassifier(max_depth=m["max_depth"], max_iter=m["max_iter"],
                                         learning_rate=m["learning_rate"], min_samples_leaf=m["min_samples_leaf"],
                                         l2_regularization=m["l2_regularization"], class_weight="balanced",
                                         random_state=seed)
    return clf.fit(X, y)


def train_subset(cfg, df, seed):
    """All positives + a fixed random share of negatives (ignore windows dropped)."""
    rng = np.random.default_rng(seed)
    lab = df.label.to_numpy()
    keep = (lab == 1) | ((lab == 0) & (rng.random(len(df)) < cfg["stage1"]["negative_keep_fraction"]))
    return df.loc[keep, FEATURES].to_numpy(), lab[keep]


def train_stage1(cfg, df_train, inc, meta, seed, untrusted):
    """Inner grouped CV on the training runs -> out-of-fold scores -> isotonic calibration and the
    threshold; then one model on all training runs. Nothing from the held-out run is used."""
    runs = sorted(df_train.run.unique())
    oof = np.full(len(df_train), np.nan)
    gkf = GroupKFold(n_splits=min(cfg["stage1"]["inner_folds"], len(runs)))
    for k, (tr, te) in enumerate(gkf.split(df_train, groups=df_train.run)):
        X, y = train_subset(cfg, df_train.iloc[tr], seed + k)
        oof[te] = fit_hgb(cfg, X, y, seed + k).predict_proba(df_train.iloc[te][FEATURES].to_numpy())[:, 1]
    lab = df_train.label.to_numpy()
    ok = lab >= 0
    iso = IsotonicRegression(out_of_bounds="clip", y_min=0, y_max=1).fit(oof[ok], lab[ok])
    prob = iso.predict(oof)
    thr = choose_threshold(cfg, df_train, prob, inc, meta, runs, untrusted)
    X, y = train_subset(cfg, df_train, seed)
    return dict(model=fit_hgb(cfg, X, y, seed), iso=iso, thr=thr)


def predict(st, df):
    return st["iso"].predict(st["model"].predict_proba(df[FEATURES].to_numpy())[:, 1])


# --------------------------------------------------------------------------- evaluation

def evaluate(cfg, variant, data, out):
    seed = cfg["seed"]
    df, inc, meta, alerts = data["windows"], data["incidents"], data["meta"], data["alerts"]
    test = cfg["evaluation"]["test_runs"]
    dev = [r for r in meta.run if r not in test]
    merge = cfg["stage1"]["alarm_merge_s"]
    untrusted = apply_coverage(cfg, data)
    df["prob_loro"] = np.nan

    # ---- leave-one-run-out over the development runs
    model_al, thr_rows = [], []
    for k, r in enumerate(dev):
        tr_runs = [x for x in dev if x != r]
        tr_df = df[df.run.isin(tr_runs)]
        st = train_stage1(cfg, tr_df, inc, meta, seed + 100 * k, untrusted)
        te_df = df[df.run == r]
        p = predict(st, te_df)
        g_thr = choose_threshold(cfg, tr_df, tr_df.amag_peak.to_numpy(), inc, meta, tr_runs, untrusted)
        model_al.append(episodes(te_df, p, st["thr"], merge).assign(method="model"))
        model_al.append(episodes(te_df, te_df.amag_peak.to_numpy(), g_thr, merge).assign(method="peak_g"))
        df.loc[te_df.index, "prob_loro"] = p
        thr_rows.append(dict(held_out=r, model_threshold=st["thr"], peak_g_threshold_g=g_thr))
        log(variant, "LORO", r, f"thr={st['thr']:.3f}", f"peak_g_thr={g_thr:.2f}")
    pd.DataFrame(thr_rows).to_csv(out / "loro_thresholds.csv", index=False)

    # ---- final model on all development runs, tested once on the held-out run(s)
    dev_df = df[df.run.isin(dev)]
    final = train_stage1(cfg, dev_df, inc, meta, seed, untrusted)
    test_df = df[df.run.isin(test)]
    p_test = predict(final, test_df)
    g_thr_final = choose_threshold(cfg, dev_df, dev_df.amag_peak.to_numpy(), inc, meta, dev, untrusted)
    model_al.append(episodes(test_df, p_test, final["thr"], merge).assign(method="model"))
    model_al.append(episodes(test_df, test_df.amag_peak.to_numpy(), g_thr_final, merge).assign(method="peak_g"))
    df.loc[test_df.index, "prob_loro"] = p_test
    save_model(cfg, variant, final, dev, g_thr_final)
    log(variant, "final model", f"thr={final['thr']:.3f}", f"peak_g_thr={g_thr_final:.2f}")

    # ---- Stage 2 on every model / peak-g alarm; a two-vehicle result also alarms the partner
    #      (as the rules do: a car hit while held stopped often shows no IMU response itself)
    sig_cache = {}

    def sigs(run):
        if run not in sig_cache:
            sig_cache[run] = signals_for(cfg, run_meta(cfg, run), int(meta[meta.run == run].idx.iloc[0]), variant)
        return sig_cache[run]

    learned = []
    for a_m in model_al:
        a_m = a_m.reset_index(drop=True)
        res = [stage2.classify(cfg, sigs(a.run), a.vehicle, a.t, cfg["stage2"]["peak_search_s"])[:3]
               for a in a_m.itertuples()]
        a_m["kind"] = [k for k, _, _ in res]
        a_m["partner"] = [p for _, p, _ in res]
        part = a_m[a_m.partner != ""]
        part = part.assign(vehicle=part.partner, partner=part.vehicle)
        learned.append(pd.concat([a_m, part], ignore_index=True))

    # ---- every setup (the rules need no training: the same alarms count in dev and test)
    al = pd.concat(learned + [alerts[["run", "vehicle", "t", "kind", "partner", "method"]]], ignore_index=True)
    al[["kind", "partner"]] = al[["kind", "partner"]].fillna("")
    m_al = al[al.method == "model"]
    r_al = merge_alarms(al[al.method == "rules_no_model"].drop(columns="method"), merge)
    both = merge_alarms(pd.concat([r_al, m_al.drop(columns="method")]), merge)
    keep = [((m_al.run == a.run) & (m_al.vehicle == a.vehicle) & ((m_al.t - a.t).abs() <= 3.0)).any()
            for a in r_al.itertuples()]
    al = pd.concat([al, both.assign(method="rules_no_model_OR_model"),
                    r_al[np.array(keep, bool)].assign(method="rules_no_model_AND_model")], ignore_index=True)

    rows, per_run, fa_list, inc_out, s2_rows = [], [], [], [], []
    for m in dict.fromkeys(al.method):
        a_m = merge_alarms(al[al.method == m].drop(columns="method"), merge)
        im, am = match(cfg, a_m, inc, untrusted)
        am["method"] = m
        fa_list.append(am[am.status.isin(["FA", "unverified"])])
        for _, x in im[im.detected & im.significant].iterrows():          # crash type of each detection
            a = am.loc[int(x.alarm_idx)]
            if m == "old_model":
                continue
            s2_rows.append(dict(method=m, run=x.run, vehicle=x.vehicle, t_start=x.t_start, gt_kind=x.kind,
                                gt_partners=x.partners, pred_kind=a.kind, pred_partner=a.partner))
        im["method"] = m
        inc_out.append(im)
        for split, runs_ in (("dev_loro", dev), ("test", test)):
            rows.append(summarise(m, split, im, am, meta, runs_))
        for r in meta.run:
            ir, ar = im[(im.run == r) & im.significant], am[am.run == r]
            per_run.append(dict(method=m, run=r, split="test" if r in test else "dev_loro", incidents=len(ir),
                                detected=int(ir.detected.sum()), false_alarms=int((ar.status == "FA").sum()),
                                unverified_alarms=int((ar.status == "unverified").sum()),
                                vehicle_hours=round(float(meta[meta.run == r].trusted_vehicle_hours.iloc[0]), 3)))
    summ = pd.DataFrame(rows)
    summ.to_csv(out / "summary.csv", index=False)
    pr = pd.DataFrame(per_run).merge(meta[["run", "condition", "source"]], on="run")
    pr.to_csv(out / "per_run.csv", index=False)
    pr.pivot_table(index=["run", "split", "condition", "source", "incidents"], columns="method",
                   values="detected", aggfunc="first").to_csv(out / "per_run_detected.csv")
    pr.pivot_table(index=["run", "split", "condition", "source", "vehicle_hours"], columns="method",
                   values="false_alarms", aggfunc="first").to_csv(out / "per_run_false_alarms.csv")
    pd.concat(inc_out).to_csv(out / "incidents.csv", index=False)
    fa = pd.concat(fa_list).merge(meta[["run", "condition", "source"]], on="run")
    fa = add_fa_context(cfg, variant, fa, meta)
    fa.to_csv(out / "false_alarms.csv", index=False)
    s2 = pd.DataFrame(s2_rows)
    s2["partner_correct"] = [bool(p) and p in str(g).split(";") for p, g in zip(s2.pred_partner, s2.gt_partners)]
    s2["split"] = np.where(s2.run.isin(test), "test", "dev_loro")
    s2.to_csv(out / "stage2_on_detections.csv", index=False)
    oracle = stage2_oracle(cfg, variant, inc, meta, out)
    df[["run", "vehicle", "t_end", "label", "prob_loro", "amag_peak"]].to_csv(out / "window_scores.csv.gz", index=False)
    write_metrics(out, summ, s2, oracle)
    return summ


def add_fa_context(cfg, variant, fa, meta):
    """Peak |a| and speed around each false alarm, so a person can check it (unrecorded contact?)."""
    peaks, speeds = [], []
    cache = {}
    for r in fa.itertuples():
        if r.run not in cache:
            cache[r.run] = signals_for(cfg, run_meta(cfg, r.run), int(meta[meta.run == r.run].idx.iloc[0]), variant)
        s = cache[r.run].get(r.vehicle)
        sel = (s.t >= r.t - 5) & (s.t <= r.t + 1) if s is not None else None
        if s is None or not sel.any():
            peaks.append(np.nan), speeds.append("")
            continue
        a = np.sqrt(s.ax[sel] ** 2 + s.ay[sel] ** 2 + (s.az[sel] - 1) ** 2)
        peaks.append(round(float(a.max()), 2))
        speeds.append(f"{s.speed[sel].max():.0f}->{s.speed[sel].iloc[-1]:.0f}")
    return fa.assign(peak_dyn_g_5s=peaks, speed_kmh_max_to_end=speeds)


def summarise(m, split, im, am, meta, runs):
    i = im[im.run.isin(runs) & im.significant]
    a = am[am.run.isin(runs)]
    mm = meta[meta.run.isin(runs)]
    row = dict(method=m, split=split)
    for src in ("full", "ego_only"):
        s = i[i.run.isin(mm[mm.source == src].run)]
        k, n = int(s.detected.sum()), len(s)
        lo, hi = wilson(k, n)
        row[f"detected_{src}"] = f"{k}/{n}"
        row[f"recall_{src}_ci95"] = f"{lo:.2f}-{hi:.2f}" if n else ""
    for kind in ("two-vehicle", "single-vehicle"):
        s = i[(i.kind == kind) & i.run.isin(mm[mm.source == "full"].run)]
        row[f"detected_full_{kind}"] = f"{int(s.detected.sum())}/{len(s)}"
    lat = i[i.detected].latency_s
    row["latency_median_s"] = round(float(lat.median()), 2) if len(lat) else np.nan
    row["latency_max_s"] = round(float(lat.max()), 2) if len(lat) else np.nan
    row["unverified_alarms_ego_in_ego_only_runs"] = int((a.status == "unverified").sum())
    for grp, sel in [("all", mm.run), ("clear", mm[mm.condition == "clear"].run), ("rain", mm[mm.condition == "rain"].run),
                     ("night", mm[mm.condition == "night"].run), ("full_gt", mm[mm.source == "full"].run),
                     ("ego_only_gt", mm[mm.source == "ego_only"].run)]:
        h = mm[mm.run.isin(sel)].trusted_vehicle_hours.sum()
        n = int(((a.status == "FA") & a.run.isin(sel)).sum())
        if h > 0:
            lo, hi = poisson_rate_ci(n, h)
            row[f"FA_{grp}"] = n
            row[f"FA_per_vh_{grp}"] = round(n / h, 3)
            row[f"FA_per_vh_{grp}_ci95"] = f"{lo:.3f}-{hi:.3f}"
            row[f"vehicle_hours_{grp}"] = round(h, 2)
    return row


def stage2_oracle(cfg, variant, inc, meta, out):
    """Stage 2 alone, given the true crash time (A's peak searched in [t_start - 0.5, t_start + 0.5]):
    the rules, a small leave-one-run-out classifier on the pair features, and a partner-not-equipped test."""
    rows, cand_rows = [], []
    for r in meta.itertuples():
        I = inc[(inc.run == r.run) & inc.significant]
        if I.empty:
            continue
        sig = signals_for(cfg, run_meta(cfg, r.run), r.idx, variant)
        for x in I.itertuples():
            if x.vehicle not in sig:
                continue
            kind, partner, evd, cand = stage2.classify(cfg, sig, x.vehicle, x.t_start + 0.5, 1.0)
            gt_p = x.partners.split(";") if x.partners else []
            unequipped = ""
            if x.kind == "two-vehicle":
                drop = {k: v for k, v in sig.items() if k not in gt_p}
                unequipped = stage2.classify(cfg, drop, x.vehicle, x.t_start + 0.5, 1.0)[0]
            rows.append(dict(run=r.run, vehicle=x.vehicle, t_start=x.t_start, gt_kind=x.kind, gt_partners=x.partners,
                             pred_kind=kind, pred_partner=partner, evidence=evd, n_candidates=len(cand),
                             pred_if_partner_unequipped=unequipped))
            for c in cand.itertuples():
                cand_rows.append(dict(run=r.run, vehicle=x.vehicle, t_start=x.t_start, partner=c.partner,
                                      is_partner=c.partner in gt_p, **{f: getattr(c, f) for f in stage2.PAIR_FEATURES}))
    o = pd.DataFrame(rows)
    o["partner_correct"] = [bool(p) and p in str(g).split(";") for p, g in zip(o.pred_partner, o.gt_partners)]
    C = pd.DataFrame(cand_rows)
    o["clf_kind"], o["clf_partner"] = "single-vehicle", ""
    for r in C.run.unique():                         # leave-one-run-out
        tr, te = C[C.run != r], C[C.run == r]
        if tr.is_partner.nunique() < 2:
            continue
        clf = make_pipeline(StandardScaler(), LogisticRegression(C=1.0, class_weight="balanced", max_iter=1000))
        clf.fit(tr[stage2.PAIR_FEATURES], tr.is_partner)
        te = te.assign(p=clf.predict_proba(te[stage2.PAIR_FEATURES])[:, 1])
        for (veh, t0), g in te.groupby(["vehicle", "t_start"]):
            b = g.loc[g.p.idxmax()]
            if b.p >= 0.5:
                o.loc[(o.run == r) & (o.vehicle == veh) & (o.t_start == t0), ["clf_kind", "clf_partner"]] = ["two-vehicle", b.partner]
    o["clf_partner_correct"] = [bool(p) and p in str(g).split(";") for p, g in zip(o.clf_partner, o.gt_partners)]
    o.to_csv(out / "stage2_oracle.csv", index=False)
    C.to_csv(out / "stage2_pair_features.csv", index=False)
    return o


def write_metrics(out, summ, s2, oracle):
    def conf(d, pred):
        return {f"{g} -> {p}": int(n) for (g, p), n in d.groupby(["gt_kind", pred]).size().items()}

    js = dict(summary=summ.to_dict(orient="records"), stage2_on_detections={}, stage2_oracle={})
    for (m, split), g in s2.groupby(["method", "split"]):
        tv = g[g.gt_kind == "two-vehicle"]
        js["stage2_on_detections"][f"{m} | {split}"] = dict(
            n=len(g), type_correct=int((g.gt_kind == g.pred_kind).sum()),
            partner_correct=f"{int(tv.partner_correct.sum())}/{len(tv)}", confusion=conf(g, "pred_kind"))
    for split, g in (("all_runs", oracle), ("full_gt_runs", oracle[oracle.run.isin(FULL_GT_RUNS)]),
                     ("test_run_43", oracle[oracle.run == "run_43"])):
        tv = g[g.gt_kind == "two-vehicle"]
        js["stage2_oracle"][split] = dict(
            n=len(g), rules_type_correct=int((g.gt_kind == g.pred_kind).sum()),
            rules_partner_correct=f"{int(tv.partner_correct.sum())}/{len(tv)}", rules_confusion=conf(g, "pred_kind"),
            rules_evidence=g.groupby("evidence").size().to_dict(),
            clf_type_correct=int((g.gt_kind == g.clf_kind).sum()),
            clf_partner_correct=f"{int(tv.clf_partner_correct.sum())}/{len(tv)}", clf_confusion=conf(g, "clf_kind"),
            if_partner_unequipped=tv.pred_if_partner_unequipped.value_counts().to_dict())
    json.dump(js, open(out / "metrics.json", "w"), indent=1, default=str)


def save_model(cfg, variant, st, dev, g_thr):
    d = ROOT / "models"
    d.mkdir(exist_ok=True)
    manifest = hashlib.sha256((ROOT / "data" / "MANIFEST.csv").read_bytes()).hexdigest()
    info = dict(version=VERSION, variant=variant, features=FEATURES, threshold=st["thr"],
                peak_g_baseline_threshold_g=g_thr, trained_on_runs=dev, manifest_sha256=manifest,
                window_s=cfg["stage1"]["window_s"], stride_s=cfg["stage1"]["stride_s"], rate_hz=cfg["data"]["rate_hz"],
                model_params=cfg["stage1"]["model"], calibration="isotonic on inner grouped-CV scores",
                created=time.strftime("%Y-%m-%d %H:%M:%S"))
    pickle.dump(dict(model=st["model"], iso=st["iso"], **info), open(d / f"stage1_{variant}.pkl", "wb"))
    json.dump(info, open(d / f"stage1_{variant}.json", "w"), indent=1)


def importance(cfg, variant, data, out):
    """Permutation importance of the final model on development windows (all positives + 5 % of negatives)."""
    from sklearn.inspection import permutation_importance
    pk = pickle.load(open(ROOT / "models" / f"stage1_{variant}.pkl", "rb"))
    df = data["windows"]
    df = df[~df.run.isin(cfg["evaluation"]["test_runs"]) & (df.label >= 0)]
    rng = np.random.default_rng(cfg["seed"])
    s = df[(df.label == 1).to_numpy() | (rng.random(len(df)) < 0.05)]
    r = permutation_importance(pk["model"], s[FEATURES].to_numpy(), s.label.to_numpy(), scoring="average_precision",
                               n_repeats=5, random_state=cfg["seed"])
    imp = pd.DataFrame({"feature": FEATURES, "importance_mean": r.importances_mean, "importance_std": r.importances_std})
    imp.sort_values("importance_mean", ascending=False).to_csv(out / "feature_importance.csv", index=False)
    return imp


def plots(cfg, variant, data, out, imp):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    untrusted = apply_coverage(cfg, data)
    df, inc, meta = data["windows"], data["incidents"], data["meta"]
    dev_runs = list(meta[~meta.run.isin(cfg["evaluation"]["test_runs"])].run)
    dev = df[df.run.isin(dev_runs)]
    fig, ax = plt.subplots(1, 2, figsize=(11, 4))
    for col, name in (("prob_loro", "model (leave-one-run-out)"), ("amag_peak", "peak |a| alone")):
        vals = dev[col].to_numpy()
        pts = []
        for thr in np.unique(np.quantile(vals[dev.label.to_numpy() == 1], np.linspace(0, 1, 30))):
            im, al = match(cfg, episodes(dev, vals, thr, cfg["stage1"]["alarm_merge_s"]), inc[inc.run.isin(dev_runs)], untrusted)
            pts.append((fa_rate(al, meta, dev_runs)[1], im[im.significant].detected.mean()))
        pts = np.array(pts)
        ax[0].plot(pts[:, 0], pts[:, 1], marker=".", label=name)
    ax[0].set_xscale("symlog", linthresh=0.01)
    ax[0].set_xlabel("false alarms per vehicle-hour (dev runs)")
    ax[0].set_ylabel("share of crash incidents detected")
    ax[0].set_title(f"Stage 1 trade-off ({variant})")
    ax[0].legend()
    imp = imp.sort_values("importance_mean")
    ax[1].barh(imp.feature, imp.importance_mean, xerr=imp.importance_std)
    ax[1].set_title("permutation importance (drop in avg. precision)")
    fig.tight_layout()
    fig.savefig(out / "stage1_tradeoff_and_importance.png", dpi=120)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", choices=["clean", "noisy"], action="append")
    args = ap.parse_args()
    cfg = load_config()
    np.random.seed(cfg["seed"])
    for variant in args.variant or ["clean", "noisy"]:
        out = ROOT / "results" / variant
        out.mkdir(parents=True, exist_ok=True)
        data = prepare(cfg, variant)
        summ = evaluate(cfg, variant, data, out)
        imp = importance(cfg, variant, data, out)
        plots(cfg, variant, data, out, imp)
        log(variant, "done")
        print(summ[["method", "split", "detected_full", "detected_ego_only", "FA_all", "FA_per_vh_all",
                    "latency_median_s"]].to_string())


if __name__ == "__main__":
    main()
