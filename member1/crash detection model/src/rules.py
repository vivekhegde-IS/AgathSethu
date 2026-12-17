"""Offline replay of Member 1's GPS + physics crash rules, as they ran in S10b
(reference/netra_full_run_S10b_as_run.py: _queues_pair_check, _find_collision_partner,
_single_vehicle_crash, process_pending_associations). Thresholds are copied verbatim.

Two evidence sources for the per-vehicle IMU evidence (the live IMUCrashDetectorV2 windows):
  as_run    - the logged imu_detection_results.csv: features AND the old model's probability.
  no_model  - the same features recomputed from the signals (so noise can be added), with the
              old model removed (probability 0). This is how the rules work once the old model is gone.
Offline differences: all data is available at once (no waiting for late GPS), and vehicle
footprints use the code's DEFAULT_FOOTPRINT (4.6 x 2.0 m) because bounding boxes were not logged.
"""
import math

import numpy as np
import pandas as pd

from .common import run_dir

# --- thresholds from reference/netra_full_run_S10b_as_run.py ---
GPS_PAIR_TIME_TOLERANCE_S = 0.60
GPS_APPROACH_LOOKBACK_S = 1.25
GPS_POST_IMPACT_LOOKAHEAD_S = 0.60
GPS_MIN_POST_SEPARATION_M = 0.75
GPS_PAIR_CONFIRMATION_SCORE = 5
GPS_PAIR_EVENT_COOLDOWN_S = 1.5
CRASH_CANDIDATE_MIN_PROB = 0.35
CRASH_CANDIDATE_HIGH_PROB = 0.50
CRASH_CONFIRMATION_COOLDOWN_S = 3.0
IMU_PARTNER_WINDOW_S = 0.75
IMU_PARTNER_MIN_PROB = 0.20
IMU_IMPACT_G_MIN = 1.50
IMU_IMPACT_JERK_MIN = 1.00
IMU_IMPACT_ROTATIONAL_MIN = 10.0
IMU_IMPACT_SPEED_CHANGE_MIN_KMH = 5.0
GPS_PRIMARY_PRE_SPEED_MIN_KMH = 6.0
GPS_PARTNER_PRE_SPEED_MIN_KMH = 1.0
GPS_RELATIVE_SPEED_COLLISION_MIN_KMH = 8.0
GPS_CLOSING_COLLISION_MIN_M = 0.50
SINGLE_IMU_HIGH_PROB = 0.55
SINGLE_IMU_STRONG_G = 3.0
PAIR_REPEAT_SUPPRESS_S = 6.0
SINGLE_VEHICLE_AFTER_CRASH_S = 5.0
GPS_PAIR_MAX_GAP_M = 1.5
GPS_CONTACT_GAP_M = 0.30
GPS_EITHER_PRE_SPEED_MIN_KMH = 2.0
GPS_CLOSING_SPEED_MIN_KMH = 3.0
GPS_CLOSING_SPEED_WINDOW_S = 0.5
SINGLE_VEHICLE_G_MIN = 3.5
SINGLE_VEHICLE_SPEED_LOSS_KMH = 15.0
SINGLE_VEHICLE_FIRM_G = 5.0
SINGLE_VEHICLE_STOP_KMH = 5.0
SINGLE_VEHICLE_STOP_WINDOW_S = 2.5
SINGLE_VEHICLE_LOSS_WINDOW_S = 1.0
IMU_PHYSICAL_TRIGGER_G = 3.5
CANDIDATE_STATUSES = ("IMU_IMPACT_CANDIDATE", "IMU_HIGH_CANDIDATE")


# --------------------------------------------------------------------------- geometry

def footprint_corners(x, y, heading_deg, fp):
    ex, ey, cx, cy = fp
    h = math.radians(heading_deg)
    c, s = math.cos(h), math.sin(h)
    ox, oy = x + cx * c - cy * s, y + cx * s + cy * c
    return [(ox + dx * c - dy * s, oy + dx * s + dy * c)
            for dx, dy in ((ex, ey), (ex, -ey), (-ex, -ey), (-ex, ey))]


