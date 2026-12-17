"""Stage 2: two-vehicle or single-vehicle crash, and which partner.

For a crash alarm on vehicle A at time t: A's impact = its largest |a| (gravity removed) in the
peak_search span before t. Every vehicle B within search_radius_m of A around that impact is a
candidate, with pair features:
  peak_dt     |t_peak(B) - t_peak(A)| (one shared clock, so a real contact is 0-2 samples)
  peak_b      B's own |a| peak (g) in the same span
  angle_deg   angle between A's and B's impact directions in the world frame (heading-rotated)
  dv_b, dv_a  speed change (max - min, km/h) of each car around the impact
  gap_m       smallest footprint gap (4.6 x 2.0 m boxes) around the impact; dist_m centre distance
  closing_kmh how fast the centre distance shrank in the 1 s before the impact
Rule, two evidence levels:
  mutual_imu   some B with peak_dt, peak_b, gap_m inside the config limits AND (angle >=
               min_opposite_deg or dv_b >= min_partner_dv_kmh): both IMUs saw the same impact.
  gps_contact  no mutual match, but some B's footprint touches A's (gap <= contact_max_gap_m) while
               closing (>= contact_min_closing_kmh) and A's own speed changed (>= contact_min_dv_a_kmh).
               Needed because a CARLA car that is hit while held stopped often shows almost no IMU
               response (run_39 A-H/A-F/A-C: 0.05-0.12 g); depends on accurate GPS.
-> two-vehicle with that B. A candidate that was close but has no data at the impact (left the
simulation / not equipped) -> "unknown partner". Otherwise single-vehicle (reported as
"single-vehicle or unknown partner" unless the fleet is fully equipped).
"""
import math

import numpy as np
import pandas as pd

from .rules import footprint_gap_m

PAIR_FEATURES = ["peak_dt", "peak_b", "angle_deg", "dv_b", "dv_a", "gap_m", "dist_m", "closing_kmh"]


def _amag(s, idx):
    ax, ay, az = s.ax.to_numpy()[idx], s.ay.to_numpy()[idx], s.az.to_numpy()[idx] - 1.0
    return np.sqrt(ax * ax + ay * ay + az * az)


def _world_dir(s, i):
    ax, ay = s.ax.to_numpy()[i], s.ay.to_numpy()[i]
    h = math.radians(s.heading.to_numpy()[i])
    return ax * math.cos(h) - ay * math.sin(h), ax * math.sin(h) + ay * math.cos(h)


def _between(s, t0, t1):
    t = s.t.to_numpy()
    return np.arange(np.searchsorted(t, t0), np.searchsorted(t, t1, side="right"))