def footprint_gap_m(a, b, fp, fp_b=None):
    """Shortest distance between two footprints (0 when they overlap); a, b = (x, y, heading).
    fp is a's footprint and fp_b b's (default: the same as a's)."""
    pa, pb = footprint_corners(*a, fp), footprint_corners(*b, fp_b or fp)

    def separated(p, q):
        for poly in (p, q):
            for i in range(4):
                x1, y1 = poly[i]
                x2, y2 = poly[(i + 1) % 4]
                nx, ny = y2 - y1, x1 - x2
                pp = [nx * x + ny * y for x, y in p]
                qq = [nx * x + ny * y for x, y in q]
                if max(pp) < min(qq) or max(qq) < min(pp):
                    return True
        return False

    if not separated(pa, pb):
        return 0.0

    def point_segment(px, py, x1, y1, x2, y2):
        dx, dy = x2 - x1, y2 - y1
        t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)))
        return math.hypot(px - x1 - t * dx, py - y1 - t * dy)

    return min(point_segment(px, py, *poly[i], *poly[(i + 1) % 4])
               for pts, poly in ((pa, pb), (pb, pa)) for px, py in pts for i in range(4))


class Track:
    """GPS history of one vehicle with nearest-sample lookup."""

    def __init__(self, s):
        self.t = s.t.to_numpy()
        self.x, self.y = s.x.to_numpy(), s.y.to_numpy()
        self.v, self.h = s.speed.to_numpy(), s.heading.to_numpy()

    def near(self, t, tol=GPS_PAIR_TIME_TOLERANCE_S):
        i = np.searchsorted(self.t, t)
        best = None
        for j in (i - 1, i):
            if 0 <= j < len(self.t) and (best is None or abs(self.t[j] - t) < abs(self.t[best] - t)):
                best = j
        return best if best is not None and abs(self.t[best] - t) <= tol else None

    def between(self, t0, t1):
        return np.arange(np.searchsorted(self.t, t0), np.searchsorted(self.t, t1, side="right"))

    def pose(self, i):
        return (self.x[i], self.y[i], self.h[i])

    def vel(self, i):
        v, h = self.v[i] / 3.6, math.radians(self.h[i])
        return v * math.cos(h), v * math.sin(h)


# --------------------------------------------------------------------------- IMU evidence

def evidence_as_run(cfg, run):
    d = pd.read_csv(run_dir(cfg, run) / "imu_detection_results.csv",
                    usecols=["timestamp_sim", "vehicle_id", "crash_probability", "status",
                             "g_force_peak", "jerk_peak", "rotational_shock"])
    d = d.rename(columns={"timestamp_sim": "t", "vehicle_id": "vehicle", "crash_probability": "p"})
    return {v: g.sort_values("t").reset_index(drop=True) for v, g in d.groupby("vehicle")}


def evidence_recomputed(cfg, signals):
    """The live detector's features: last 100 samples (5 s at 20 Hz), one result every 20 samples
    (1 s), after a 1.5 s warm-up. g in g with gravity; jerk = np.diff (not divided by dt), as live."""
    W, S = cfg["rules"]["imu_window_samples"], cfg["rules"]["imu_stride_samples"]
    out = {}
    for vid, s in signals.items():
        t = s.t.to_numpy()
        start = np.searchsorted(t, t[0] + cfg["rules"]["imu_warmup_s"])
        ends = np.arange(start + W - 1, len(t), S)
        rows = []
        for e in ends:
            sl = slice(e - W + 1, e + 1)
            ax, ay, az = s.ax.to_numpy()[sl], s.ay.to_numpy()[sl], s.az.to_numpy()[sl]
            gx, gy, gz = s.gx.to_numpy()[sl], s.gy.to_numpy()[sl], s.gz.to_numpy()[sl]
            jerk = max(np.abs(np.diff(ax)).max(), np.abs(np.diff(ay)).max(), np.abs(np.diff(az)).max())
            rows.append((t[e], np.sqrt(ax * ax + ay * ay + az * az).max(), jerk, gx.std() + gy.std() + gz.std()))
        ev = pd.DataFrame(rows, columns=["t", "g_force_peak", "jerk_peak", "rotational_shock"])
        ev["p"], ev["status"], ev["vehicle"] = 0.0, "NORMAL", vid
        out[vid] = ev
    return out


# --------------------------------------------------------------------------- replay

def load_footprints(cfg, run):
    """Real per-car footprints from vehicle_footprints.csv (logged from run_45 on), else None."""
    p = run_dir(cfg, run) / "vehicle_footprints.csv"
    if not p.exists():
        return None
    d = pd.read_csv(p)
    return {r.vehicle_id: (r.half_length_m, r.half_width_m, r.center_offset_x_m, r.center_offset_y_m)
            for r in d.itertuples()}


class Replay:
    def __init__(self, cfg, signals, evidence, partner_min_prob=IMU_PARTNER_MIN_PROB,
                 physical_trigger_g=IMU_PHYSICAL_TRIGGER_G, footprints=None, contact_mode="footprint"):
        """contact_mode: footprint (live rules: footprint gap <= 0.30 m etc.) or mutual_imu
        (config rules.mutual_imu: both cars' IMU peaks within max_dt_s, centres within max_dist_m)."""
        self.partner_min_prob = partner_min_prob
        self.physical_trigger_g = physical_trigger_g
        self.fp = tuple(cfg["rules"]["default_footprint"])
        self.fps = footprints or {}
        self.contact_mode = contact_mode
        self.mutual = cfg["rules"]["mutual_imu"]
        self.tr = {v: Track(s) for v, s in signals.items()}
        self.dyn = {v: (s.t.to_numpy(), np.sqrt(s.ax.to_numpy() ** 2 + s.ay.to_numpy() ** 2 + (s.az.to_numpy() - 1) ** 2))
                    for v, s in signals.items()}
        self.ev = evidence
        self.last_confirmed = {}
        self.pair_last = {}
        self.alerts = []

    # helpers mirroring the live methods
    def gap(self, a, i, b, j):
        return footprint_gap_m(self.tr[a].pose(i), self.tr[b].pose(j),
                               self.fps.get(a, self.fp), self.fps.get(b, self.fp))

    # mutual-IMU contact (noise-tolerant): both cars feel the impact together, and are close
    def impact_peak(self, name, t0, t1):
        t, a = self.dyn[name]
        i0, i1 = np.searchsorted(t, t0), np.searchsorted(t, t1, side="right")
        if i1 <= i0:
            return None, 0.0
        k = i0 + int(np.argmax(a[i0:i1]))
        return t[k], float(a[k])

    def mutual_partners(self, name, t0, t1):
        """Cars whose own |a| peak lies within max_dt_s of name's peak in [t0, t1], is >= min_g,
        with GPS centres within max_dist_m around that time. Sorted by the partner's peak."""
        m = self.mutual
        ta, ga = self.impact_peak(name, t0, t1)
        if ta is None or ga < m["min_g"]:
            return [], ta
        out = []
        for other, tb in self.tr.items():
            if other == name:
                continue
            _, gb = self.impact_peak(other, ta - m["max_dt_s"], ta + m["max_dt_s"])
            if gb < m["min_g"]:
                continue
            d = [self.dist(name, i, other, j) for i in self.tr[name].between(ta - 0.5, ta + 0.5)
                 if (j := tb.near(self.tr[name].t[i], 0.10)) is not None]
            if d and min(d) <= m["max_dist_m"]:
                out.append((gb, other))
        return [o for _, o in sorted(out, reverse=True)], ta

    def dist(self, a, i, b, j):
        return math.hypot(self.tr[a].x[i] - self.tr[b].x[j], self.tr[a].y[i] - self.tr[b].y[j])

    def impact_signature(self, name, e):
        if sum([e.g_force_peak >= IMU_IMPACT_G_MIN, e.jerk_peak >= IMU_IMPACT_JERK_MIN,
                e.rotational_shock >= IMU_IMPACT_ROTATIONAL_MIN]) >= 2:
            return True
        tr = self.tr[name]
        past, cur = tr.near(e.t - 0.75, 0.20), tr.near(e.t, 0.20)
        return past is not None and cur is not None and \
            abs(tr.v[past] - tr.v[cur]) >= IMU_IMPACT_SPEED_CHANGE_MIN_KMH

    def max_speed(self, name, t0, t1):
        idx = self.tr[name].between(t0, t1)
        return float(self.tr[name].v[idx].max()) if len(idx) else 0.0

    def closing_speed(self, a, b, event_t):
        ta = self.tr[a]
        track = []
        for i in ta.between(event_t - GPS_CLOSING_SPEED_WINDOW_S - 0.25, event_t):
            j = self.tr[b].near(ta.t[i], 0.10)
            if j is not None:
                track.append((ta.t[i], self.dist(a, i, b, j)))
        best, k = None, 0
        for t, d in track:
            if t < event_t - GPS_CLOSING_SPEED_WINDOW_S:
                continue
            while k + 1 < len(track) and track[k + 1][0] <= t - 0.2:
                k += 1
            t0, d0 = track[k]
            if t - t0 < 0.1:
                continue
            v = (d0 - d) / (t - t0) * 3.6
            best = v if best is None else max(best, v)
        return 0.0 if best is None else best

    def affected(self, name, event_t):
        tr = self.tr[name]
        sp = tr.v[tr.between(event_t - 0.5, event_t + GPS_POST_IMPACT_LOOKAHEAD_S + 0.4)]
        before = tr.v[tr.between(event_t - 1.0, event_t - 0.1)]
        return len(sp) > 0 and (sp.max() <= GPS_PARTNER_PRE_SPEED_MIN_KMH
                                or (len(before) > 0 and before.max() <= GPS_PARTNER_PRE_SPEED_MIN_KMH)
                                or sp.max() - sp.min() >= IMU_IMPACT_SPEED_CHANGE_MIN_KMH)

    def partner_imu(self, name, t):
        e = self.ev.get(name)
        if e is None:
            return False
        e = e[(e.t - t).abs() <= IMU_PARTNER_WINDOW_S]
        ch = (e.g_force_peak >= IMU_IMPACT_G_MIN).astype(int) + (e.jerk_peak >= IMU_IMPACT_JERK_MIN) + \
             (e.rotational_shock >= IMU_IMPACT_ROTATIONAL_MIN)
        return bool(((e.p >= self.partner_min_prob) & (ch >= 2)).any())

    def find_partner(self, name, c):
        t, p = c["t"], c["p"]
        ta = self.tr[name]
        cand = ta.between(t - GPS_APPROACH_LOOKBACK_S, t + GPS_PAIR_TIME_TOLERANCE_S)
        if not len(cand):
            return None
        ranked = []
        for other, tb in self.tr.items():
            if other == name:
                continue
            best, max_rel = None, 0.0
            for i in cand:
                j = tb.near(ta.t[i])
                if j is None:
                    continue
                (avx, avy), (bvx, bvy) = ta.vel(i), tb.vel(j)
                max_rel = max(max_rel, math.hypot(avx - bvx, avy - bvy) * 3.6)
                g = self.gap(name, i, other, j)
                if g > GPS_PAIR_MAX_GAP_M:
                    continue
                d = self.dist(name, i, other, j)
                if best is None or (g, d) < (best[0], best[1]):
                    best = (g, d, i, j)
            if best is None:
                continue
            g0, _, i0, j0 = best
            event_t = ta.t[i0]
            cp, pp = ta.near(event_t - GPS_APPROACH_LOOKBACK_S, 0.45), tb.near(event_t - GPS_APPROACH_LOOKBACK_S, 0.45)
            if cp is None or pp is None:
                continue
            cf, pf = ta.near(event_t + GPS_POST_IMPACT_LOOKAHEAD_S, 0.55), tb.near(event_t + GPS_POST_IMPACT_LOOKAHEAD_S, 0.55)
            closing = self.gap(name, cp, other, pp) - g0
            post_sep = (self.gap(name, cf, other, pf) - g0) if cf is not None and pf is not None else None
            past_t = event_t - GPS_APPROACH_LOOKBACK_S
            either_moving = max(self.max_speed(name, past_t, event_t),
                                self.max_speed(other, past_t, event_t)) >= GPS_EITHER_PRE_SPEED_MIN_KMH
            closing_fast = self.closing_speed(name, other, event_t) >= GPS_CLOSING_SPEED_MIN_KMH
            near_contact = g0 <= GPS_CONTACT_GAP_M
            strong_primary = p >= SINGLE_IMU_HIGH_PROB or c["g"] >= SINGLE_IMU_STRONG_G
            dual = self.partner_imu(other, event_t)
            dual_gate = dual and near_contact and either_moving and (closing_fast or g0 <= 0.0)
            single_gate = strong_primary and near_contact and either_moving and \
                self.affected(other, event_t) and closing_fast
            score = (2 * dual + 2 * near_contact + 2 * either_moving + (closing >= GPS_CLOSING_COLLISION_MIN_M)
                     + (max_rel >= GPS_RELATIVE_SPEED_COLLISION_MIN_KMH)
                     + (post_sep is not None and post_sep >= GPS_MIN_POST_SEPARATION_M)
                     + (p >= CRASH_CANDIDATE_HIGH_PROB) + 2 * single_gate)
            hard, score = bool(dual_gate or single_gate), int(score)
            ranked.append((-hard, -score, g0, other, event_t, hard and score >= GPS_PAIR_CONFIRMATION_SCORE, dual))
        if not ranked:
            return None
        ranked.sort(key=lambda r: r[:3])
        _, _, g0, other, event_t, confirmed, dual = ranked[0]
        return dict(partner=other, event_t=event_t, confirmed=confirmed, gap=g0, dual=dual)

    def speed_loss(self, name, t):
        tr = self.tr[name]
        idx = tr.between(t - 1.5, t + 1.5)
        tt, vv = tr.t[idx], tr.v[idx]
        loss = 0.0
        for a in range(len(idx)):
            b = np.searchsorted(tt, tt[a] + SINGLE_VEHICLE_LOSS_WINDOW_S, side="right")
            if b > a + 1:
                loss = max(loss, vv[a] - vv[a + 1:b].min())
        return loss

    def min_gap_to_others(self, name, t):
        ta = self.tr[name]
        best = None
        for other, tb in self.tr.items():
            if other == name or not self.affected(other, t):
                continue
            for i in ta.between(t - GPS_PAIR_TIME_TOLERANCE_S, t + GPS_PAIR_TIME_TOLERANCE_S):
                j = tb.near(ta.t[i], 0.10)
                if j is not None:
                    g = self.gap(name, i, other, j)
                    best = g if best is None else min(best, g)
        return best

    def single_vehicle(self, name, c):
        t = c["t"]
        e = self.ev[name]
        g = max([c["g"]] + e.g_force_peak[(e.t >= t) & (e.t <= t + 1.5)].tolist())
        if g < SINGLE_VEHICLE_G_MIN:
            return False
        last = self.last_confirmed.get(name)
        if last is not None and abs(t - last) < SINGLE_VEHICLE_AFTER_CRASH_S:
            g_crash = max([0.0] + e.g_force_peak[(e.t >= last - 1.0) & (e.t <= last + 1.5)].tolist())
            if g <= g_crash + 0.5:
                return False
        if self.speed_loss(name, t) < SINGLE_VEHICLE_SPEED_LOSS_KMH:
            return False
        tr = self.tr[name]
        if g < SINGLE_VEHICLE_FIRM_G:
            v = tr.v[tr.between(t - 1.0, t + SINGLE_VEHICLE_STOP_WINDOW_S)]
            if (v.min() if len(v) else 99.0) > SINGLE_VEHICLE_STOP_KMH:
                return False
        if self.contact_mode == "mutual_imu":     # no car felt the same shock nearby
            return not self.mutual_partners(name, t - self.mutual["peak_window_s"], t)[0]
        if self.contact_mode == "combined":       # ... and no standing car in footprint contact
            if self.mutual_partners(name, t - self.mutual["peak_window_s"], t)[0]:
                return False
            ta = self.tr[name]
            for other, tb in self.tr.items():
                if other == name or self.max_speed(other, t - GPS_APPROACH_LOOKBACK_S, t) > self.mutual["stopped_partner_kmh"]:
                    continue
                for i in ta.between(t - GPS_PAIR_TIME_TOLERANCE_S, t + GPS_PAIR_TIME_TOLERANCE_S):
                    j = tb.near(ta.t[i], 0.10)
                    if j is not None and self.gap(name, i, other, j) <= self.mutual["standing_max_gap_m"]:
                        return False
            return True
        gap = self.min_gap_to_others(name, t)
        return not (gap is not None and gap <= GPS_CONTACT_GAP_M)

    def stopped_contact_partner(self, name, c):
        """Gap path of the combined rule: the live footprint test may confirm a partner only if
        that partner was standing (<= stopped_partner_kmh over the 1.25 s before) - the CARLA car
        hit while held stopped, whose own IMU barely moves. A passing car can't use this path."""
        pair = self.find_partner(name, c)
        if pair is None or not pair["confirmed"] or pair["gap"] > self.mutual["standing_max_gap_m"]:
            return None
        et = pair["event_t"]
        if self.max_speed(pair["partner"], et - GPS_APPROACH_LOOKBACK_S, et) <= self.mutual["stopped_partner_kmh"]:
            return pair
        return None

    def find_partner_combined(self, name, c):
        return self.find_partner_mutual(name, c) or self.stopped_contact_partner(name, c)

    def find_partner_mutual(self, name, c):
        partners, ta = self.mutual_partners(name, c["t"] - self.mutual["peak_window_s"], c["t"])
        for other in partners:
            if max(self.max_speed(name, ta - GPS_APPROACH_LOOKBACK_S, ta),
                   self.max_speed(other, ta - GPS_APPROACH_LOOKBACK_S, ta)) >= GPS_EITHER_PRE_SPEED_MIN_KMH:
                return dict(partner=other, event_t=ta, confirmed=True, gap=None, dual=True)
        return None

    def run(self):
        cands = []
        for name, e in self.ev.items():
            if name not in self.tr:
                continue
            last_check = None
            for r in e.itertuples():
                sig = self.impact_signature(name, r)
                model = r.p >= CRASH_CANDIDATE_MIN_PROB and r.status in CANDIDATE_STATUSES and sig
                physical = sig and r.g_force_peak >= self.physical_trigger_g
                if (model or physical) and (last_check is None or r.t - last_check >= GPS_PAIR_EVENT_COOLDOWN_S):
                    cands.append(dict(vehicle=name, t=r.t, p=r.p, g=r.g_force_peak,
                                      physical=physical and not model, status=r.status))
                    last_check = r.t
        for c in sorted(cands, key=lambda c: c["t"]):
            name = c["vehicle"]
            last = self.last_confirmed.get(name)
            if last is not None and abs(c["t"] - last) < CRASH_CONFIRMATION_COOLDOWN_S:
                continue
            pair = {"mutual_imu": self.find_partner_mutual, "combined": self.find_partner_combined}.get(
                self.contact_mode, self.find_partner)(name, c)
            if pair is None or not pair["confirmed"]:
                if self.single_vehicle(name, c):
                    self.last_confirmed[name] = c["t"]
                    self.alerts.append(dict(vehicle=name, t=c["t"], kind="single-vehicle", partner=""))
                continue
            key = tuple(sorted((name, pair["partner"])))
            prev = self.pair_last.get(key)
            if prev is not None and abs(pair["event_t"] - prev) < PAIR_REPEAT_SUPPRESS_S:
                continue
            self.pair_last[key] = pair["event_t"]
            for a, b in ((name, pair["partner"]), (pair["partner"], name)):
                self.last_confirmed[a] = pair["event_t"]
                self.alerts.append(dict(vehicle=a, t=c["t"], kind="two-vehicle", partner=b))
        return pd.DataFrame(self.alerts, columns=["vehicle", "t", "kind", "partner"])