def candidates(cfg, signals, vehicle, t_alarm, search_back_s):
    """Pair features of every nearby vehicle; returns (DataFrame, t_peak_A, unknown_partners)."""
    c2 = cfg["stage2"]
    fp = tuple(cfg["rules"]["default_footprint"])
    sa = signals[vehicle]
    ia = _between(sa, t_alarm - search_back_s, t_alarm)
    if not len(ia):
        return pd.DataFrame(columns=["partner"] + PAIR_FEATURES), None, []
    pa = ia[np.argmax(_amag(sa, ia))]
    ta = sa.t.to_numpy()[pa]
    w = c2["search_window_s"]
    span_a = _between(sa, ta - w, ta + w)
    da = _world_dir(sa, pa)
    rows, unknown = [], []
    for other, sb in signals.items():
        if other == vehicle:
            continue
        ib = _between(sb, ta - w, ta + w)
        if len(ib) < 3:
            # B left the data shortly before the impact while it was close to A
            tb = sb.t.to_numpy()
            last = np.searchsorted(tb, ta) - 1
            if 0 <= last and ta - tb[last] <= 3.0:
                j = _between(sa, tb[last] - 0.05, tb[last] + 0.05)
                if len(j) and math.hypot(sa.x.to_numpy()[j[0]] - sb.x.to_numpy()[last],
                                         sa.y.to_numpy()[j[0]] - sb.y.to_numpy()[last]) <= c2["search_radius_m"]:
                    unknown.append(other)
            continue
        # align B to A's samples by frame (one shared simulation clock)
        common = np.intersect1d(sa.frame.to_numpy()[span_a], sb.frame.to_numpy()[ib])
        if not len(common):
            continue
        fa = pd.Index(sa.frame.to_numpy()).get_indexer(common)
        fb = pd.Index(sb.frame.to_numpy()).get_indexer(common)
        dist = np.hypot(sa.x.to_numpy()[fa] - sb.x.to_numpy()[fb], sa.y.to_numpy()[fa] - sb.y.to_numpy()[fb])
        if dist.min() > c2["search_radius_m"]:
            continue
        mb = _amag(sb, ib)
        pb = ib[np.argmax(mb)]
        db = _world_dir(sb, pb)
        na, nb = math.hypot(*da), math.hypot(*db)
        angle = math.degrees(math.acos(max(-1.0, min(1.0, (da[0] * db[0] + da[1] * db[1]) / (na * nb))))) \
            if na > 1e-6 and nb > 1e-6 else 0.0
        gap = min(footprint_gap_m((sa.x.to_numpy()[i], sa.y.to_numpy()[i], sa.heading.to_numpy()[i]),
                                  (sb.x.to_numpy()[j], sb.y.to_numpy()[j], sb.heading.to_numpy()[j]), fp)
                  for i, j in zip(fa, fb))
        k = min(np.searchsorted(sa.t.to_numpy()[fa], ta), len(fa) - 1)
        closing = (dist[0] - dist[k]) / max(sa.t.to_numpy()[fa][k] - sa.t.to_numpy()[fa][0], 0.05) * 3.6
        vb, va = sb.speed.to_numpy()[ib], sa.speed.to_numpy()[span_a]
        rows.append(dict(partner=other, peak_dt=abs(sb.t.to_numpy()[pb] - ta), peak_b=float(mb.max()),
                         angle_deg=angle, dv_b=float(vb.max() - vb.min()), dv_a=float(va.max() - va.min()),
                         gap_m=gap, dist_m=float(dist.min()), closing_kmh=closing))
    return pd.DataFrame(rows, columns=["partner"] + PAIR_FEATURES), ta, unknown


def rule_matches(cfg, cand):
    c2 = cfg["stage2"]
    return cand[(cand.peak_dt <= c2["max_peak_dt_s"] + 1e-9) & (cand.peak_b >= c2["min_partner_peak_g"])
                & (cand.gap_m <= c2["max_gap_m"])
                & ((cand.angle_deg >= c2["min_opposite_deg"]) | (cand.dv_b >= c2["min_partner_dv_kmh"]))]


def contact_matches(cfg, cand):
    c2 = cfg["stage2"]
    return cand[(cand.gap_m <= c2["contact_max_gap_m"]) & (cand.closing_kmh >= c2["contact_min_closing_kmh"])
                & (cand.dv_a >= c2["contact_min_dv_a_kmh"])]


def decide(cfg, cand, unknown):
    """Returns (kind, partner, evidence)."""
    m = rule_matches(cfg, cand)
    if len(m):
        best = m.sort_values(["peak_dt", "peak_b"], ascending=[True, False]).iloc[0]
        return "two-vehicle", best.partner, "mutual_imu"
    m = contact_matches(cfg, cand)
    if len(m):
        best = m.sort_values(["gap_m", "dist_m"]).iloc[0]
        return "two-vehicle", best.partner, "gps_contact"
    if unknown:
        return "unknown-partner", "", "partner_without_data"
    single = "single-vehicle" if cfg["stage2"]["fleet_fully_equipped"] else "single-vehicle-or-unknown-partner"
    return single, "", "no_partner"


def classify(cfg, signals, vehicle, t_alarm, search_back_s):
    cand, ta, unknown = candidates(cfg, signals, vehicle, t_alarm, search_back_s)
    return (*decide(cfg, cand, unknown), cand)