def replay(cfg, run, signals, mode, physical_trigger_g=IMU_PHYSICAL_TRIGGER_G, contact_mode="footprint"):
    """mode: as_run | no_model | physics_partner (no_model, and the partner's IMU evidence needs only
    the two physical shock channels - the old model's IMU_PARTNER_MIN_PROB = 0.20 gate is dropped;
    physical_trigger_g = the shock that queues a pair check without a model, live 3.5 g).
    Real per-car footprints are used when the run logged vehicle_footprints.csv (run_45 on)."""
    ev = evidence_as_run(cfg, run) if mode == "as_run" else evidence_recomputed(cfg, signals)
    return Replay(cfg, signals, ev, partner_min_prob=0.0 if mode == "physics_partner" else IMU_PARTNER_MIN_PROB,
                  physical_trigger_g=physical_trigger_g, footprints=load_footprints(cfg, run),
                  contact_mode=contact_mode).run()


def live_alerts(cfg, run):
    """crash_alerts.csv as it ran live (each run's own rule version) - reference only."""
    d = pd.read_csv(run_dir(cfg, run) / "crash_alerts.csv")
    if d.empty:
        return pd.DataFrame(columns=["vehicle", "t", "kind", "partner"])
    single = d.status.str.contains("SINGLE")
    return pd.DataFrame({"vehicle": d.vehicle_id, "t": d.timestamp_sim,
                         "kind": np.where(single, "single-vehicle", "two-vehicle"),
                         "partner": np.where(single, "", d.nearest_vehicle_id.fillna(""))})
