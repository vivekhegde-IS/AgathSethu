#!/usr/bin/env python3
"""
CARLA 0.9.16 - 3-junction multimodal live evidence pipeline with plate overlays.

V29 MANUAL DRIVING: vehicle A (the "ego") is driven by you with the keyboard in
a pygame window - no autopilot, no Traffic Manager, no route. Crash anywhere
into any vehicle. B-H drive on Traffic Manager autopilot (collision avoidance
on, lane changes allowed). A vehicle the ego hits is taken off autopilot and
held with full brake + hand brake. The junction cameras, IMU/GPS crash
detection, plate overlays, RFID and the live publisher are unchanged.
Controls: W/S or Up/Down throttle/brake, A/D or Left/Right steer,
Space hand brake, Q toggle reverse, ESC (or closing the window) quits.
The notes below describe the original scripted scenario (V22-V28).

V22 changes: fitted high-resolution borderless ANPR text and non-blocking J2/J3 post-crash B motion; secondary traffic C-H is controlled by CARLA Traffic Manager with fixed paths, collision avoidance, and lane-change disabled. A/B remain manual for the intended collision.
Plate geometry and projection remain free of per-frame CARLA bounding-box calls.

This version keeps the validated scenario/physics and focuses only on live evidence acquisition and delivery.

Goals
-----
1. A and B must physically collide at Junction 1 using normal CARLA vehicle physics.
2. A is stopped only after the collision is reported by sensor.other.collision.
3. B then follows a topology-validated route through Junction 2 and Junction 3,
   and continues beyond Junction 3.
4. C crosses J1 after the A/B incident clears.
5. D/E/F cross J2 sequentially.
6. G/H cross J3 sequentially.
7. Cameras use the exact road-relative placement from the user's working script and all three junction feeds are continuously acquired.
8. Each vehicle receives a fixed simulated Indian-style registration plate with a different state code,
   rendered as a camera-space overlay using the actor's projected 3D bounding box.
9. No hard-coded vehicle model IDs; only blueprints actually present in the
   connected CARLA server are used.
10. This module does not implement camera vehicle detection, tracking, trajectory generation, or ANPR inference; those are owned by other project members.
11. No Traffic Manager is used for A/B or the remaining vehicles. This prevents
   TM collision avoidance from fighting the intended collision and keeps all
   motion under this script's control.

The script validates the road topology before the scenario starts and prints
explicit route diagnostics. If a required topology chain cannot be found, the
script fails before the vehicles begin moving instead of running a broken scene.
"""

import math
import os
import random
import sys
import threading
import time

import threading
import queue
import cv2
import numpy as np
import faulthandler
import traceback
import csv
import json
import joblib
import netra_sensor_upgrades as NSU   # NETRA data collection (all features OFF unless env set)
import netra_plate_realism as PR      # realistic plates (OFF unless NETRA_PLATE_REAL=1)
import netra_real_traffic as RT       # S10 real-world traffic speeds (OFF unless NETRA_REAL_TRAFFIC=1)
from collections import deque

# CARLA API basis: CARLA 0.9.16 documentation.
# See: https://carla.readthedocs.io/en/0.9.16/tuto_G_bounding_boxes/
# and https://carla.readthedocs.io/en/0.9.16/core_sensors/

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "PythonAPI", "carla"))
import carla
from agents.navigation.global_route_planner import GlobalRoutePlanner

faulthandler.enable()

HOST = "127.0.0.1"
PORT = 2000
MAP_NAME = "Town10HD_Opt"
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug_frames")
DT = 0.05
FPS = 20.0
TIMEOUT = 180.0

# ---------------------------------------------------------------------------
# MANUAL DRIVING (V29)
# ---------------------------------------------------------------------------
# The car you drive. A keeps its plate overlay, IMU, GPS and RFID tag, so crash
# detection, ANPR and RFID observe it exactly like any other vehicle.
EGO_NAME = "A"
PYGAME_WINDOW_SIZE = (960, 540)    # chase-camera view + HUD; must have keyboard focus
CHASE_DISTANCE_M = 7.0             # spectator / chase camera: behind the ego ...
CHASE_HEIGHT_M = 3.0               # ... and above it
CHASE_PITCH_DEG = -12.0
CHASE_SMOOTHING = 0.25             # 0..1 per tick: how quickly the spectator catches up
# Background traffic (B-H) on Traffic Manager autopilot.
TM_SAFE_DISTANCE_M = 5.0           # distance to the leading vehicle
TM_SPEED_DIFFERENCE_PCT = 10.0     # drive 10% below the speed limit
# One synchronous step per real DT, so the car you drive moves at real speed.
# This only paces the loop; it does not change what the simulation does.
REAL_TIME_PACING = True
# Crashes are reported ONLY by the IMU/GPS detector (MultimodalEvidence), for
# every vehicle alike. The old A<->B physics shortcut (a collision sensor that
# sent a crash_alert for that one scripted pair) is removed. The ego's own
# collision sensor (below) never reports anything: it only holds the vehicle
# you hit in place.
# Holding the vehicle the ego hits (ego collision sensor; NEVER a crash-detection
# input). A contact counts only if |normal_impulse| reaches this (N*s): scrapes
# and light touches are ignored.
HIT_MIN_IMPULSE_NS = 500.0
# After a counted hit the vehicle leaves autopilot and COASTS (no throttle, no
# brake) so the impact plays out in the physics and in its IMU. The brake +
# hand brake hold engages only once it has slowed on its own ...
HIT_HOLD_BELOW_SPEED_KMH = 3.0
# ... but never earlier than this many ticks after the impact (0.5 s at 20 Hz:
# the IMU crash window is over) ...
HIT_MIN_SETTLE_TICKS = 10
# ... and at the latest after this many ticks (3 s) even if it is still rolling.
HIT_MAX_SETTLE_TICKS = 60
# Stuck-vehicle report: every STUCK_REPORT_EVERY_S simulated seconds, list the
# non-ego vehicles that have not moved for more than STUCK_AFTER_S.
STUCK_REPORT_EVERY_S = 10.0
STUCK_AFTER_S = 30.0
STUCK_SPEED_KMH = 0.5               # below this a vehicle counts as standing still

# ---------------------------------------------------------------------------
# MULTIMODAL LIVE EVIDENCE
# ---------------------------------------------------------------------------
# Sensor/model rates are independent of the 20 Hz CARLA world tick.
IMU_SAMPLING_RATE = 200
IMU_SENSOR_TICK = 0.005
GNSS_SENSOR_TICK = 0.05

# IMU startup stabilization. Raw samples are still logged, but model inference
# is disabled until the sensor has produced a stable stream. This prevents the
# large first-buffer transients seen in the previous recordings from becoming
# crash candidates.
IMU_WARMUP_SECONDS = 1.5

# Inference-only plausibility guard. Raw IMU is never modified or discarded
# from the evidence logs. Windows containing physically implausible transient
# spikes are rejected before ML inference.
IMU_MAX_PLAUSIBLE_G = 50.0
IMU_MAX_PLAUSIBLE_GYRO_DEG_S = 2000.0

# GPS collision-association configuration. GPS is supporting evidence, not
# ground truth. Pair confirmation requires proximity and relative motion.
# Final-validation association policy. IMU is the first gate; GPS is only corroboration.
# A vehicle pair is never confirmed from proximity alone.
GPS_PAIR_TIME_TOLERANCE_S = 0.60
GPS_APPROACH_LOOKBACK_S = 1.25
GPS_POST_IMPACT_LOOKAHEAD_S = 0.60
GPS_MIN_RELATIVE_SPEED_KMH = 12.0
GPS_MIN_APPROACH_CLOSING_M = 1.25
GPS_MIN_POST_SEPARATION_M = 0.75
GPS_MIN_PRE_EVENT_SPEED_KMH = 6.0
GPS_PAIR_CONFIRMATION_SCORE = 5
GPS_PAIR_EVENT_COOLDOWN_S = 1.5
CRASH_CANDIDATE_MIN_PROB = 0.35
CRASH_CANDIDATE_HIGH_PROB = 0.50
CRASH_CONFIRMATION_COOLDOWN_S = 3.0

# Refined multimodal collision fusion.
# A collision candidate must originate from IMU.  GPS then finds a physically
# compatible partner.  For normal-confidence candidates, the partner must
# also show crash-like IMU dynamics in the same short temporal neighborhood.
# This rejects the previous false B-F/D-F style associations where the
# "partner" was stationary and had no impact-like IMU evidence.
IMU_PARTNER_LOOKBACK_S = 0.75
IMU_PARTNER_LOOKAHEAD_S = 0.75
IMU_PARTNER_MIN_PROB = 0.0   # was 0.20 (old model). With the new crash model as trigger the
                             # partner needs only the physical shock channels - the setup
                             # measured in "crash detection model/RESULTS.md" (29/33, 2 FA).
# New Stage 1 crash model (crash detection model/), used as the rules' trigger in place of
# crash_detector_v2.pkl. Its probability feeds CRASH_CANDIDATE_MIN_PROB unchanged.
NEW_CRASH_MODEL_DIR = os.environ.get(
    "NETRA_CRASH_MODEL_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "crash detection model"))
NEW_CRASH_MODEL_FILE = os.path.join(NEW_CRASH_MODEL_DIR, "models", "stage1_clean.pkl")
# v1.4.1 (2026-10-19): as v1.4, but a car within SYNC_MAX_GAP_M at the shock no longer drops a
# single-vehicle alert (reported as "single-vehicle or unknown partner"; contact_fix/RESULTS_v14.md).
# v1.4 "sync" contact rule - FROZEN 2026-10-19 (contact_fix/RESULTS_v14.md). A pair confirmed by the
# footprint rule counts only if the partner is within SYNC_MAX_GAP_M of the candidate at the
# candidate's OWN crash shock (its largest |a| - gravity in [alert - SYNC_BACK_S, alert + 0.6 s];
# smallest gap within +-0.25 s). The single-vehicle check is blocked only by a car that close at
# that moment. Fixes a car near a wall / pole hit being named as the crash partner (run_46, run_48).
SYNC_BACK_S = 1.5
SYNC_MAX_GAP_M = 2.0
# v1.5 (2026-10-19): escape (leaving the scene) needs >= 8 m from the crash point while moving
# >= 5 km/h AND at least this long after the crash (tuned on runs 44-51; contact_fix/RESULTS_v14.md).
ESCAPE_MIN_DELAY_S = 5.0
# v1.6 (pairing round 2, contact_fix/RESULTS_v14.md): a crash already decided as single-vehicle is
# relabelled as a two-car crash when another car's own |a| - gravity peaks >= PAIR_V16_MIN_G within
# +-PAIR_V16_MAX_DT_S of this car's crash shock, with GPS centres <= PAIR_V16_MAX_DIST_M apart (within
# +-0.5 s) and either car moving before; the nearest such car is the partner. Never adds or drops an
# alert for this car; keeps partner naming working when GNSS error hides the footprint contact.
# v1.7 (2026-10-21, contact_fix/RESULTS_v14.md): the partner's shock may be as weak as 0.5 g if the
# two |a| - gravity curves match (Pearson >= PAIR_V17_MIN_CORR over the shock +- 0.3 s): the same
# impact seen by both IMUs at once. Without that guard a lower threshold added false pairs.
PAIR_V16_MIN_G = 0.5
PAIR_V16_MAX_DT_S = 0.15
PAIR_V16_MAX_DIST_M = 8.0
PAIR_V17_MIN_CORR = 0.5
# v1.8 (2026-10-21): a partner shock >= PAIR_V18_STRONG_G needs no curve match (as v1.6); the curve
# guard applies only to weaker shocks (0.5 g up to it). Blind run_60: v1.7 lost a 2.6 g partner
# whose curve correlation was 0.489.
PAIR_V18_STRONG_G = 1.5
IMU_IMPACT_G_MIN = 1.50
IMU_IMPACT_JERK_MIN = 1.00
IMU_IMPACT_ROTATIONAL_MIN = 10.0
IMU_IMPACT_SPEED_CHANGE_MIN_KMH = 5.0
GPS_PRIMARY_PRE_SPEED_MIN_KMH = 6.0
GPS_PARTNER_PRE_SPEED_MIN_KMH = 1.0
GPS_RELATIVE_SPEED_COLLISION_MIN_KMH = 8.0
GPS_CLOSING_COLLISION_MIN_M = 0.50
# A single-IMU fallback needs this model probability (or SINGLE_IMU_STRONG_G)
# plus footprint contact; ordinary proximity cannot satisfy it.
SINGLE_IMU_HIGH_PROB = 0.55
SINGLE_IMU_STRONG_G = 3.0          # single-IMU fallback shock (a gentle rear-end into a
                                   # stopped car: 3.3 g, P=0.55 - run_39 A-H)
PAIR_REPEAT_SUPPRESS_S = 6.0        # the SAME pair again this soon = the same crash (cars still
                                   # pushing; run_40 A-B alert 4.4 s after the first one)
PAIR_CHECK_MAX_WAIT_S = 6.0         # give up on a pending check this long after it (sim time)
SINGLE_VEHICLE_AFTER_CRASH_S = 5.0 # no single-vehicle alert this soon after the
                                   # same car's confirmed crash (its IMU peak lingers)

# Contact geometry. Pairs are judged by the GAP BETWEEN THE TWO FOOTPRINTS
# (GPS position + heading + each vehicle's own bounding box), not by centre
# distance: centre distance accepted cars side by side in adjacent lanes
# (centres ~3.2 m apart, bodies ~1.2 m apart) and rejected real rear-ends
# (centres 4.5-4.7 m apart, bodies touching).
GPS_PAIR_MAX_GAP_M = 1.5             # partner search radius, footprint to footprint
GPS_CONTACT_GAP_M = 0.30             # bodies this close = contact (real hits: 0.00 m;
                                     # near misses / side-by-side starts: 0.45-0.46 m)
GPS_EITHER_PRE_SPEED_MIN_KMH = 2.0   # at least ONE car moving before the event
                                     # (a rear-end into a stopped car is a crash)
# Closing speed: the relative velocity along the centre-to-centre line, positive
# when the cars approach, max over the last GPS_CLOSING_SPEED_WINDOW_S before
# contact. A car passing in the next lane has ~0 closing speed.
GPS_CLOSING_SPEED_MIN_KMH = 3.0
GPS_CLOSING_SPEED_WINDOW_S = 0.5
# Single-vehicle crash (wall, pole, ...): a strong IMU spike plus a big speed
# loss, with no other car in footprint contact.
SINGLE_VEHICLE_G_MIN = 3.5          # was 5.0; run_40 F hit a pole at 55 km/h and its IMU
                                   # window peak was only 3.98 g
SINGLE_VEHICLE_SPEED_LOSS_KMH = 15.0
SINGLE_VEHICLE_FIRM_G = 5.0          # below this shock the car must also come (almost) to
SINGLE_VEHICLE_STOP_KMH = 5.0        # a stop within SINGLE_VEHICLE_STOP_WINDOW_S - a fast turn
SINGLE_VEHICLE_STOP_WINDOW_S = 2.5   # also gives ~4 g and a 20+ km/h loss (run_41 t=618.6)
SINGLE_VEHICLE_LOSS_WINDOW_S = 1.0
# A strong physical shock queues a pair check even when the model probability
# stays below CRASH_CANDIDATE_MIN_PROB (real side-swipes scored only 0.26-0.33).
IMU_PHYSICAL_TRIGGER_G = 3.5        # was 4.0; = SINGLE_VEHICLE_G_MIN so such a shock is
                                   # always queued for the pair / single-vehicle check
DEFAULT_FOOTPRINT = (2.3, 1.0, 0.0, 0.0)   # half length, half width, centre offset x, y (m)


def footprint_corners(gps, footprint):
    """World-frame corners of a vehicle footprint from a GPS sample (x, y, heading_deg)."""
    ex, ey, cx, cy = footprint
    h = math.radians(float(gps["heading_deg"]))
    c, s = math.cos(h), math.sin(h)
    ox = gps["x"] + cx * c - cy * s
    oy = gps["y"] + cx * s + cy * c
    return [(ox + dx * c - dy * s, oy + dx * s + dy * c)
            for dx, dy in ((ex, ey), (ex, -ey), (-ex, -ey), (-ex, ey))]


def footprint_gap_m(a_gps, a_footprint, b_gps, b_footprint):
    """Shortest distance between two vehicle footprints (0.0 when they overlap)."""
    pa = footprint_corners(a_gps, a_footprint)
    pb = footprint_corners(b_gps, b_footprint)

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

    return min(
        point_segment(px, py, *poly[i], *poly[(i + 1) % 4])
        for pts, poly in ((pa, pb), (pb, pa))
        for px, py in pts
        for i in range(4)
    )


# Simulated RFID readers at the three monitored junctions.
# These three constants drive the LEGACY per-read stream and are kept so that
# RFID_REALISTIC_MODE=0 reproduces the previous behaviour exactly.
RFID_READ_RADIUS_M = 18.0
RFID_MIN_READ_INTERVAL_S = 0.25
RFID_READ_PROBABILITY = 0.98

# ---------------------------------------------------------------------------
# REALISTIC RFID MODE (default ON)
# ---------------------------------------------------------------------------
#   RFID_REALISTIC_MODE=1  -> v2 tag reports from rfid_reader_model.py (put that
#                             file next to this script). A reader sees TAGS:
#                             EPC, RSSI, seen count and the event-time window
#                             only; ground truth goes to rfid_ground_truth.csv.
#   RFID_REALISTIC_MODE=0  -> legacy per-read rfid_reading (unchanged)
#
# Reader positions are the CARLA junction bounding-box centres (exactly where
# the legacy reader sat). Nothing else changes: physics, routes, driving,
# IMU/GPS, cameras, overlays and the crash-alert channel are untouched.
RFID_REALISTIC_MODE = os.environ.get(
    "RFID_REALISTIC_MODE", "1"
).strip().lower() not in {"0", "false", "no", "off"}

if RFID_REALISTIC_MODE:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from rfid_reader_model import (  # noqa: E402
        GROUND_TRUTH_FIELDS,
        RFID_GROUND_TRUTH_CSV,
        RFID_REPORTS_CSV,
        CsvSink,
        RfidConfig,
        RfidReaderModel,
    )

# Live backend:
# Set this to your Member-3 FastAPI WebSocket endpoint when ready.
# Example:
#   ws://127.0.0.1:8000/ws/evidence
LIVE_WS_URL = os.environ.get(
    "CARLA_EVIDENCE_WS",
    f"ws://{os.environ.get('NETRA_TEAM_HOST', '127.0.0.1')}:8001/ws/carla/cameras",
).strip()
LIVE_JPEG_QUALITY = 82
LIVE_WS_QUEUE_MAX = 80

# AGHAT SETHU app mode (run_netra_app.ps1 sets NETRA_LIVE_FORMAT=aghat): camera frames ONLY, in the
# app's JSON shape, authenticated with "Authorization: Bearer <CARLA_SHARED_SECRET>" (read from the
# environment, never printed). The app sends no acknowledgements, so no evidence and no crash alerts
# are sent in this mode. Unset = the Member-3 backend format and behaviour, unchanged.
LIVE_APP_FORMAT = os.environ.get("NETRA_LIVE_FORMAT", "").strip().lower() == "aghat"
LIVE_APP_RETRY_MIN_S = 1.0     # reconnect backoff: 1, 2, 4 ... capped at 30 s
LIVE_APP_RETRY_MAX_S = 30.0
LIVE_APP_STATS_S = 30.0        # print frames sent per camera this often

# Crash alert delivery. Alerts travel on their OWN WebSocket connection and
# thread, so they never wait behind 1280x720 camera frames and never share a
# drop-oldest queue with high-rate IMU/GPS evidence. Each alert is resent
# until the backend replies {"type": "crash_alert_ack"} for its alert_id.
ALERT_ACK_TIMEOUT_S = 2.0
ALERT_RETRY_MIN_S = 0.25
ALERT_RETRY_MAX_S = 5.0
# How long close() keeps retrying undelivered alerts before giving up.
ALERT_CLOSE_GRACE_S = 15.0

# Live streaming bandwidth tuning.
#
# ANPR PRESERVATION: the number-plate detection model runs on the SAME
# frames that are streamed live (draw_all_number_plates output). Plates are
# ~1.2 m wide seen from 25-35 m at 65 deg FOV -> only ~70-85 px of plate width
# at native 1280. Any downscale directly shrinks the glyphs the ANPR model
# must read, and low JPEG quality adds blocking artifacts on small text.
# Therefore the live stream is NOT downscaled (native 1280x720) and JPEG
# quality stays high; smoothness is bought with framerate instead.
#
# The saved MP4s are always FULL-resolution and were never touched.
LIVE_STREAM_TARGET_WIDTH = 0        # 0 = keep native 1280x720 (no resize)
LIVE_STREAM_JPEG_QUALITY = 75       # high enough for small plate glyphs
LIVE_STREAM_MIN_INTERVAL_S = 0.20   # 5 FPS/cam, 15 FPS total ~= 1.6 MB/s (13 Mbps)
# Over a slow link (Tailscale DERP relay, ~2.3 Mbit/s) run_netra.ps1 -Stream lowers these;
# unset = the values above.
LIVE_STREAM_TARGET_WIDTH = int(os.environ.get("NETRA_LIVE_JPEG_WIDTH", LIVE_STREAM_TARGET_WIDTH))
LIVE_STREAM_JPEG_QUALITY = int(os.environ.get("NETRA_LIVE_JPEG_QUALITY", LIVE_STREAM_JPEG_QUALITY))
LIVE_STREAM_MIN_INTERVAL_S = float(os.environ.get("NETRA_LIVE_JPEG_INTERVAL_S", LIVE_STREAM_MIN_INTERVAL_S))


# Files are written continuously so every sensor observation can be verified.
MULTIMODAL_OUT_DIR = os.path.join(OUT_DIR, "multimodal_evidence")

# User-validated camera geometry.
CAMERA_HEIGHT = 5.0
CAMERA_DISTANCE = 25.0
LATERAL_OFFSET = {1: 6.0, 2: 6.0, 3: -8.0}
CAMERA_FOV = 65.0

# ACTUAL CAMERA OFFSETS:
# J1 previous 39 m back, moved 4 m forward = 35 m back.
# J3 previous 10 m right, moved 2 m left = 8 m right from original.
# These move ONLY the cameras; junctions, vehicles, routes, and physics
# remain unchanged.
J1_CAMERA_BACK_OFFSET_M = 10.0

# ANPR plate tuning: moderate physical enlargement, not a screen-sized label.
# ---------------------------------------------------------------------------
# Visible/ANPR plate tuning
# ---------------------------------------------------------------------------
# The plate is intentionally enlarged relative to a physically exact
# registration plate so that it remains readable in the 1280x720 camera
# images at the existing ~25 m camera distance.
#
# This changes ONLY the visual overlay. It does NOT change the CARLA vehicle,
# collision, route, junction, or physics model.
# V28 ANPR legibility tuning (measured with the Member-3 backend ANPR on real
# J01 frames, 8 plates x 4 frames each):
#   old overlay (0.95 x 0.24 m, heavy contiguous text)      :  5/32 correct
#   new text renderer, same plate size                      : 17/32 correct
#   new text renderer + 1.20 x 0.30 m plate (this version)  : 32/32 correct
# The plate is still capped at 62% of the vehicle width (make_3d_plate_candidates).
ANPR_PLATE_CANVAS_HEIGHT = 600
ANPR_PLATE_CANVAS_WIDTH = 2400
ANPR_PLATE_BORDER = 0
ANPR_PLATE_WIDTH_M = 1.20
ANPR_PLATE_HEIGHT_M = 0.30
PLATE_RAIN = 0.0
PLATE_OCCLUSION = PR.ENABLED and os.environ.get("NETRA_PLATE_OCCLUSION", "0") == "1"        # weather precipitation / 100, set after apply_weather (realistic plates)
ANPR_TEXT_WIDTH_FRACTION = 0.90
ANPR_TEXT_HEIGHT_FRACTION = 0.78
ANPR_TEXT_RENDER_SCALE = 4.0
# Glyph stroke width as a fraction of the glyph height. The old fixed heavy
# stroke filled the counters of 0/8/A/B and merged neighbouring glyphs after
# the plate was warped down to ~70 px ("KA01AT4521" was read "RACAT4521").
ANPR_TEXT_STROKE_FRACTION = 0.11
# Gap between the four registration groups ("KA 01 AT 4521"), as a fraction
# of the glyph height. Lets the OCR separate the district digits.
ANPR_TEXT_GROUP_GAP = 0.35

# Minimum projected footprint at which an overlay is rendered.  Keeping this
# threshold modest prevents tiny, distorted plates from being pasted into
# distant pixels while allowing useful ANPR-sized plates to remain visible.
ANPR_MIN_PLATE_PIXEL_WIDTH = 18.0
ANPR_MIN_PLATE_PIXEL_HEIGHT = 6.0

JUNCTIONS = {
    1: {"id": 189, "location": carla.Location(x=-28.7, y=28.1, z=0.0)},
    2: {"id": 895, "location": carla.Location(x=-41.6, y=82.6, z=0.0)},
    3: {"id": 468, "location": carla.Location(x=-71.3, y=132.3, z=0.0)},
}

VEHICLE_IDS = tuple("ABCDEFGH")

# Fixed simulated registration numbers. These are visual overlays for the
# project demonstration; they are not intended to represent real vehicles.
# Diverse simulated Indian registration marks. State/RTO/series/number are
# intentionally synthetic for the simulation; they are not assigned to real vehicles.
# State codes follow official MoRTH registration-mark conventions.
PLATE_NUMBERS = {
    "A": "KA 01 AT 4521",  # Karnataka
    "B": "MH 12 BR 7814",  # Maharashtra
    "C": "TN 09 CK 2365",  # Tamil Nadu
    "D": "KL 07 DL 9182",  # Kerala
    "E": "DL 03 EN 6047",  # Delhi
    "F": "GJ 05 FP 3419",  # Gujarat
    "G": "AP 16 GQ 8273",  # Andhra Pradesh
    "H": "TG 08 HR 5196",  # Telangana (TG; changed from TS in 2024)
}






PLATE_STATE_NAMES = {
    "A": "KARNATAKA",
    "B": "MAHARASHTRA",
    "C": "TAMIL NADU",
    "D": "KERALA",
    "E": "DELHI",
    "F": "GUJARAT",
    "G": "ANDHRA PRADESH",
    "H": "TELANGANA",
}

PREFERRED_VEHICLE_KEYWORDS = (
    "tesla", "audi", "bmw", "chevrolet", "mercedes", "lincoln",
    "volkswagen", "nissan", "ford", "jeep", "mini", "seat",
)
EXCLUDED_VEHICLE_KEYWORDS = (
    "truck", "bus", "van", "ambulance", "firetruck", "police",
    "motorcycle", "bike", "quad", "cybertruck",
)


def hdist(a, b):
    return math.hypot(a.x - b.x, a.y - b.y)


def speed_mps(vehicle):
    v = vehicle.get_velocity()
    return math.sqrt(v.x * v.x + v.y * v.y + v.z * v.z)


def speed_kmh(vehicle):
    return speed_mps(vehicle) * 3.6


def wrap_angle(deg):
    return (deg + 180.0) % 360.0 - 180.0


def waypoint_key(wp):
    return (wp.road_id, wp.section_id, wp.lane_id, round(wp.s, 1))


def unique_locations(points, min_distance=0.8):
    result = []
    for p in points:
        if not result or hdist(result[-1].location, p.location) > min_distance:
            result.append(p)
    return result


# ---------------------------------------------------------------------------
# Camera
# ---------------------------------------------------------------------------

def camera_transform(world, junction_num, junction_location):
    """Exact camera placement from the user's validated camera script."""
    waypoint = world.get_map().get_waypoint(junction_location, project_to_road=True)
    if waypoint is None:
        road_center = junction_location
        forward = carla.Vector3D(x=1.0, y=0.0, z=0.0)
        right = carla.Vector3D(x=0.0, y=1.0, z=0.0)
    else:
        road_center = waypoint.transform.location
        forward = waypoint.transform.get_forward_vector()
        right = waypoint.transform.get_right_vector()

    lateral = LATERAL_OFFSET[junction_num]

    # Physical camera placement:
    # J1 = 25 m + 10 m = 35 m back.
    # J2 = unchanged at 25 m.
    # J3 uses the configured -8 m right-vector lateral offset.
    # The road/junction geometry itself is untouched.
    back_distance = CAMERA_DISTANCE
    if junction_num == 1:
        back_distance += J1_CAMERA_BACK_OFFSET_M

    camera_x = road_center.x - forward.x * back_distance - right.x * lateral
    camera_y = road_center.y - forward.y * back_distance - right.y * lateral
    yaw = math.degrees(math.atan2(forward.y, forward.x))
    return carla.Transform(
        carla.Location(x=camera_x, y=camera_y, z=CAMERA_HEIGHT),
        carla.Rotation(pitch=-15.0, yaw=yaw, roll=0.0),
    )


# ---------------------------------------------------------------------------
# Number-plate overlays
# ---------------------------------------------------------------------------

def rotation_matrix_from_values(pitch_deg, yaw_deg, roll_deg):
    """Pure-Python/NumPy equivalent of CARLA/Unreal transform rotation."""
    p = math.radians(pitch_deg)
    y = math.radians(yaw_deg)
    r = math.radians(roll_deg)
    c_y, s_y = math.cos(y), math.sin(y)
    c_p, s_p = math.cos(p), math.sin(p)
    c_r, s_r = math.cos(r), math.sin(r)
    return np.array([
        [c_y * c_p, c_y * s_p * s_r - s_y * c_r, -c_y * s_p * c_r - s_y * s_r],
        [s_y * c_p, s_y * s_p * s_r + c_y * c_r, -s_y * s_p * c_r + c_y * s_r],
        [s_p,        -c_p * s_r,                       c_p * c_r],
    ], dtype=np.float64)


def rigid_matrix(location_xyz, rotation_pyr):
    """Build a 4x4 local->world rigid transform without calling libcarla."""
    m = np.eye(4, dtype=np.float64)
    m[:3, :3] = rotation_matrix_from_values(*rotation_pyr)
    m[:3, 3] = np.asarray(location_xyz, dtype=np.float64)
    return m


def inverse_rigid_matrix(m):
    """Inverse for a rigid transform."""
    r = m[:3, :3]
    t = m[:3, 3]
    inv = np.eye(4, dtype=np.float64)
    rt = r.T
    inv[:3, :3] = rt
    inv[:3, 3] = -rt.dot(t)
    return inv


def build_camera_model(camera_transform, width=1280, height=720, fov=65.0):
    """Precompute fixed camera matrices once; no CARLA calls are needed per frame."""
    focal = width / (2.0 * math.tan(math.radians(fov) / 2.0))
    K = np.array([
        [focal, 0.0, width / 2.0],
        [0.0, focal, height / 2.0],
        [0.0, 0.0, 1.0],
    ], dtype=np.float64)
    t = camera_transform
    M = rigid_matrix(
        (t.location.x, t.location.y, t.location.z),
        (t.rotation.pitch, t.rotation.yaw, t.rotation.roll),
    )
    return {"K": K, "world_to_camera": inverse_rigid_matrix(M), "width": width, "height": height}


def cache_vehicle_bbox_geometry(vehicle):
    """Read bbox scalars ONCE at spawn time, then never query vehicle.bounding_box again."""
    bb = vehicle.bounding_box
    center = (float(bb.location.x), float(bb.location.y), float(bb.location.z))
    extent = (float(bb.extent.x), float(bb.extent.y), float(bb.extent.z))
    rotation = (float(bb.rotation.pitch), float(bb.rotation.yaw), float(bb.rotation.roll))

    # 8 bbox corners in bbox-local coordinates.
    corners = []
    for sx in (-1.0, 1.0):
        for sy in (-1.0, 1.0):
            for sz in (-1.0, 1.0):
                corners.append([sx * extent[0], sy * extent[1], sz * extent[2], 1.0])
    local_bbox_transform = rigid_matrix(center, rotation)
    local_corners = np.asarray(corners, dtype=np.float64).T
    return {
        "local_vertices": local_bbox_transform.dot(local_corners),
        "center": center,
        "extent": extent,
    }


def transform_tuple(transform):
    """Copy a CARLA transform into plain Python scalars."""
    return (
        float(transform.location.x),
        float(transform.location.y),
        float(transform.location.z),
        float(transform.rotation.pitch),
        float(transform.rotation.yaw),
        float(transform.rotation.roll),
    )


def project_world_xyz(world_xyz, camera_model):
    """Project a plain XYZ world point using precomputed matrices."""
    x, y, z = world_xyz
    world_h = np.array([x, y, z, 1.0], dtype=np.float64)
    cam = camera_model["world_to_camera"].dot(world_h)

    # CARLA/Unreal camera coordinates -> standard camera coordinates.
    point = np.array([cam[1], -cam[2], cam[0]], dtype=np.float64)
    depth = float(point[2])
    if depth <= 0.10:
        return None
    img = camera_model["K"].dot(point)
    px = float(img[0] / depth)
    py = float(img[1] / depth)
    if not (math.isfinite(px) and math.isfinite(py)):
        return None
    return px, py, depth


def vehicle_image_bbox_from_snapshot(transform_values, bbox_geometry, camera_model):
    """Pure NumPy 3-D bbox projection; does not call any CARLA bbox API."""
    x, y, z, pitch, yaw, roll = transform_values
    actor_m = rigid_matrix((x, y, z), (pitch, yaw, roll))
    world_vertices = actor_m.dot(bbox_geometry["local_vertices"])

    projected = []
    for i in range(world_vertices.shape[1]):
        p = project_world_xyz(world_vertices[:3, i], camera_model)
        if p is not None:
            projected.append(p)

    if len(projected) < 2:
        return None

    width = camera_model["width"]
    height = camera_model["height"]
    xs = [p[0] for p in projected]
    ys = [p[1] for p in projected]
    min_x = max(0, int(math.floor(min(xs))))
    max_x = min(width - 1, int(math.ceil(max(xs))))
    min_y = max(0, int(math.floor(min(ys))))
    max_y = min(height - 1, int(math.ceil(max(ys))))

    if max_x < 0 or min_x >= width or max_y < 0 or min_y >= height:
        return None
    if max_x - min_x < 8 or max_y - min_y < 8:
        return None
    return min_x, min_y, max_x, max_y


def visible_vehicle_boxes(camera_model, transform_states, bbox_geometries):
    """Projected image box of every vehicle in view of one camera.

    Sent as the OPTIONAL camera_frame "vehicles" field so the backend can tell
    which plate detection sits on which vehicle (association metadata only -
    the plate text still comes from the backend's OCR on the pixels). Uses the
    same cached bbox geometry and camera matrices as the plate overlay;
    nothing is drawn and no camera, overlay or vehicle setting changes.
    """
    boxes = []
    for name, transform_values in transform_states.items():
        geometry = bbox_geometries.get(name)
        if geometry is None:
            continue
        bbox = vehicle_image_bbox_from_snapshot(transform_values, geometry, camera_model)
        if bbox is None:
            continue
        centre = project_world_xyz(transform_values[:3], camera_model)
        boxes.append({
            "vehicle_id": name,
            "bbox": [int(v) for v in bbox],
            "depth_m": round(float(centre[2]), 2) if centre is not None else None,
        })
    return boxes


def project_local_points(actor_transform_values, local_points, camera_model):
    """Project vehicle-local 3-D points using cached actor transform values."""
    x, y, z, pitch, yaw, roll = actor_transform_values
    actor_m = rigid_matrix((x, y, z), (pitch, yaw, roll))
    local_h = np.asarray(local_points, dtype=np.float64)
    if local_h.ndim == 1:
        local_h = local_h.reshape(1, -1)
    world_h = actor_m.dot(local_h.T)
    projected = []
    for i in range(world_h.shape[1]):
        p = project_world_xyz(world_h[:3, i], camera_model)
        if p is None:
            return None
        projected.append(p)
    return projected


def polygon_area(points):
    """Absolute area of a 2-D polygon."""
    if len(points) < 3:
        return 0.0
    area = 0.0
    for i in range(len(points)):
        x1, y1 = points[i][:2]
        x2, y2 = points[(i + 1) % len(points)][:2]
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


def make_3d_plate_candidates(bbox_geometry):
    """Create enlarged front/rear plate planes in vehicle-local space.

    CARLA BoundingBox geometry is read once at spawn time. The plate is then
    projected from cached vehicle-local coordinates into the camera image.
    This follows the CARLA 0.9.16 actor/bounding-box coordinate model while
    keeping the expensive geometry lookup out of the per-frame path.
    """
    local_vertices = bbox_geometry["local_vertices"][:3, :]
    x_min, x_max = float(local_vertices[0].min()), float(local_vertices[0].max())
    y_min, y_max = float(local_vertices[1].min()), float(local_vertices[1].max())
    z_min, z_max = float(local_vertices[2].min()), float(local_vertices[2].max())

    vehicle_width = max(0.8, y_max - y_min)

    # Enlarged visual plate. It is capped relative to vehicle width so it
    # remains attached to the vehicle instead of becoming a screen label.
    plate_w_m, plate_h_m = PR.plate_size_m(ANPR_PLATE_WIDTH_M, ANPR_PLATE_HEIGHT_M)
    plate_width = min(plate_w_m, vehicle_width * 0.62)
    plate_height = min(
        plate_h_m,
        plate_width * (plate_h_m / plate_w_m),
    )

    # Place the plate on the lower front/rear body area.
    plate_z = z_min + (z_max - z_min) * 0.34
    plate_y = (y_min + y_max) * 0.5

    half_w = plate_width * 0.5
    half_h = plate_height * 0.5

    # Small outward offset prevents the overlay from being buried inside the
    # cached bounding-box surface.
    inset = max(0.012, min(0.035, 0.012 * max(1.0, x_max - x_min)))

    def plane(x_value):
        return [
            [x_value, plate_y - half_w, plate_z - half_h, 1.0],
            [x_value, plate_y + half_w, plate_z - half_h, 1.0],
            [x_value, plate_y + half_w, plate_z + half_h, 1.0],
            [x_value, plate_y - half_w, plate_z + half_h, 1.0],
        ]

    return {
        "front": np.asarray(plane(x_max + inset), dtype=np.float64),
        "rear": np.asarray(plane(x_min - inset), dtype=np.float64),
        "width_m": plate_width,
        "height_m": plate_height,
    }


def _order_quad_points(points):
    """Return image-space quadrilateral corners as TL, TR, BR, BL."""
    pts = np.asarray(points, dtype=np.float32)
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).reshape(-1)

    ordered = np.zeros((4, 2), dtype=np.float32)
    ordered[0] = pts[np.argmin(s)]
    ordered[2] = pts[np.argmax(s)]
    ordered[1] = pts[np.argmin(d)]
    ordered[3] = pts[np.argmax(d)]
    return ordered


# Plate glyph font. OpenCV's Hershey fonts draw the digit zero with a slash
# (a "slashed zero"); at junction-camera size that zero reads as 8 (DL 03 ->
# DL 83). The plate text is therefore rendered from a TrueType font with a
# plain oval zero. First available entry wins; (file, variation name).
PLATE_FONT_CANDIDATES = (
    ('ARIALNB.TTF', None),
    ('arialbd.ttf', None),
    ('bahnschrift.ttf', 'Bold SemiCondensed'),
    ('DejaVuSans-Bold.ttf', None),
)
PLATE_FONT_RENDER_PX = 400          # glyph raster size before fitting/warping


def _load_plate_font():
    """(PIL font, name) of the first available plate font, or (None, reason)."""
    try:
        from PIL import ImageFont
    except Exception as exc:
        return None, f"Pillow not available ({type(exc).__name__})"
    font_dirs = [
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Windows", "Fonts"),
        "/usr/share/fonts/truetype/dejavu",
    ]
    for name, variation in PLATE_FONT_CANDIDATES:
        for path in [name] + [os.path.join(folder, name) for folder in font_dirs]:
            try:
                font = ImageFont.truetype(path, PLATE_FONT_RENDER_PX)
            except Exception:
                continue
            if variation:
                try:
                    font.set_variation_by_name(variation)
                except Exception:
                    break               # bold cut unavailable: try the next font
            return font, name + (f" [{variation}]" if variation else "")
    return None, "no TrueType plate font found"


PLATE_FONT, PLATE_FONT_NAME = _load_plate_font()


def _glyph_mask(group, thickness):
    """White-on-black glyph mask of one registration group, cropped to ink.

    TrueType (plain zero) when a plate font loaded; the old Hershey stroke
    font otherwise (slashed zero - a warning is printed at startup)."""
    if PLATE_FONT is not None:
        from PIL import Image, ImageDraw

        left, top, right, bottom = PLATE_FONT.getbbox(group)
        image = Image.new("L", (right - left + 8, bottom - top + 8), 0)
        ImageDraw.Draw(image).text((4 - left, 4 - top), group, fill=255, font=PLATE_FONT)
        mask = np.asarray(image, dtype=np.uint8)
    else:
        font = cv2.FONT_HERSHEY_DUPLEX
        (gw, gh), baseline = cv2.getTextSize(group, font, 10.0, thickness)
        pad = 2 * thickness
        mask = np.zeros((gh + baseline + 2 * pad, gw + 2 * pad), dtype=np.uint8)
        cv2.putText(mask, group, (pad, gh + pad), font, 10.0, 255, thickness, cv2.LINE_AA)
    ys, xs = np.where(mask > 8)
    if len(xs) == 0:
        return None
    return mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]


def _render_fitted_plate_text(text, canvas_w, canvas_h):
    """Render the registration mark as black glyphs on a white plate face.

    Tuned for ANPR at the real projected plate size (~60-90 px wide):

    * the four groups ("KA 01 AT 4521") are separated by a gap, so the OCR
      can tell the district digits from the state code and the series;
    * the stroke is proportional to the glyph height (ANPR_TEXT_STROKE_FRACTION)
      instead of a fixed heavy stroke - a heavy stroke fills the counters of
      0/8/A/B and merges neighbouring glyphs once the plate is warped down;
    * glyphs keep their natural proportions as far as the plate width allows
      (only the minimum horizontal compression needed is applied).
    """
    font = cv2.FONT_HERSHEY_DUPLEX
    target_w = int(round(canvas_w * ANPR_TEXT_WIDTH_FRACTION))
    target_h = int(round(canvas_h * ANPR_TEXT_HEIGHT_FRACTION))

    groups = text.split() or [text]
    ref_scale = 10.0
    (_, ref_h), _ = cv2.getTextSize("0", font, ref_scale, 1)
    thickness = max(2, int(round(ref_h * ANPR_TEXT_STROKE_FRACTION)))

    masks = []
    for group in groups:
        mask = _glyph_mask(group, thickness)
        if mask is not None:
            masks.append(mask)
    if not masks:
        return None

    glyph_h = max(m.shape[0] for m in masks)
    gap = int(round(glyph_h * ANPR_TEXT_GROUP_GAP))
    strip_w = sum(m.shape[1] for m in masks) + gap * (len(masks) - 1)
    strip = np.zeros((glyph_h, strip_w), dtype=np.uint8)
    x = 0
    for mask in masks:
        h, w = mask.shape
        strip[glyph_h - h:, x:x + w] = mask      # baseline aligned
        x += w + gap

    out_h = target_h
    out_w = min(target_w, int(round(strip_w * out_h / float(glyph_h))))
    fitted = cv2.resize(strip, (max(1, out_w), max(1, out_h)),
                        interpolation=cv2.INTER_AREA)

    text_layer = np.full((canvas_h, canvas_w, 3), 250, dtype=np.uint8)
    x0 = max(0, (canvas_w - out_w) // 2)
    y0 = max(0, (canvas_h - out_h) // 2)
    alpha = (fitted.astype(np.float32) / 255.0)[..., None]
    roi = text_layer[y0:y0 + out_h, x0:x0 + out_w].astype(np.float32)
    text_layer[y0:y0 + out_h, x0:x0 + out_w] = (roi * (1.0 - alpha)).astype(np.uint8)
    return text_layer


def draw_projected_plate(frame, projected, plate_text, instance_ids=None, actor_id=None):
    """Render a high-contrast, enlarged perspective plate for human/ANPR visibility."""
    if projected is None or len(projected) != 4:
        return 0.0

    quad = _order_quad_points([[p[0], p[1]] for p in projected])
    if np.any(~np.isfinite(quad)):
        return 0.0

    area = polygon_area([(float(x), float(y)) for x, y in quad])
    if area < 12.0:
        return area

    h, w = frame.shape[:2]

    min_x, max_x = float(quad[:, 0].min()), float(quad[:, 0].max())
    min_y, max_y = float(quad[:, 1].min()), float(quad[:, 1].max())
    pixel_w = max_x - min_x
    pixel_h = max_y - min_y

    if pixel_w < ANPR_MIN_PLATE_PIXEL_WIDTH:
        return area
    if pixel_h < ANPR_MIN_PLATE_PIXEL_HEIGHT:
        return area

    if max_x < 0 or min_x >= w or max_y < 0 or min_y >= h:
        return area

    # Large source canvas preserves character edges after perspective warp.
    canvas_w = 3200
    plate_w_m, plate_h_m = PR.plate_size_m(ANPR_PLATE_WIDTH_M, ANPR_PLATE_HEIGHT_M)
    canvas_h = int(round(canvas_w * plate_h_m / plate_w_m))
    plate = np.full((canvas_h, canvas_w, 3), 250, dtype=np.uint8)

    # Strong black border.
    border = max(12, int(round(canvas_h * 0.045)))
    cv2.rectangle(
        plate,
        (border, border),
        (canvas_w - border - 1, canvas_h - border - 1),
        (8, 8, 8),
        border,
        cv2.LINE_AA,
    )

    # Render the registration groups with a gap between them ("KA 01 AT
    # 4521"); contiguous text merged the district digits into the state code.
    rendered_text = " ".join(plate_text.upper().split())

    # The fitted text now deliberately occupies most of the plate face instead
    # of being limited to a short, thin line of glyphs.
    fitted_plate = _render_fitted_plate_text(
        rendered_text,
        canvas_w,
        canvas_h,
    )
    if fitted_plate is None:
        return area

    plate = fitted_plate

    # Restore the strong plate border after fitting the text layer.
    # The border is deliberately kept outside the glyph region.
    border = max(12, int(round(canvas_h * 0.045)))
    cv2.rectangle(
        plate,
        (border, border),
        (canvas_w - border - 1, canvas_h - border - 1),
        (8, 8, 8),
        border,
        cv2.LINE_AA,
    )

    # Add a subtle inner whitespace margin around the glyphs without changing
    # the black/white visual contrast used by ANPR.
    src_quad = np.array(
        [
            [0.0, 0.0],
            [canvas_w - 1.0, 0.0],
            [canvas_w - 1.0, canvas_h - 1.0],
            [0.0, canvas_h - 1.0],
        ],
        dtype=np.float32,
    )

    H = cv2.getPerspectiveTransform(src_quad, quad.astype(np.float32))

    warped = cv2.warpPerspective(
        plate,
        H,
        (w, h),
        flags=cv2.INTER_AREA,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(0, 0, 0),
    )

    mask_src = np.full((canvas_h, canvas_w), 255, dtype=np.uint8)
    mask = cv2.warpPerspective(
        mask_src,
        H,
        (w, h),
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )

    if PR.ENABLED:
        # Re-light / blur / noise the plate to match the scene (S9). Done on a
        # crop around the plate: the result is the same (warped is 0 outside the
        # plate) at a fraction of the cost of the full 1280x720 frame.
        pad = int(2 * pixel_h + 12)
        x0, x1 = max(0, int(min_x) - pad), min(w, int(max_x) + pad + 1)
        y0, y1 = max(0, int(min_y) - pad), min(h, int(max_y) + pad + 1)
        warped[y0:y1, x0:x1] = PR.match_scene(
            frame[y0:y1, x0:x1], warped[y0:y1, x0:x1], mask[y0:y1, x0:x1], rain=PLATE_RAIN)
    # With NETRA_PLATE_OCCLUSION=1 the instance camera hides plate pixels where
    # this car is not visible (behind another car); otherwise ids are None.
    alpha = PR.visible_alpha(mask, instance_ids, actor_id)
    frame[:] = (
        warped.astype(np.float32) * alpha
        + frame.astype(np.float32) * (1.0 - alpha)
    ).astype(np.uint8)

    # Crisp projected boundary makes the plate easier for both humans and
    # downstream CV to localize.
    if PR.draw_outline():
        quad_i = np.round(quad).astype(np.int32)
        cv2.polylines(
            frame,
            [quad_i],
            True,
            (8, 8, 8),
            max(2, int(round(pixel_h * 0.10))),
            cv2.LINE_AA,
        )

    return area


def draw_number_plate_overlay(
    frame,
    camera_model,
    vehicle_name,
    transform_values,
    bbox_geometry,
    instance_ids=None,
    actor_id=None,
):
    """Draw the most visible 3-D projected plate face."""
    plate_geometry = bbox_geometry.get("plate_geometry")
    if plate_geometry is None:
        plate_geometry = make_3d_plate_candidates(bbox_geometry)
        bbox_geometry["plate_geometry"] = plate_geometry

    plate_text = PLATE_NUMBERS.get(vehicle_name, vehicle_name)

    candidates = []

    for side in ("front", "rear"):
        projected = project_local_points(
            transform_values,
            plate_geometry[side],
            camera_model,
        )

        if projected is None:
            continue

        depth = sum(p[2] for p in projected) / len(projected)
        area = polygon_area([(p[0], p[1]) for p in projected])

        if depth > 0.10 and area >= 4.0:
            candidates.append((area, -depth, projected))

    if not candidates:
        return

    # The face with the largest projected area is normally the visible face.
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    draw_projected_plate(frame, candidates[0][2], plate_text, instance_ids, actor_id)


def draw_all_number_plates(
    frame,
    camera_model,
    transform_states,
    bbox_geometries,
    instance_ids=None,
    actor_ids=None,
):
    """Overlay plates using cached geometry and per-frame actor transforms."""
    for vehicle_name, transform_values in transform_states.items():
        bbox_geometry = bbox_geometries.get(vehicle_name)
        if bbox_geometry is None:
            continue

        try:
            draw_number_plate_overlay(
                frame,
                camera_model,
                vehicle_name,
                transform_values,
                bbox_geometry,
                instance_ids,
                None if actor_ids is None else actor_ids.get(vehicle_name),
            )
        except Exception as exc:
            print(
                f"[PLATE RENDER WARNING] {vehicle_name}: "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )


# ---------------------------------------------------------------------------
# Map / planner helpers
# ---------------------------------------------------------------------------

def find_junction(map_obj, junction_id, fallback):
    exact = []
    for wp in map_obj.generate_waypoints(4.0):
        if wp.is_junction and wp.junction_id == junction_id:
            exact.append(wp.get_junction())
    if exact:
        return min(exact, key=lambda j: hdist(j.bounding_box.location, fallback))

    candidates = [wp.get_junction() for wp in map_obj.generate_waypoints(4.0) if wp.is_junction]
    if not candidates:
        return None
    best = min(candidates, key=lambda j: hdist(j.bounding_box.location, fallback))
    d = hdist(best.bounding_box.location, fallback)
    if d <= 40.0:
        print(f"[WARN] Junction {junction_id} exact ID not found; nearest={d:.1f}m")
        return best
    return None


def planner_route(planner, start, destination):
    """Return planner transforms with duplicates removed."""
    segment = planner.trace_route(start, destination)
    if not segment:
        return []
    return unique_locations([wp.transform for wp, _ in segment], 0.8)


def route_min_distance(route, location):
    if not route:
        return float("inf")
    return min(hdist(t.location, location) for t in route)


def route_length(route):
    total = 0.0
    for a, b in zip(route, route[1:]):
        total += hdist(a.location, b.location)
    return total


def route_from_waypoint_successors(start_wp, steps=30, same_lane_preferred=True):
    """Continue forward in OpenDRIVE waypoint topology."""
    route = [start_wp.transform]
    current = start_wp
    visited = set()

    for _ in range(steps):
        key = waypoint_key(current)
        if key in visited:
            break
        visited.add(key)
        nxt = current.next(2.0)
        if not nxt:
            break
        if same_lane_preferred:
            same = [w for w in nxt if w.road_id == current.road_id and w.lane_id == current.lane_id]
            choices = same or nxt
        else:
            choices = nxt
        current = choices[0]
        if hdist(route[-1].location, current.transform.location) > 0.8:
            route.append(current.transform)
    return route


def extend_forward(map_obj, route, steps=25):
    if not route:
        return route
    wp = map_obj.get_waypoint(
        route[-1].location,
        project_to_road=True,
        lane_type=carla.LaneType.Driving,
    )
    if wp is None:
        return route
    extra = route_from_waypoint_successors(wp, steps)
    return append_route(route, extra)


def append_route(first, second):
    if not second:
        return list(first)
    if not first:
        return list(second)
    start = 1 if hdist(first[-1].location, second[0].location) < 4.0 else 0
    return list(first) + list(second[start:])


def backtrack_lane(entry_wp, wanted_distance=45.0):
    """Walk backward on the same OpenDRIVE lane before the junction."""
    current = entry_wp
    travelled = 0.0
    while travelled < wanted_distance:
        previous = current.previous(2.0)
        if not previous:
            break
        same = [p for p in previous if p.road_id == current.road_id and p.lane_id == current.lane_id]
        if not same:
            same = previous
        current = same[0]
        travelled += 2.0
    return current, travelled


def choose_junction_entry_exit(junction, prefer_heading=None):
    """Return driving entry/exit pairs from the real junction topology."""
    pairs = []
    for entry, exit_wp in junction.get_waypoints(carla.LaneType.Driving):
        if entry is None or exit_wp is None:
            continue
        if prefer_heading is not None:
            yaw = exit_wp.transform.rotation.yaw
            d = abs(wrap_angle(yaw - prefer_heading))
        else:
            d = 0.0
        pairs.append((d, entry, exit_wp))
    pairs.sort(key=lambda x: x[0])
    return [(a, b) for _, a, b in pairs]


def route_passes_junction(route, junction, threshold=22.0):
    return route_min_distance(route, junction.bounding_box.location) <= threshold


def find_reachable_junction_chain(planner, j2, j3, start_location):
    """
    Search real J2/J3 entry/exit topology.

    A candidate is accepted only when:
      start -> J2 exit route passes J2,
      J2 exit -> J3 exit route passes J3.

    This avoids assuming that a junction's bounding-box center is a valid road
    destination.
    """
    j2_pairs = choose_junction_entry_exit(j2)
    j3_pairs = choose_junction_entry_exit(j3)
    candidates = []

    # Limit duplicates by (road,lane) rather than testing many 2m-identical points.
    seen2 = set()
    seen3 = set()
    j2_exits = []
    for entry, exit_wp in j2_pairs:
        key = (exit_wp.road_id, exit_wp.lane_id)
        if key not in seen2:
            seen2.add(key)
            j2_exits.append(exit_wp)
    j3_exits = []
    for entry, exit_wp in j3_pairs:
        key = (exit_wp.road_id, exit_wp.lane_id)
        if key not in seen3:
            seen3.add(key)
            j3_exits.append(exit_wp)

    for e2 in j2_exits:
        r2 = planner_route(planner, start_location, e2.transform.location)
        if len(r2) < 5 or not route_passes_junction(r2, j2):
            continue
        for e3 in j3_exits:
            r3 = planner_route(planner, e2.transform.location, e3.transform.location)
            if len(r3) < 5 or not route_passes_junction(r3, j3):
                continue
            total = route_length(r2) + route_length(r3)
            j2d = route_min_distance(r2, j2.bounding_box.location)
            j3d = route_min_distance(r3, j3.bounding_box.location)
            candidates.append((total, j2d, j3d, r2, r3, e2, e3))

    if not candidates:
        return None

    candidates.sort(key=lambda x: (x[0], x[1] + x[2]))
    total, j2d, j3d, r2, r3, e2, e3 = candidates[0]
    return {
        "route_to_j2": r2,
        "route_to_j3": r3,
        "j2_exit": e2,
        "j3_exit": e3,
        "total_length": total,
        "j2_min_distance": j2d,
        "j3_min_distance": j3d,
    }


def select_crossing_with_b_corridor(j1, planner, j2, j3):
    """
    Select A/B crossing lanes with an additional requirement:
    B's J1 exit must have a real planner route to J2 and then J3.

    This is the key correction versus the earlier versions. We do not choose
    an arbitrary perpendicular collision and hope the selected B exit happens
    to point toward the next junctions.
    """
    pairs = choose_junction_entry_exit(j1)
    prepared = []

    for entry, exit_wp in pairs:
        # Build a local topology route through the junction.
        spawn_wp, upstream = backtrack_lane(entry, 45.0)
        route = planner_route(planner, spawn_wp.transform.location, exit_wp.transform.location)
        if len(route) < 8:
            continue
        prepared.append({
            "entry": entry,
            "exit": exit_wp,
            "spawn": spawn_wp,
            "upstream": upstream,
            "route": route,
        })

    if len(prepared) < 2:
        raise RuntimeError("J1 does not provide two usable crossing routes")

    best = None
    for i in range(len(prepared)):
        for j in range(i + 1, len(prepared)):
            p1 = prepared[i]
            p2 = prepared[j]
            h1 = p1["entry"].transform.rotation.yaw
            h2 = p2["entry"].transform.rotation.yaw
            sep = abs(wrap_angle(h1 - h2))
            if sep < 75.0:
                continue

            # Find closest route points inside/near J1.
            closest = None
            for i1, t1 in enumerate(p1["route"]):
                if hdist(t1.location, j1.bounding_box.location) > 25.0:
                    continue
                for i2, t2 in enumerate(p2["route"]):
                    if hdist(t2.location, j1.bounding_box.location) > 25.0:
                        continue
                    d = hdist(t1.location, t2.location)
                    if closest is None or d < closest[0]:
                        closest = (d, i1, i2)
            if closest is None or closest[0] > 4.0:
                continue

            d, i1, i2 = closest
            a_pt = p1["route"][i1].location
            b_pt = p2["route"][i2].location
            collision_point = carla.Location(
                x=(a_pt.x + b_pt.x) * 0.5,
                y=(a_pt.y + b_pt.y) * 0.5,
                z=max(a_pt.z, b_pt.z, 0.6),
            )

            # Critical requirement: B's selected exit can actually reach J2 -> J3.
            corridor = find_reachable_junction_chain(
                planner,
                j2,
                j3,
                p2["exit"].transform.location,
            )
            if corridor is None:
                continue

            score = (
                d * 20.0
                + abs(sep - 90.0) * 0.15
                + hdist(collision_point, j1.bounding_box.location) * 0.10
                + corridor["total_length"] * 0.001
            )
            if best is None or score < best[0]:
                best = (score, p1, p2, i1, i2, collision_point, d, sep, corridor)

    if best is None:
        raise RuntimeError(
            "Could not find a J1 perpendicular crossing whose B exit can also reach J2 and J3."
        )

    _, a, b, ai, bi, collision_point, gap, sep, corridor = best

    print("========== TOPOLOGY VALIDATION ==========")
    print(f"A entry       : {a['entry'].transform.location} yaw={a['entry'].transform.rotation.yaw:.1f}")
    print(f"B entry       : {b['entry'].transform.location} yaw={b['entry'].transform.rotation.yaw:.1f}")
    print(f"Collision pt  : {collision_point}")
    print(f"Lane gap      : {gap:.2f}m")
    print(f"Heading sep   : {sep:.1f} deg")
    print(f"A upstream    : {a['upstream']:.1f}m")
    print(f"B upstream    : {b['upstream']:.1f}m")
    print(f"B->J2 length  : {route_length(corridor['route_to_j2']):.1f}m")
    print(f"B->J2 minimum : {corridor['j2_min_distance']:.1f}m")
    print(f"J2->J3 length : {route_length(corridor['route_to_j3']):.1f}m")
    print(f"J2->J3 minimum: {corridor['j3_min_distance']:.1f}m")

    return {
        "a": a,
        "b": b,
        "a_collision_idx": ai,
        "b_collision_idx": bi,
        "collision_point": collision_point,
        "gap": gap,
        "heading_sep": sep,
        "corridor": corridor,
    }


# ---------------------------------------------------------------------------
# Vehicle blueprints / spawning
# ---------------------------------------------------------------------------

def build_vehicle_pool(world):
    library = world.get_blueprint_library()
    candidates = []
    for bp in library.filter("vehicle.*"):
        try:
            wheels = int(bp.get_attribute("number_of_wheels").as_int())
        except Exception:
            wheels = 4
        if wheels != 4:
            continue
        low = bp.id.lower()
        if any(k in low for k in EXCLUDED_VEHICLE_KEYWORDS):
            continue
        candidates.append(bp)

    if not candidates:
        raise RuntimeError("No 4-wheel vehicle blueprints exist in this CARLA installation.")

    preferred = [bp for bp in candidates if any(k in bp.id.lower() for k in PREFERRED_VEHICLE_KEYWORDS)]
    pool = sorted(preferred or candidates, key=lambda bp: bp.id)
    print(f"[BLUEPRINTS] {len(pool)} runtime-available 4-wheel vehicles")
    print("[BLUEPRINTS] " + ", ".join(bp.id for bp in pool[:20]))
    return pool


def spawn_vehicle(world, blueprint, wp):
    t = carla.Transform(
        carla.Location(
            x=wp.transform.location.x,
            y=wp.transform.location.y,
            z=max(wp.transform.location.z + 0.4, 0.6),
        ),
        carla.Rotation(
            pitch=wp.transform.rotation.pitch,
            yaw=wp.transform.rotation.yaw,
            roll=wp.transform.rotation.roll,
        ),
    )
    vehicle = world.try_spawn_actor(blueprint, t)
    if vehicle is not None:
        return vehicle

    fw = t.get_forward_vector()
    for offset in (1.0, -1.0, 2.0, -2.0):
        retry = carla.Transform(
            carla.Location(
                x=t.location.x + fw.x * offset,
                y=t.location.y + fw.y * offset,
                z=t.location.z,
            ),
            t.rotation,
        )
        vehicle = world.try_spawn_actor(blueprint, retry)
        if vehicle is not None:
            return vehicle
    return None


# ---------------------------------------------------------------------------
# Route control
# ---------------------------------------------------------------------------

POST_CRASH_LOOKAHEAD = 4
POST_CRASH_TARGET_SPEED = 6.5


# ---------------------------------------------------------------------------
# B POST-IMPACT ROAD RECOVERY
# ---------------------------------------------------------------------------
# After the A/B collision, CARLA physics can push B sideways. In the previous
# versions B's route was rebuilt from its physically displaced position, which
# could project onto a sidewalk/curb area. This recovery instead reconnects
# B to the already validated B driving-lane corridor.
B_RECOVERY_SPEED = 2.5
B_RECOVERY_MAX_STEER = 0.55
B_RECOVERY_LATERAL_LIMIT = 2.0
B_RECOVERY_HEADING_LIMIT_DEG = 32.0
B_RECOVERY_MAX_FRAMES = 80


def _angle_deg(a, b):
    return abs(math.degrees(math.atan2(math.sin(a - b), math.cos(a - b))))


def b_recover_to_validated_lane(vehicle, route, index_hint=0):
    """
    Steer B back to the validated driving-lane route after the collision.

    This is a temporary recovery controller. It never teleports B and never
    disables collision/physics. It only changes steering/throttle while B is
    being brought back onto the road lane.
    """
    if not route or not vehicle.is_alive:
        return False, index_hint, float("inf"), 180.0

    loc = vehicle.get_location()
    start = max(0, min(index_hint, len(route) - 1))

    # Find the nearest point on the VALIDATED ROAD ROUTE, not the sidewalk.
    nearest = min(
        range(start, len(route)),
        key=lambda i: hdist(loc, route[i].location)
    )

    # Do not drive toward a route point behind the vehicle. Select a short
    # forward target from the nearest lane-center point.
    target_index = min(nearest + 2, len(route) - 1)
    target = route[target_index].location

    tr = vehicle.get_transform()
    forward = tr.get_forward_vector()
    right = tr.get_right_vector()

    dx = target.x - loc.x
    dy = target.y - loc.y

    longitudinal = forward.x * dx + forward.y * dy
    lateral = right.x * dx + right.y * dy

    route_yaw = math.radians(route[target_index].rotation.yaw)
    vehicle_yaw = math.radians(tr.rotation.yaw)
    heading_error = math.degrees(
        math.atan2(
            math.sin(route_yaw - vehicle_yaw),
            math.cos(route_yaw - vehicle_yaw)
        )
    )

    # Strong enough to return from the footpath, but deliberately limited so
    # B cannot make a violent steering cut across the junction.
    steer = (
        0.045 * lateral
        + 0.010 * heading_error
    )
    steer = max(-B_RECOVERY_MAX_STEER, min(B_RECOVERY_MAX_STEER, steer))

    speed = speed_mps(vehicle)
    control = carla.VehicleControl(
        throttle=0.0,
        brake=0.0,
        steer=steer,
        hand_brake=False,
        reverse=False,
    )

    if speed < B_RECOVERY_SPEED - 0.25:
        control.throttle = 0.38
    elif speed > B_RECOVERY_SPEED + 0.55:
        control.brake = 0.25
    else:
        control.throttle = 0.16

    vehicle.apply_control(control)

    lateral_error = abs(hdist(loc, route[nearest].location))
    aligned = (
        lateral_error <= B_RECOVERY_LATERAL_LIMIT
        and abs(heading_error) <= B_RECOVERY_HEADING_LIMIT_DEG
    )

    return aligned, nearest, lateral_error, abs(heading_error)


class RouteController:
    """Simple deterministic waypoint follower using VehicleControl."""

    def __init__(self, vehicle, route, cruise_mps=6.5):
        self.vehicle = vehicle
        self.route = route
        self.index = 0
        self.enabled = False
        self.finished = False
        self.cruise_mps = cruise_mps

    def set_route(self, route):
        self.route = route
        self.index = 0
        self.finished = False

    def stop(self):
        self.enabled = False
        self.finished = True
        self.vehicle.apply_control(
            carla.VehicleControl(throttle=0.0, brake=1.0, hand_brake=True)
        )

    def remaining_route_distance(self, target_location=None):
        if not self.route:
            return 0.0
        loc = self.vehicle.get_location()
        best_index = self.index
        best_dist = float("inf")
        max_i = len(self.route)
        for i in range(self.index, max_i):
            d = hdist(loc, self.route[i].location)
            if d < best_dist:
                best_dist = d
                best_index = i
        self.index = max(self.index, best_index)

        end_index = len(self.route) - 1
        if target_location is not None:
            target_i = min(
                range(self.index, len(self.route)),
                key=lambda i: hdist(self.route[i].location, target_location),
            )
            end_index = target_i

        total = best_dist
        for a, b in zip(self.route[self.index:end_index], self.route[self.index + 1:end_index + 1]):
            total += hdist(a.location, b.location)
        return total

    def distance_to_location_along_route(self, target_location):
        if not self.route:
            return float("inf")
        loc = self.vehicle.get_location()
        nearest = min(
            range(self.index, len(self.route)),
            key=lambda i: hdist(loc, self.route[i].location),
        )
        target = min(
            range(nearest, len(self.route)),
            key=lambda i: hdist(self.route[i].location, target_location),
        )
        total = hdist(loc, self.route[nearest].location)
        for a, b in zip(self.route[nearest:target], self.route[nearest + 1:target + 1]):
            total += hdist(a.location, b.location)
        total += hdist(self.route[target].location, target_location)
        return total

    def update(self, target_speed=None, allow_stop=True, lookahead=6):
        if not self.enabled or self.finished or not self.vehicle.is_alive or not self.route:
            return

        loc = self.vehicle.get_location()
        # Monotonic nearest-point update.
        nearest = min(
            range(self.index, len(self.route)),
            key=lambda i: hdist(loc, self.route[i].location),
        )
        self.index = max(self.index, nearest)

        if self.index >= len(self.route) - 1:
            if allow_stop and hdist(loc, self.route[-1].location) < 5.0:
                self.stop()
                return
            target = self.route[-1].location
        else:
            target = self.route[min(self.index + lookahead, len(self.route) - 1)].location

        transform = self.vehicle.get_transform()
        forward = transform.get_forward_vector()
        right = transform.get_right_vector()
        delta = target - loc
        local_x = forward.x * delta.x + forward.y * delta.y
        local_y = right.x * delta.x + right.y * delta.y
        heading_error = math.atan2(local_y, max(local_x, 0.5))

        # Moderate pure-pursuit-like steering. Do not request reverse.
        steer = max(-0.85, min(0.85, heading_error * 1.35))
        speed = speed_mps(self.vehicle)
        desired = self.cruise_mps if target_speed is None else max(0.0, target_speed)

        control = carla.VehicleControl(
            steer=steer,
            throttle=0.0,
            brake=0.0,
            hand_brake=False,
            reverse=False,
        )
        if speed < desired - 0.25:
            control.throttle = min(0.75, 0.45 + 0.04 * (desired - speed))
        elif speed > desired + 0.60:
            control.brake = min(0.55, 0.20 + 0.04 * (speed - desired))
        else:
            control.throttle = 0.18
        self.vehicle.apply_control(control)


# ---------------------------------------------------------------------------
# Approach/exit routes for C-H
# ---------------------------------------------------------------------------

def find_safe_approach_spawn(map_obj, junction, used_locations, preferred=50.0):
    center = junction.bounding_box.location
    candidates = []
    for wp in map_obj.generate_waypoints(3.0):
        if wp.lane_type != carla.LaneType.Driving or wp.is_junction:
            continue
        d = hdist(wp.transform.location, center)
        if not 35.0 <= d <= 90.0:
            continue
        if any(hdist(wp.transform.location, u) < 16.0 for u in used_locations):
            continue

        # Walk forward and require that this lane really enters the junction.
        cur = wp
        reaches = False
        for _ in range(45):
            if cur.is_junction:
                reaches = True
                break
            nxt = cur.next(3.0)
            if not nxt:
                break
            # Prefer the continuation that reduces distance to the junction.
            cur = min(nxt, key=lambda x: hdist(x.transform.location, center))
        if reaches:
            candidates.append((abs(d - preferred), wp))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def spawn_on_free_spawn_point(world, blueprint, reference_location, used_locations,
                              min_gap_m=10.0):
    """Spawn on the map's official spawn point nearest to ``reference_location``
    that is free: try_spawn_actor on each candidate in distance order, skipping
    points next to already spawned vehicles or occupied ones. Returns
    (vehicle, transform) or (None, None)."""
    points = sorted(world.get_map().get_spawn_points(),
                    key=lambda tf: hdist(tf.location, reference_location))
    for tf in points:
        if any(hdist(tf.location, used) < min_gap_m for used in used_locations):
            continue
        vehicle = world.try_spawn_actor(blueprint, tf)
        if vehicle is not None:
            return vehicle, tf
    return None, None


def build_single_junction_route(planner, map_obj, junction, spawn_wp, extension_points=45):
    """Find a connected route from spawn through junction to a genuine exit road."""
    pairs = choose_junction_entry_exit(junction)
    candidates = []
    for entry, exit_wp in pairs:
        route = planner_route(planner, spawn_wp.transform.location, exit_wp.transform.location)
        if len(route) < 6:
            continue
        if not route_passes_junction(route, junction, 22.0):
            continue
        # Ensure route continues beyond the exit.
        extended = extend_forward(map_obj, route, extension_points)
        candidates.append((route_min_distance(route, junction.bounding_box.location), -route_length(extended), extended))
    if not candidates:
        raise RuntimeError(f"No connected route through junction {junction.bounding_box.location}")
    candidates.sort(key=lambda x: (x[0], x[1]))
    return candidates[0][2]


def moving_vehicles_near_junction(vehicles, names, junction, radius=30.0, min_speed_mps=0.8):
    """Return vehicles that are both physically near the junction and moving."""
    result = []
    center = junction.bounding_box.location
    for name in names:
        v = vehicles.get(name)
        if v is None or not v.is_alive:
            continue
        if hdist(v.get_location(), center) <= radius and speed_mps(v) >= min_speed_mps:
            result.append(name)
    return result


def stage_traffic_for_junction(controllers, release_names, release_flags, flag_key):
    """Legacy helper retained for compatibility; v19 main uses Traffic Manager."""

    """Enable a prepared traffic pair together at the requested junction."""
    if release_flags[flag_key]:
        return
    release_flags[flag_key] = True
    for name in release_names:
        controllers[name].enabled = True
    print(f"[TRAFFIC STAGE] {flag_key}: released {', '.join(release_names)}")



class CSVWriter:
    def __init__(self, path, fields):
        self.path = path
        self.file = open(path, "w", newline="", encoding="utf-8")
        self.writer = csv.DictWriter(
            self.file,
            fieldnames=fields,
            extrasaction="ignore",
        )
        self.writer.writeheader()
        self.lock = threading.Lock()

    def write(self, row):
        with self.lock:
            self.writer.writerow(row)
            self.file.flush()

    def close(self):
        with self.lock:
            self.file.flush()
            self.file.close()


# ===========================================================================
# MULTIMODAL EVIDENCE PIPELINE
# ===========================================================================

class IMUCrashDetectorV2:
    """Exact PHASE 3 v2 3-stage IMU crash detector."""

    def __init__(self, model_path, sampling_rate=200):
        # model_path=None: features only (g_force_peak / jerk_peak / rotational_shock for the
        # rules); the crash probability then comes from the new model (LiveCrashTrigger).
        package = joblib.load(model_path) if model_path else None

        if package is None:
            self.model = None
            self.threshold = 0.1
            self.feature_names = []
            self.physics_config = {}
            self.version = "features-only"
        elif isinstance(package, dict):
            self.model = package["model"]
            self.threshold = package.get("threshold", 0.1)
            self.feature_names = package.get("feature_names", [])
            self.physics_config = package.get("physics_gate", {})
            self.version = package.get("version", "2.0")
        else:
            self.model = package
            self.threshold = 0.1
            self.feature_names = []
            self.physics_config = {}
            self.version = "unknown"

        self.sampling_rate = sampling_rate
        self.window_size = int(0.5 * sampling_rate)
        self.stride_size = int(0.1 * sampling_rate)

        self.ax_buffer = deque(maxlen=self.window_size)
        self.ay_buffer = deque(maxlen=self.window_size)
        self.az_buffer = deque(maxlen=self.window_size)
        self.gx_buffer = deque(maxlen=self.window_size)
        self.gy_buffer = deque(maxlen=self.window_size)
        self.gz_buffer = deque(maxlen=self.window_size)

        self.sample_count = 0
        self.current_speed_kmh = 0.0

        self.min_g_for_crash = self.physics_config.get("min_g_for_crash", 1.0)
        self.min_jerk_for_crash = self.physics_config.get("min_jerk_for_crash", 15.0)
        self.braking_longitudinal_ratio_max = self.physics_config.get(
            "braking_longitudinal_ratio_max", 5.0
        )

        self.recent_detections = deque(maxlen=3)
        self.confirmation_window = 3

        self.expected_features = [
            "ax_mean", "ax_std", "ax_ptp",
            "ay_mean", "ay_std", "ay_ptp",
            "az_mean", "az_std", "az_ptp",
            "gx_mean", "gx_std", "gx_ptp",
            "gy_mean", "gy_std", "gy_ptp",
            "gz_mean", "gz_std", "gz_ptp",
            "g_force_peak", "g_force_std",
            "jerk_peak", "jerk_mag_std",
            "speed_kmh",
            "longitudinal_ratio", "multi_axis_energy",
            "rotational_shock", "shock_brake_ratio",
        ]

    def set_speed(self, speed_kmh):
        self.current_speed_kmh = max(0.0, float(speed_kmh))

    def add_sample(self, ax, ay, az, gx, gy, gz):
        self.ax_buffer.append(float(ax))
        self.ay_buffer.append(float(ay))
        self.az_buffer.append(float(az))
        self.gx_buffer.append(float(gx))
        self.gy_buffer.append(float(gy))
        self.gz_buffer.append(float(gz))
        self.sample_count += 1

        if (
            self.sample_count % self.stride_size == 0
            and len(self.ax_buffer) == self.window_size
        ):
            return self._run_detection()
        return None

    def _compute_features(self):
        ax = np.asarray(self.ax_buffer, dtype=np.float64)
        ay = np.asarray(self.ay_buffer, dtype=np.float64)
        az = np.asarray(self.az_buffer, dtype=np.float64)
        gx = np.asarray(self.gx_buffer, dtype=np.float64)
        gy = np.asarray(self.gy_buffer, dtype=np.float64)
        gz = np.asarray(self.gz_buffer, dtype=np.float64)

        ax_mean, ax_std, ax_ptp = np.mean(ax), np.std(ax), np.ptp(ax)
        ay_mean, ay_std, ay_ptp = np.mean(ay), np.std(ay), np.ptp(ay)
        az_mean, az_std, az_ptp = np.mean(az), np.std(az), np.ptp(az)

        gx_mean, gx_std, gx_ptp = np.mean(gx), np.std(gx), np.ptp(gx)
        gy_mean, gy_std, gy_ptp = np.mean(gy), np.std(gy), np.ptp(gy)
        gz_mean, gz_std, gz_ptp = np.mean(gz), np.std(gz), np.ptp(gz)

        g_force = np.sqrt(ax**2 + ay**2 + az**2)
        g_force_peak = np.max(g_force)
        g_force_std = np.std(g_force)

        # Deliberately matches training: np.diff() is NOT divided by dt.
        jerk_x = np.diff(ax)
        jerk_y = np.diff(ay)
        jerk_z = np.diff(az)
        jerk_peak = max(
            np.max(np.abs(jerk_x)) if len(jerk_x) else 0.0,
            np.max(np.abs(jerk_y)) if len(jerk_y) else 0.0,
            np.max(np.abs(jerk_z)) if len(jerk_z) else 0.0,
        )
        jerk_mag = np.sqrt(jerk_x**2 + jerk_y**2 + jerk_z**2)
        jerk_mag_std = np.std(jerk_mag) if len(jerk_mag) else 0.0

        eps = 1e-6
        longitudinal_ratio = abs(ax_mean) / (abs(ay_mean) + abs(az_mean) + eps)
        multi_axis_energy = (ay_std + az_std) / (ax_std + eps)
        rotational_shock = gx_std + gy_std + gz_std
        shock_brake_ratio = jerk_peak / (abs(ax_mean) + 0.1)

        features_array = np.array([
            ax_mean, ax_std, ax_ptp,
            ay_mean, ay_std, ay_ptp,
            az_mean, az_std, az_ptp,
            gx_mean, gx_std, gx_ptp,
            gy_mean, gy_std, gy_ptp,
            gz_mean, gz_std, gz_ptp,
            g_force_peak, g_force_std,
            jerk_peak, jerk_mag_std,
            self.current_speed_kmh,
            longitudinal_ratio, multi_axis_energy,
            rotational_shock, shock_brake_ratio,
        ], dtype=np.float64)

        features_dict = {
            name: float(val)
            for name, val in zip(self.expected_features, features_array)
        }
        return features_array, features_dict

    def _physics_gate(self, features_dict):
        g_force = features_dict.get("g_force_peak", 0.0)
        jerk = features_dict.get("jerk_peak", 0.0)

        if g_force < self.min_g_for_crash and jerk < self.min_jerk_for_crash:
            return False, "GATE_1: Below minimum impact threshold"

        ax_mean = features_dict.get("ax_mean", 0.0)
        long_ratio = features_dict.get("longitudinal_ratio", 0.0)
        multi_axis = features_dict.get("multi_axis_energy", 0.0)
        rot_shock = features_dict.get("rotational_shock", 0.0)
        shock_brake = features_dict.get("shock_brake_ratio", 0.0)

        is_probable_brake = (
            ax_mean < -0.3
            and long_ratio > 2.0
            and multi_axis < 1.5
            and rot_shock < 8.0
            and shock_brake < 10.0
        )

        if is_probable_brake:
            return False, "GATE_2: Probable hard braking (uni-axial deceleration)"

        return True, "PASS"

    def _confidence_gate(self, crash_prob):
        # IMPORTANT: the ML model no longer has authority to confirm a crash.
        # Its probability is an evidence signal. Final confirmation is performed
        # by MultimodalEvidence using temporal consistency + GPS proximity +
        # relative motion to another vehicle.
        candidate_threshold = max(float(self.threshold), 0.10)
        if crash_prob >= 0.80:
            return False, crash_prob, "IMU_HIGH_CANDIDATE"
        if crash_prob >= 0.35:
            return False, crash_prob, "IMU_IMPACT_CANDIDATE"
        if crash_prob >= candidate_threshold:
            return False, crash_prob, "IMU_SUSPICIOUS"
        return False, crash_prob, "NORMAL"

    def reset(self):
        """Reset the detector buffers after IMU warm-up."""
        self.ax_buffer.clear()
        self.ay_buffer.clear()
        self.az_buffer.clear()
        self.gx_buffer.clear()
        self.gy_buffer.clear()
        self.gz_buffer.clear()
        self.sample_count = 0
        self.recent_detections.clear()

    def _run_detection(self):
        t_start = time.time()
        features_array, features_dict = self._compute_features()

        gate_pass, gate_reason = self._physics_gate(features_dict)
        if not gate_pass:
            return {
                "is_crash": False,
                "crash_probability": 0.0,
                "confidence": 0.0,
                "status": gate_reason,
                "stage_reached": 1,
                "latency_ms": (time.time() - t_start) * 1000.0,
                "features": features_dict,
            }

        if self.model is None:
            crash_prob, is_crash, confidence, status = 0.0, False, 0.0, "NORMAL"
        else:
            proba = self.model.predict_proba(features_array.reshape(1, -1))[0]
            crash_prob = float(proba[1] if len(proba) > 1 else proba[0])
            is_crash, confidence, status = self._confidence_gate(crash_prob)

        return {
            "is_crash": bool(is_crash),
            "crash_probability": crash_prob,
            "confidence": float(confidence),
            "status": status,
            "stage_reached": 3,
            "latency_ms": (time.time() - t_start) * 1000.0,
            "features": features_dict,
        }





class LiveEvidencePublisher:
    """
    Non-blocking publisher for the Member-3 backend.

    Camera transport is deliberately separated into one bounded queue per
    junction. This prevents a burst/backlog from J1 from consuming the queue
    capacity needed by J2 or J3. All three camera queues are serviced
    round-robin by the publisher worker while IMU/GPS/RFID/alert messages use
    a separate evidence queue.

    The publisher never blocks the CARLA simulation thread.
    """

    def __init__(self, url="", queue_max=LIVE_WS_QUEUE_MAX):
        self.url = url
        self.q = queue.Queue(maxsize=queue_max)
        # Rare, event-like evidence (RFID reads, the escape vehicle_state):
        # unbounded and served first, so the IMU/GPS flood can never push it
        # out of the drop-oldest evidence queue.
        self.reliable_q = queue.Queue()
        # Camera queues are tiny on purpose: they hold RAW frames (~2.7 MB
        # each). A deep queue here would add seconds of stream latency and
        # hog RAM. Overflow drops the OLDEST frame, keeping the stream live.
        self.camera_queues = {
            1: queue.Queue(maxsize=2),
            2: queue.Queue(maxsize=2),
            3: queue.Queue(maxsize=2),
        }
        self.stop_event = threading.Event()
        self.thread = threading.Thread(
            target=self._run,
            name="live-evidence-publisher",
            daemon=False,
        )
        self.connected = False
        self.ws = None
        self.error = None
        self._camera_round_robin = 1
        self._last_evidence_time = {}

        # App mode: Bearer header + capped exponential reconnect backoff + per-camera counters.
        self._connect_options = {}
        if LIVE_APP_FORMAT:
            secret = os.environ.get("CARLA_SHARED_SECRET", "").strip()
            if secret:
                self._connect_options = {"header": {"Authorization": f"Bearer {secret}"}}
            else:
                print("[APP WS] CARLA_SHARED_SECRET is not set - the app will refuse the connection",
                      flush=True)
        self._retry_at = 0.0
        self._retry_s = LIVE_APP_RETRY_MIN_S
        self._last_app_error = None
        self._app_sent = {}
        self._app_stats_at = time.monotonic() + LIVE_APP_STATS_S

        # Dedicated, unbounded, acknowledged crash-alert channel.
        self.alert_q = queue.Queue()
        self.alert_stop_event = threading.Event()
        self.alert_connected = False
        self.alert_error = None
        self.alert_thread = threading.Thread(
            target=self._run_alerts,
            name="live-crash-alert-publisher",
            daemon=False,
        )

        self.thread.start()
        self.alert_thread.start()

    @staticmethod
    def _put_latest(q, message):
        try:
            q.put_nowait(message)
        except queue.Full:
            try:
                q.get_nowait()
                q.task_done()
            except queue.Empty:
                pass
            try:
                q.put_nowait(message)
            except queue.Full:
                pass

    # Minimum seconds between two published messages of the same evidence
    # type for the same vehicle. Raw IMU arrives at 200 Hz per vehicle
    # (1600 msg/s across 8 vehicles), which saturates the WebSocket and the
    # authority UI. The full-resolution data is still written to CSV/JSONL;
    # only the live stream is rate limited.
    EVIDENCE_MIN_INTERVAL_S = {
        "imu_reading": 0.10,       # 200 Hz -> max 10 Hz per vehicle
        "imu_detection": 0.10,     # model output, keep in step with IMU
        "gps_reading": 0.10,       # 20 Hz  -> max 10 Hz per vehicle
        "vehicle_state": 0.10,
    }
    ALWAYS_PASS_TYPES = {
        "crash_alert",   # never delayed, never dropped
        "rfid_reading",  # rare and event-like
    }

    def _evidence_allowed(self, message):
        message_type = message.get("type")
        if message_type in self.ALWAYS_PASS_TYPES:
            return True
        min_interval = self.EVIDENCE_MIN_INTERVAL_S.get(message_type)
        if min_interval is None:
            return True

        key = (message_type, message.get("vehicle_id"))
        now = time.monotonic()
        last = self._last_evidence_time.get(key)
        if last is not None and (now - last) < min_interval:
            return False
        self._last_evidence_time[key] = now
        return True

    def publish(self, message):
        """Publish non-camera evidence without blocking CARLA."""
        if LIVE_APP_FORMAT:
            return      # the app takes camera frames only (and never acks alerts)
        if message.get("type") == "crash_alert":
            # Accepted even during shutdown: close() drains this queue.
            self.alert_q.put(message)
            return
        if self.stop_event.is_set():
            return
        if message.get("type") in ("rfid_reading", "vehicle_boxes") or message.get("escape_confirmed"):
            self.reliable_q.put(message)
            return
        if not self._evidence_allowed(message):
            return
        self._put_latest(self.q, message)

    def publish_camera(self, junction_number, message):
        """Publish a camera frame into that junction's independent queue."""
        if self.stop_event.is_set():
            return
        if junction_number not in self.camera_queues:
            return
        self._put_latest(self.camera_queues[junction_number], message)

    def _next_message(self):
        """Fairly select one camera frame or one evidence message."""
        try:
            return self.reliable_q.get_nowait(), self.reliable_q
        except queue.Empty:
            pass
        # Always give each junction an independent opportunity before moving
        # on to the next one. This is the key guarantee for 3-way streaming.
        for _ in range(3):
            junction = self._camera_round_robin
            self._camera_round_robin = 1 + (self._camera_round_robin % 3)
            try:
                return self.camera_queues[junction].get_nowait(), self.camera_queues[junction]
            except queue.Empty:
                pass

        try:
            return self.q.get(timeout=0.05), self.q
        except queue.Empty:
            return None, None

    @staticmethod
    def _encode_camera_message(message):
        """Resize + JPEG-encode + base64 a raw camera frame message.

        Runs on the publisher worker thread so the CARLA main loop never pays
        the encoding cost. Returns None if the frame cannot be encoded.
        """
        raw = message.pop("_raw_frame", None)
        if raw is None:
            return message

        try:
            import base64

            stream_frame = raw
            target_width = LIVE_STREAM_TARGET_WIDTH
            if target_width and raw.shape[1] > target_width:
                scale = target_width / float(raw.shape[1])
                stream_frame = cv2.resize(
                    raw,
                    (
                        target_width,
                        max(1, int(round(raw.shape[0] * scale))),
                    ),
                    interpolation=cv2.INTER_AREA,
                )

            ok, encoded = cv2.imencode(
                ".jpg",
                stream_frame,
                [
                    int(cv2.IMWRITE_JPEG_QUALITY),
                    LIVE_STREAM_JPEG_QUALITY,
                ],
            )
            if not ok:
                return None

            if LIVE_APP_FORMAT:
                from datetime import datetime, timezone

                return {
                    "type": "camera_frame",
                    "camera_id": f"CAM-{message['junction_id']}",
                    "junction_id": message["junction_id"],
                    "image_base64": base64.b64encode(encoded.tobytes()).decode("ascii"),
                    "event_time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                }

            message["image"] = base64.b64encode(
                encoded.tobytes()
            ).decode("ascii")
            message["width"] = int(stream_frame.shape[1])
            message["height"] = int(stream_frame.shape[0])
            return message
        except Exception:
            return None

    def _has_pending(self):
        return (not self.q.empty()) or (not self.reliable_q.empty()) or any(
            not q.empty() for q in self.camera_queues.values()
        )

    def _run(self):
        ws_module = None
        if self.url:
            try:
                import websocket as ws_module
            except Exception as exc:
                self.error = (
                    "websocket-client unavailable: "
                    f"{type(exc).__name__}: {exc}"
                )

        while not self.stop_event.is_set() or self._has_pending():
            msg, source_q = self._next_message()
            if msg is None:
                continue

            # Camera frames carry a raw BGR frame and must be JPEG-encoded
            # here (worker thread) before they can be sent. Evidence messages
            # pass through unchanged.
            if isinstance(msg, dict) and "_raw_frame" in msg:
                encoded_msg = self._encode_camera_message(msg)
                if encoded_msg is None:
                    if source_q is not None:
                        source_q.task_done()
                    continue
                msg = encoded_msg

            try:
                if self.url and ws_module is not None:
                    if self.ws is None:
                        if LIVE_APP_FORMAT and time.monotonic() < self._retry_at:
                            continue    # backing off: drop this frame, a fresh one follows
                        self.ws = ws_module.create_connection(
                            self.url,
                            timeout=2.0,
                            **self._connect_options,
                        )
                        self.connected = True
                        if LIVE_APP_FORMAT:
                            print(f"[APP WS] connected to {self.url}", flush=True)
                            self._retry_s = LIVE_APP_RETRY_MIN_S
                            self._last_app_error = None

                    self.ws.send(json.dumps(msg, separators=(",", ":")))
                    if LIVE_APP_FORMAT and msg.get("type") == "camera_frame":
                        camera = msg.get("camera_id")
                        self._app_sent[camera] = self._app_sent.get(camera, 0) + 1
                        if time.monotonic() >= self._app_stats_at:
                            self._app_stats_at = time.monotonic() + LIVE_APP_STATS_S
                            print("[APP WS] frames sent so far: " + ", ".join(
                                f"{k}={v}" for k, v in sorted(self._app_sent.items())), flush=True)
            except Exception as exc:
                self.connected = False
                self.error = f"{type(exc).__name__}: {exc}"
                if LIVE_APP_FORMAT:
                    # Exception text holds the server's reply, never our request headers.
                    status = getattr(exc, "status_code", None)
                    reason = ("authentication rejected (check CARLA_SHARED_SECRET)"
                              if status in (401, 403) else self.error.split(" -+-+-")[0])
                    if reason != self._last_app_error:
                        print(f"[APP WS] connection failed: {reason}; "
                              f"retrying with backoff up to {LIVE_APP_RETRY_MAX_S:.0f} s", flush=True)
                        self._last_app_error = reason
                    self._retry_at = time.monotonic() + self._retry_s
                    self._retry_s = min(self._retry_s * 2, LIVE_APP_RETRY_MAX_S)
                try:
                    if self.ws is not None:
                        self.ws.close()
                except Exception:
                    pass
                self.ws = None
            finally:
                source_q.task_done()

        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass

    @staticmethod
    def _wait_for_alert_ack(ws, alert_id):
        """Block until the backend acks alert_id; raise TimeoutError if not."""
        deadline = time.monotonic() + ALERT_ACK_TIMEOUT_S
        while time.monotonic() < deadline:
            # recv() is bounded by the connection timeout and raises on expiry.
            raw = ws.recv()
            try:
                reply = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if (
                isinstance(reply, dict)
                and reply.get("type") == "crash_alert_ack"
                and reply.get("alert_id") == alert_id
            ):
                return reply
        raise TimeoutError(f"no crash_alert_ack for {alert_id}")

    def _run_alerts(self):
        """Deliver crash alerts one at a time, retrying until acknowledged."""
        ws_module = None
        if self.url:
            try:
                import websocket as ws_module
            except Exception as exc:
                self.alert_error = (
                    "websocket-client unavailable: "
                    f"{type(exc).__name__}: {exc}"
                )

        ws = None
        pending = None
        backoff = ALERT_RETRY_MIN_S

        while True:
            if pending is None:
                if self.alert_stop_event.is_set():
                    while True:
                        try:
                            lost = self.alert_q.get_nowait()
                        except queue.Empty:
                            break
                        print(
                            f"[LIVE] crash_alert {lost.get('alert_id')} "
                            "NOT delivered (shutdown)"
                        )
                        self.alert_q.task_done()
                    break
                try:
                    pending = self.alert_q.get(timeout=0.1)
                except queue.Empty:
                    continue

            if not self.url or ws_module is None:
                # No live backend configured: nothing to deliver to.
                self.alert_q.task_done()
                pending = None
                continue

            alert_id = pending.get("alert_id")
            try:
                if ws is None:
                    ws = ws_module.create_connection(
                        self.url,
                        timeout=ALERT_ACK_TIMEOUT_S,
                    )
                    self.alert_connected = True

                ws.send(json.dumps(pending, separators=(",", ":")))
                reply = self._wait_for_alert_ack(ws, alert_id)
                print(
                    f"[LIVE] crash_alert {alert_id} acknowledged by backend"
                    + (" (duplicate)" if reply.get("duplicate") else "")
                )
                self.alert_q.task_done()
                pending = None
                backoff = ALERT_RETRY_MIN_S
            except Exception as exc:
                self.alert_connected = False
                self.alert_error = f"{type(exc).__name__}: {exc}"
                try:
                    if ws is not None:
                        ws.close()
                except Exception:
                    pass
                ws = None

                if self.alert_stop_event.is_set():
                    # Shutdown grace period expired; report what is lost.
                    print(
                        f"[LIVE] crash_alert {alert_id} NOT delivered "
                        f"({self.alert_error})"
                    )
                    self.alert_q.task_done()
                    pending = None
                    continue

                print(
                    f"[LIVE] crash_alert {alert_id} not acknowledged "
                    f"({self.alert_error}); retrying in {backoff:.2f}s"
                )
                self.alert_stop_event.wait(backoff)
                backoff = min(backoff * 2, ALERT_RETRY_MAX_S)

        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass

    def close(self):
        # Give undelivered crash alerts a bounded window to reach the backend
        # before anything else shuts down.
        deadline = time.monotonic() + ALERT_CLOSE_GRACE_S
        while self.alert_q.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.05)
        self.alert_stop_event.set()
        self.alert_thread.join(timeout=ALERT_ACK_TIMEOUT_S * 2 + 1.0)

        # Drain everything that was already accepted by the transport queues,
        # then stop the worker. No camera queue is allowed to be abandoned.
        try:
            self.reliable_q.join()
            self.q.join()
            for q in self.camera_queues.values():
                q.join()
        except Exception:
            pass
        self.stop_event.set()
        self.thread.join(timeout=10.0)
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass


class MultimodalEvidence:
    """
    Integrated GPS + IMU/Gyroscope + RFID + ANPR/video evidence manager.

    This class does not control vehicles and does not change vehicle physics.
    It attaches observation sensors, logs raw observations, invokes the
    existing IMU crash model, generates simulated RFID reads, and publishes
    synchronized live evidence.
    """

    def __init__(self, world, vehicles, junctions, model_path):
        self.world = world
        self.vehicles = vehicles
        self.junctions = junctions
        self.model_path = model_path
        # New crash model: the rules' trigger probability (see NEW_CRASH_MODEL_FILE)
        sys.path.insert(0, os.path.join(NEW_CRASH_MODEL_DIR, "src"))
        from live_trigger import LiveCrashTrigger
        self.crash_trigger = LiveCrashTrigger(NEW_CRASH_MODEL_FILE)
        print(f"[CRASH MODEL] new Stage 1 model {NEW_CRASH_MODEL_FILE} "
              f"(trigger p >= {CRASH_CANDIDATE_MIN_PROB}, partner p >= {IMU_PARTNER_MIN_PROB})", flush=True)

        os.makedirs(MULTIMODAL_OUT_DIR, exist_ok=True)

        self.states = {}
        self.sensors = []
        self.lock = threading.Lock()
        self.event_seq = 0

        self.imu_queue = queue.Queue(maxsize=100000)
        self.imu_stop = False
        self.imu_worker = threading.Thread(
            target=self._imu_worker,
            name="imu-model-worker",
            daemon=False,
        )

        self.publisher = LiveEvidencePublisher(LIVE_WS_URL)

        # Per-junction live-stream throttle state (see publish_camera_frame).
        self._last_camera_publish = {1: None, 2: None, 3: None}

        self.rfid_last = {}
        self.rfid_seen = {}
        self.junction_entry_callback = None   # S10: fn(name, junction_id, t) on reader-field entry

        self.crash_alerted = set()
        self.crash_reference = {}
        self.pending_pair_candidates = deque(maxlen=256)
        self.confirmed_collision_pairs = set()
        # pair -> sim time of its last confirmed crash (dedupes one crash's
        # repeated candidates; a later crash of the same pair is new)
        self.pair_last_event = {}

        self.imu_csv = self._csv(
            "imu_raw_readings.csv",
            [
                "timestamp_sim", "frame", "vehicle_id", "plate_number", "epc",
                "ax_g", "ay_g", "az_g",
                "gx_deg_s", "gy_deg_s", "gz_deg_s",
                "speed_kmh"
            ],
        )

        # Complete raw IMU archive for every A-H vehicle.
        # Observation-only: does not change detection/control/physics.
        self.all_vehicle_imu_csv = self._csv(
            "imu_all_vehicles_raw_readings.csv",
            [
                "timestamp_sim", "frame", "vehicle_id", "plate_number", "epc",
                "ax_g", "ay_g", "az_g",
                "gx_deg_s", "gy_deg_s", "gz_deg_s",
                "speed_kmh"
            ],
        )

        self.gps_csv = self._csv(
            "gps_raw_readings.csv",
            [
                "timestamp_sim", "frame", "vehicle_id", "plate_number", "epc",
                "latitude", "longitude", "altitude",
                "speed_kmh", "heading_deg",
                "world_x", "world_y", "world_z"
            ],
        )

        # Legacy per-read csv (only opened when realistic mode is off).
        self.rfid_csv = None if RFID_REALISTIC_MODE else self._csv(
            "rfid_readings.csv",
            [
                "timestamp_sim", "event_id", "junction_id", "reader_id",
                "vehicle_id", "plate_number", "epc",
                "timestamp_reader", "distance_m", "speed_kmh",
                "confidence", "status"
            ],
        )

        # REALISTIC RFID MODE: the reader model owns the stream; ground truth
        # goes to its own file (evaluation only, never published).
        self.rfid_model = None
        self.rfid_truth_csv = None
        if RFID_REALISTIC_MODE:
            reader_positions = {
                f"J{junction_id:02d}": (
                    float(junction.bounding_box.location.x),
                    float(junction.bounding_box.location.y),
                )
                for junction_id, junction in self.junctions.items()
            }
            self.rfid_model = RfidReaderModel(
                cfg=RfidConfig.from_env(),
                junction_locations=reader_positions,
            )
            self.rfid_csv = CsvSink(
                os.path.join(MULTIMODAL_OUT_DIR, RFID_REPORTS_CSV),
                [
                    "run_id", "seq", "reader_id", "junction_id", "antenna_id",
                    "epc", "rssi_dbm", "tag_seen_count", "first_seen_ts",
                    "last_seen_ts", "timestamp_sim", "frame",
                ],
            )
            self.rfid_truth_csv = CsvSink(
                os.path.join(MULTIMODAL_OUT_DIR, RFID_GROUND_TRUTH_CSV),
                GROUND_TRUTH_FIELDS,
            )
            with open(os.path.join(MULTIMODAL_OUT_DIR, "rfid_reader_positions.json"),
                      "w", encoding="utf-8") as fh:
                # Positions the model ACTUALLY uses (RFID_READER_POSITIONS_FILE
                # override and antenna circle applied), not the junction centres.
                json.dump({
                    "run_id": self.rfid_model.run_id,
                    "readers": {
                        jid: {"reader_id": self.rfid_model.reader_id(jid),
                              "x": self.rfid_model.reader_position(jid)[0],
                              "y": self.rfid_model.reader_position(jid)[1]}
                        for jid in reader_positions
                    },
                    "antennas": self.rfid_model.antennas,
                    "junction_centres": {
                        jid: {"x": xy[0], "y": xy[1]}
                        for jid, xy in reader_positions.items()
                    },
                    "config": self.rfid_model.cfg.as_dict(),
                }, fh, indent=2, default=str)
            print(
                f"[RFID] realistic mode ON: v2 tag reports, run_id="
                f"{self.rfid_model.run_id}, readers="
                + ", ".join(f"{a['reader_id']}@({a['x']:.1f},{a['y']:.1f})"
                            for a in self.rfid_model.antennas),
                flush=True,
            )
        else:
            print("[RFID] realistic mode OFF: legacy per-read stream", flush=True)

        self.detection_csv = self._csv(
            "imu_detection_results.csv",
            [
                "timestamp_sim", "frame", "vehicle_id", "plate_number", "epc",
                "crash_probability", "status", "is_crash",
                "speed_kmh", "latency_ms",
                "g_force_peak", "jerk_peak", "rotational_shock"
            ],
        )

        self.alert_csv = self._csv(
            "crash_alerts.csv",
            [
                "timestamp_sim", "frame", "alert_id", "vehicle_id",
                "plate_number", "epc", "status", "crash_probability",
                "gps_latitude", "gps_longitude", "gps_altitude",
                "world_x", "world_y", "world_z",
                "nearest_vehicle_id", "nearest_plate", "pair_distance_m",
                "relative_speed_kmh", "peak_relative_speed_kmh",
                "closing_distance_m", "post_separation_m", "association_score",
                "collision_confirmed"
            ],
        )

        self.pair_csv = self._csv(
            "collision_pair_associations.csv",
            [
                "timestamp_sim", "frame", "event_id", "candidate_vehicle_id",
                "candidate_plate", "partner_vehicle_id", "partner_plate",
                "candidate_probability", "candidate_status", "distance_m",
                "relative_speed_kmh", "peak_relative_speed_kmh",
                "peak_relative_speed_timestamp", "past_distance_m", "future_distance_m",
                "closing_distance_m", "post_separation_m", "approaching",
                "continued_separation", "candidate_pre_speed_kmh", "partner_pre_speed_kmh",
                "both_moving_before_event", "near_contact", "high_relative_motion",
                "hard_gate", "score", "decision", "event_timestamp",
                "gps_timestamp_candidate", "gps_timestamp_partner", "contact_gap_m"
            ],
        )

        self.timeline_csv = self._csv(
            "multimodal_timeline.csv",
            [
                "timestamp_sim", "frame", "event_id", "event_type",
                "vehicle_id", "plate_number", "epc", "junction_id",
                "source", "confidence", "speed_kmh", "details_json"
            ],
        )

        self.timeline_jsonl = open(
            os.path.join(
                MULTIMODAL_OUT_DIR,
                "live_evidence_stream.jsonl",
            ),
            "a",
            encoding="utf-8",
        )

        for name, vehicle in vehicles.items():
            epc = self._epc_for(name)
            self.states[name] = {
                "vehicle": vehicle,
                "plate": PLATE_NUMBERS.get(name, name),
                "epc": epc,
                "detector": IMUCrashDetectorV2(
                    model_path,
                    sampling_rate=IMU_SAMPLING_RATE,
                ),
                "imu_samples": 0,
                "gps_samples": 0,
                "rfid_reads": 0,
                "max_crash_probability": 0.0,
                "crash_confirmed": False,
                "collision_involved": False,
                "first_crash_timestamp": None,
                "last_gps": None,
                "crash_gps": None,
                "post_crash_distance_m": 0.0,
                "post_crash_speed_kmh": 0.0,
                "escape_confirmed": False,
                "imu_inference_enabled_at": None,
                "imu_warmup_complete": False,
                "gps_history": deque(maxlen=240),
                # Static vehicle size (bounding box) for the footprint-gap contact test.
                "footprint": self._footprint_of(vehicle),
                # Recent model outputs are retained for temporal cross-vehicle
                # IMU corroboration.  This is evidence only; it never controls
                # CARLA vehicle physics.
                "imu_evidence_history": deque(maxlen=32),
                # (timestamp, |a - g|) of every IMU sample, last 20 s: the candidate's own crash shock
                "dyn_history": deque(maxlen=400),
                "last_imu_candidate": None,
                "last_pair_check_timestamp": None,
                "last_pair_confirmed_timestamp": None,
                "collision_partner": None,
            }

        # Each car's real size (bounding box), so offline replays stop using the 4.6 x 2.0 m
        # DEFAULT_FOOTPRINT (that default caused the run_43 D-E replay miss).
        with open(os.path.join(MULTIMODAL_OUT_DIR, "vehicle_footprints.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["vehicle_id", "type_id", "half_length_m", "half_width_m", "half_height_m",
                        "center_offset_x_m", "center_offset_y_m"])
            for name, state in self.states.items():
                v = state["vehicle"]
                try:
                    ez = float(v.bounding_box.extent.z)
                except Exception:
                    ez = float("nan")
                ex, ey, cx, cy = state["footprint"]
                w.writerow([name, getattr(v, "type_id", ""), f"{ex:.4f}", f"{ey:.4f}", f"{ez:.4f}",
                            f"{cx:.4f}", f"{cy:.4f}"])

    def _csv(self, filename, fields):
        return CSVWriter(
            os.path.join(MULTIMODAL_OUT_DIR, filename),
            fields,
        )

    def _epc_for(self, name):
        # Stable EPC per simulated vehicle, independent of the plate.
        index = VEHICLE_IDS.index(name) + 1
        return f"E2000017221101{index:02X}{(0xA0B0 + index):04X}"

    def _event_id(self):
        with self.lock:
            self.event_seq += 1
            return f"MM-{self.event_seq:09d}"

    def start(self):
        bp_lib = self.world.get_blueprint_library()

        imu_bp = bp_lib.find("sensor.other.imu")
        imu_bp.set_attribute(
            "sensor_tick",
            str(IMU_SENSOR_TICK),
        )

        gnss_bp = bp_lib.find("sensor.other.gnss")
        gnss_bp.set_attribute(
            "sensor_tick",
            str(GNSS_SENSOR_TICK),
        )

        self.imu_worker.start()

        for name, state in self.states.items():
            vehicle = state["vehicle"]

            imu = self.world.spawn_actor(
                imu_bp,
                carla.Transform(),
                attach_to=vehicle,
                attachment_type=carla.AttachmentType.Rigid,
            )
            state["imu_sensor"] = imu
            self.sensors.append(imu)
            imu.listen(self._make_imu_callback(name))

            gnss = self.world.spawn_actor(
                gnss_bp,
                carla.Transform(),
                attach_to=vehicle,
                attachment_type=carla.AttachmentType.Rigid,
            )
            state["gnss_sensor"] = gnss
            self.sensors.append(gnss)
            gnss.listen(self._make_gnss_callback(name))

        print(
            f"[MULTIMODAL] GPS + IMU/GYRO attached to "
            f"{len(self.states)} vehicles at the same time"
        )
        print(
            f"[MULTIMODAL] IMU={IMU_SAMPLING_RATE}Hz "
            f"GNSS={1.0/GNSS_SENSOR_TICK:.0f}Hz"
        )
        print(
            "[MULTIMODAL] RFID readers: "
            + ", ".join(
                f"J{j}:RFID_J{j:02d}_01"
                for j in sorted(self.junctions)
            )
        )

        if LIVE_WS_URL:
            print(
                f"[LIVE WS] endpoint configured: {LIVE_WS_URL}"
            )
            print("[LIVE WS] camera_frame vehicle boxes: ON "
                  "(optional 'vehicles' field for plate association)")
        else:
            print(
                "[LIVE WS] no endpoint configured; "
                "complete live evidence is still written to JSONL/CSV"
            )

    def _speed(self, vehicle):
        v = vehicle.get_velocity()
        return math.sqrt(
            v.x * v.x + v.y * v.y + v.z * v.z
        ) * 3.6

    def _make_imu_callback(self, name):
        def callback(measurement):
            state = self.states[name]
            vehicle = state["vehicle"]

            try:
                ax = measurement.accelerometer.x / 9.80665
                ay = measurement.accelerometer.y / 9.80665
                az = measurement.accelerometer.z / 9.80665

                gx = math.degrees(measurement.gyroscope.x)
                gy = math.degrees(measurement.gyroscope.y)
                gz = math.degrees(measurement.gyroscope.z)

                speed = self._speed(vehicle)
                timestamp = float(measurement.timestamp)
                frame = int(measurement.frame)

                state["imu_samples"] += 1

                self.imu_csv.write({
                    "timestamp_sim": f"{timestamp:.6f}",
                    "frame": frame,
                    "vehicle_id": name,
                    "plate_number": state["plate"],
                    "epc": state["epc"],
                    "ax_g": f"{ax:.8f}",
                    "ay_g": f"{ay:.8f}",
                    "az_g": f"{az:.8f}",
                    "gx_deg_s": f"{gx:.6f}",
                    "gy_deg_s": f"{gy:.6f}",
                    "gz_deg_s": f"{gz:.6f}",
                    "speed_kmh": f"{speed:.6f}",
                })

                # Store the same raw sample in the explicit A-H archive.
                self.all_vehicle_imu_csv.write({
                    "timestamp_sim": f"{timestamp:.6f}",
                    "frame": frame,
                    "vehicle_id": name,
                    "plate_number": state["plate"],
                    "epc": state["epc"],
                    "ax_g": f"{ax:.8f}",
                    "ay_g": f"{ay:.8f}",
                    "az_g": f"{az:.8f}",
                    "gx_deg_s": f"{gx:.6f}",
                    "gy_deg_s": f"{gy:.6f}",
                    "gz_deg_s": f"{gz:.6f}",
                    "speed_kmh": f"{speed:.6f}",
                })

                self.publisher.publish({
                    "type": "imu_reading",
                    "timestamp_sim": timestamp,
                    "frame": frame,
                    "vehicle_id": name,
                    "plate_number": state["plate"],
                    "epc": state["epc"],
                    "accelerometer_g": {
                        "x": ax, "y": ay, "z": az
                    },
                    "gyroscope_deg_s": {
                        "x": gx, "y": gy, "z": gz
                    },
                    "speed_kmh": speed,
                })

                try:
                    self.imu_queue.put_nowait(
                        (
                            name,
                            ax, ay, az,
                            gx, gy, gz,
                            speed,
                            timestamp,
                            frame,
                        )
                    )
                except queue.Full:
                    pass

            except Exception as exc:
                self._error(
                    "IMU_CALLBACK",
                    name,
                    exc,
                )

        return callback

    def _gps_sample_near(self, vehicle_name, timestamp, tolerance=GPS_PAIR_TIME_TOLERANCE_S):
        history = list(self.states[vehicle_name]["gps_history"])
        if not history:
            return None
        best = min(history, key=lambda g: abs(g["timestamp"] - timestamp))
        if abs(best["timestamp"] - timestamp) > tolerance:
            return None
        return best

    @staticmethod
    def _footprint_of(vehicle):
        try:
            bb = vehicle.bounding_box
            return (float(bb.extent.x), float(bb.extent.y),
                    float(bb.location.x), float(bb.location.y))
        except Exception:
            return DEFAULT_FOOTPRINT

    def _footprint_gap_m(self, a_name, a_gps, b_name, b_gps):
        return footprint_gap_m(
            a_gps, self.states[a_name].get("footprint", DEFAULT_FOOTPRINT),
            b_gps, self.states[b_name].get("footprint", DEFAULT_FOOTPRINT),
        )

    def _queues_pair_check(self, probability, status, features, impact_signature):
        """IMU first gate: the model flags a candidate with an impact signature, OR a
        strong physical shock (>= IMU_PHYSICAL_TRIGGER_G plus a second channel)."""
        model_candidate = (
            probability >= CRASH_CANDIDATE_MIN_PROB
            and status in ("IMU_IMPACT_CANDIDATE", "IMU_HIGH_CANDIDATE")
            and impact_signature
        )
        physical = (
            impact_signature
            and float(features.get("g_force_peak", 0.0)) >= IMU_PHYSICAL_TRIGGER_G
        )
        return model_candidate or physical, physical and not model_candidate

    @staticmethod
    def _gps_distance_m(a, b):
        # CARLA world coordinates are the authoritative simulated geometry for
        # association. Latitude/longitude are retained in the evidence record.
        return math.hypot(a["x"] - b["x"], a["y"] - b["y"])

    @staticmethod
    def _velocity_xy(gps):
        # CARLA yaw: 0 deg points +X; 90 deg points +Y.
        speed_mps = float(gps["speed_kmh"]) / 3.6
        heading = math.radians(float(gps["heading_deg"]))
        return speed_mps * math.cos(heading), speed_mps * math.sin(heading)

    def _relative_speed_kmh(self, a, b):
        avx, avy = self._velocity_xy(a)
        bvx, bvy = self._velocity_xy(b)
        return math.hypot(avx - bvx, avy - bvy) * 3.6

    def _max_closing_speed_kmh(self, candidate_name, partner_name, event_t):
        """Max closing speed (relative velocity along the centre-to-centre line,
        + when approaching) over the last GPS_CLOSING_SPEED_WINDOW_S before contact.
        Taken from how fast the centre distance shrinks between GPS samples ~0.2 s
        apart, not from speed x heading: a reversing car moves against its heading."""
        track = []
        for c in list(self.states[candidate_name]["gps_history"]):
            if not event_t - GPS_CLOSING_SPEED_WINDOW_S - 0.25 <= c["timestamp"] <= event_t:
                continue
            p = self._gps_sample_near(partner_name, c["timestamp"], tolerance=0.10)
            if p is not None:
                track.append((c["timestamp"], self._gps_distance_m(c, p)))
        best = None
        j = 0
        for t, d in track:
            if t < event_t - GPS_CLOSING_SPEED_WINDOW_S:
                continue
            while j + 1 < len(track) and track[j + 1][0] <= t - 0.2:
                j += 1
            t0, d0 = track[j]
            if t - t0 < 0.1:
                continue
            v = (d0 - d) / (t - t0) * 3.6
            best = v if best is None else max(best, v)
        return 0.0 if best is None else best

    def _speed_loss_kmh(self, vehicle_name, timestamp):
        """Largest speed drop within SINGLE_VEHICLE_LOSS_WINDOW_S around an event."""
        samples = [g for g in list(self.states[vehicle_name]["gps_history"])
                   if timestamp - 1.5 <= g["timestamp"] <= timestamp + 1.5]
        loss = 0.0
        for i, a in enumerate(samples):
            for b in samples[i + 1:]:
                if b["timestamp"] - a["timestamp"] > SINGLE_VEHICLE_LOSS_WINDOW_S:
                    break
                loss = max(loss, float(a["speed_kmh"]) - float(b["speed_kmh"]))
        return loss

    def _vehicle_affected(self, vehicle_name, event_t):
        """A car really hit at event_t was standing still or its speed jumped."""
        history = list(self.states[vehicle_name]["gps_history"])
        speeds = [
            float(g["speed_kmh"]) for g in history
            if event_t - 0.5 <= g["timestamp"] <= event_t + GPS_POST_IMPACT_LOOKAHEAD_S + 0.4
        ]
        # Standing still just BEFORE contact also counts: a stopped car that is
        # pushed to a few km/h is neither "still stopped" nor "a 5 km/h jump"
        # (run_41 A-E).
        before = [float(g["speed_kmh"]) for g in history
                  if event_t - 1.0 <= g["timestamp"] <= event_t - 0.1]
        return bool(speeds) and (
            max(speeds) <= GPS_PARTNER_PRE_SPEED_MIN_KMH
            or (bool(before) and max(before) <= GPS_PARTNER_PRE_SPEED_MIN_KMH)
            or max(speeds) - min(speeds) >= IMU_IMPACT_SPEED_CHANGE_MIN_KMH
        )

    def _min_gap_to_others_m(self, vehicle_name, timestamp):
        """Smallest footprint gap to any other car around an event that could have
        been hit (stopped, or its speed jumped). A car that drives past at a steady
        speed while this one spins into a wall is not a partner. None if no GPS."""
        own = [g for g in list(self.states[vehicle_name]["gps_history"])
               if abs(g["timestamp"] - timestamp) <= GPS_PAIR_TIME_TOLERANCE_S]
        best = None
        for other in self.states:
            if other == vehicle_name or not self._vehicle_affected(other, timestamp):
                continue
            for c in own:
                p = self._gps_sample_near(other, c["timestamp"], tolerance=0.10)
                if p is None:
                    continue
                gap = self._footprint_gap_m(vehicle_name, c, other, p)
                best = gap if best is None else min(best, gap)
        return best

    def _single_vehicle_crash(self, candidate):
        """Single-vehicle crash: IMU spike >= SINGLE_VEHICLE_G_MIN, speed loss
        >= SINGLE_VEHICLE_SPEED_LOSS_KMH within 1 s, no car within contact gap.
        Returns (speed_loss_kmh, min_gap_m) when it is one, else None."""
        name, t = candidate["vehicle"], candidate["timestamp"]
        # The shock may land in the NEXT 1 s IMU window, which the per-vehicle
        # pair-check cooldown does not queue: use the strongest one up to 1.5 s on.
        evidence = list(self.states[name]["imu_evidence_history"])
        g = max([float(candidate.get("features", {}).get("g_force_peak", 0.0))] + [
            float(e["g_force_peak"]) for e in evidence if t <= e["timestamp"] <= t + 1.5])
        if g < SINGLE_VEHICLE_G_MIN:
            return None
        # Soon after this car's confirmed crash, its IMU window peak lingers
        # (run_39: a 9.5 g "single-vehicle" alert 3.5 s after A-C). Accept only a
        # NEW, stronger shock (run_40: F hit a pole 2.4 s after being side-swiped).
        last = self.states[name].get("last_pair_confirmed_timestamp")
        if last is not None and abs(t - last) < SINGLE_VEHICLE_AFTER_CRASH_S:
            g_crash = max([0.0] + [float(e["g_force_peak"]) for e in evidence
                                   if last - 1.0 <= e["timestamp"] <= last + 1.5])
            if g <= g_crash + 0.5:
                return None
        loss = self._speed_loss_kmh(name, t)
        if loss < SINGLE_VEHICLE_SPEED_LOSS_KMH:
            return None
        if g < SINGLE_VEHICLE_FIRM_G and min(
                [float(x["speed_kmh"]) for x in list(self.states[name]["gps_history"])
                 if t - 1.0 <= x["timestamp"] <= t + SINGLE_VEHICLE_STOP_WINDOW_S] or [99.0]
        ) > SINGLE_VEHICLE_STOP_KMH:
            return None
        gap = self._min_gap_to_others_m(name, t)
        # v1.4.1: a car within SYNC_MAX_GAP_M at this car's own crash shock no longer DROPS the
        # alert (run_45 A-C at 81.4 s was lost by v1.4): with no confirmed pair it is reported as
        # "single-vehicle or unknown partner", noted below.
        ts = self._sync_shock_t(name, t)
        close = [o for o in self.states if o != name and ts is not None
                 and (gg := self._gap_near(name, o, ts)) is not None and gg <= SYNC_MAX_GAP_M]
        if close:
            print(f"[COLLISION-NOTE] {name} t={t:.2f}s: no confirmed pair, but {','.join(close)} within "
                  f"{SYNC_MAX_GAP_M} m at its shock -> reported as single-vehicle or unknown partner", flush=True)
        return loss, gap, g

    # ---- v1.4 sync contact rule ------------------------------------------------------------
    def _impact_peak(self, name, t0, t1):
        best = (None, 0.0)
        for ts, a in list(self.states[name]["dyn_history"]):
            if t0 <= ts <= t1 and a > best[1]:
                best = (ts, a)
        return best

    def _sync_shock_t(self, name, t):
        """This car's crash shock near an alert: its largest |a| in [t - SYNC_BACK_S, t + 0.6 s]."""
        return self._impact_peak(name, t - SYNC_BACK_S, t + GPS_PAIR_TIME_TOLERANCE_S)[0]

    def _gap_near(self, a, b, t, half=0.25):
        """Smallest footprint gap between a and b within +-half s of t (None without GPS)."""
        best = None
        for c in list(self.states[a]["gps_history"]):
            if abs(c["timestamp"] - t) > half:
                continue
            p = self._gps_sample_near(b, c["timestamp"], tolerance=0.10)
            if p is not None:
                g = self._footprint_gap_m(a, c, b, p)
                best = g if best is None else min(best, g)
        return best

    def _sync_ok(self, name, partner, t):
        ts = self._sync_shock_t(name, t)
        g = self._gap_near(name, partner, ts) if ts is not None else None
        return g is not None and g <= SYNC_MAX_GAP_M

    def _max_speed_kmh(self, vehicle_name, t_from, t_to):
        return max(
            (float(g["speed_kmh"]) for g in list(self.states[vehicle_name]["gps_history"])
             if t_from <= g["timestamp"] <= t_to),
            default=0.0,
        )

    @staticmethod
    def _speed_at(gps):
        return float(gps.get("speed_kmh", 0.0))

    def _pre_event_sample(self, vehicle_name, event_t):
        return self._gps_sample_near(
            vehicle_name,
            event_t - GPS_APPROACH_LOOKBACK_S,
            tolerance=0.45,
        )

    def _closing_distance_m(self, candidate_name, partner_name, timestamp):
        a_now = self._gps_sample_near(candidate_name, timestamp)
        b_now = self._gps_sample_near(partner_name, timestamp)
        if a_now is None or b_now is None:
            return None, None
        now_d = self._gps_distance_m(a_now, b_now)

        past_t = timestamp - GPS_APPROACH_LOOKBACK_S
        a_past = self._gps_sample_near(candidate_name, past_t, tolerance=0.45)
        b_past = self._gps_sample_near(partner_name, past_t, tolerance=0.45)
        if a_past is None or b_past is None:
            return now_d, None
        past_d = self._gps_distance_m(a_past, b_past)
        return now_d, past_d - now_d

    def _impact_signature(self, features, state, timestamp, name):
        """Return True only for a physically meaningful IMU shock.

        The ML probability alone is not enough.  This prevents a stationary
        nearby vehicle from becoming a collision partner merely because another
        vehicle received a moderate classifier score.
        """
        g_peak = float(features.get("g_force_peak", 0.0))
        jerk_peak = float(features.get("jerk_peak", 0.0))
        rotational = float(features.get("rotational_shock", 0.0))

        # Any two strong shock channels are sufficient.
        strong_channels = sum([
            g_peak >= IMU_IMPACT_G_MIN,
            jerk_peak >= IMU_IMPACT_JERK_MIN,
            rotational >= IMU_IMPACT_ROTATIONAL_MIN,
        ])
        if strong_channels >= 2:
            return True

        # A large speed discontinuity around the model event is an additional
        # impact signature.  Use GPS history rather than changing sensor data.
        history = state.get("gps_history")
        if history:
            past = self._gps_sample_near(
                name,
                timestamp - 0.75,
                tolerance=0.20,
            )
            current = self._gps_sample_near(
                name,
                timestamp,
                tolerance=0.20,
            )
            if past is not None and current is not None:
                if abs(float(past.get("speed_kmh", 0.0)) -
                       float(current.get("speed_kmh", 0.0))) >= IMU_IMPACT_SPEED_CHANGE_MIN_KMH:
                    return True

        return False

    def _recent_partner_imu_evidence(self, partner_name, timestamp):
        """Return strongest crash-like partner IMU evidence near an event."""
        history = list(self.states[partner_name].get("imu_evidence_history") or ())
        if not history:
            return None

        best = None
        best_score = -1.0
        for e in history:
            dt = abs(float(e["timestamp"]) - float(timestamp))
            if dt > max(IMU_PARTNER_LOOKBACK_S, IMU_PARTNER_LOOKAHEAD_S):
                continue
            p = float(e["probability"])
            g = float(e["g_force_peak"])
            j = float(e["jerk_peak"])
            r = float(e["rotational_shock"])

            channels = int(g >= IMU_IMPACT_G_MIN) + int(
                j >= IMU_IMPACT_JERK_MIN
            ) + int(r >= IMU_IMPACT_ROTATIONAL_MIN)

            # Partner evidence must itself be meaningful.  Probability is
            # combined with physical shock channels.
            if p < IMU_PARTNER_MIN_PROB or channels < 2:
                continue

            score = channels * 2.0 + p - dt
            if score > best_score:
                best_score = score
                best = dict(e)

        return best

    def _find_collision_partner(self, candidate_name, timestamp, probability, status, frame,
                                physical=False, candidate_g=0.0):
        """IMU-first, temporally synchronized multimodal collision association.

        Primary rule:
          IMU candidate -> synchronized partner IMU evidence -> GPS contact.

        GPS alone can never create a collision event.  Contact is the gap
        between the two vehicle footprints (GPS pose + bounding box).  A
        single-IMU fallback needs a high model probability or a strong
        physical shock (physical=True: queued by IMU_PHYSICAL_TRIGGER_G).
        """
        if not physical:
            if probability < CRASH_CANDIDATE_MIN_PROB:
                return None
            if status not in ("IMU_IMPACT_CANDIDATE", "IMU_HIGH_CANDIDATE"):
                return None

        candidate_history = list(self.states[candidate_name]["gps_history"])
        if not candidate_history:
            return None

        window_start = timestamp - GPS_APPROACH_LOOKBACK_S
        window_end = timestamp + GPS_PAIR_TIME_TOLERANCE_S
        candidate_samples = [
            g for g in candidate_history
            if window_start <= g["timestamp"] <= window_end
        ]
        if not candidate_samples:
            return None

        ranked = []
        for partner_name in self.states:
            if partner_name == candidate_name:
                continue
            partner_history = list(self.states[partner_name]["gps_history"])
            if not partner_history:
                continue

            best = None
            max_relative_speed = 0.0
            max_relative_speed_timestamp = None

            for c in candidate_samples:
                p = self._gps_sample_near(
                    partner_name,
                    c["timestamp"],
                    tolerance=GPS_PAIR_TIME_TOLERANCE_S,
                )
                if p is None:
                    continue

                distance = self._gps_distance_m(c, p)
                gap = self._footprint_gap_m(candidate_name, c, partner_name, p)
                relative_speed = self._relative_speed_kmh(c, p)

                if relative_speed > max_relative_speed:
                    max_relative_speed = relative_speed
                    max_relative_speed_timestamp = c["timestamp"]

                if gap > GPS_PAIR_MAX_GAP_M:
                    continue

                if best is None or (gap, distance) < (best["gap_m"], best["distance_m"]):
                    best = {
                        "candidate_gps": c,
                        "partner_gps": p,
                        "distance_m": distance,
                        "gap_m": gap,
                        "relative_speed_kmh": relative_speed,
                    }

            if best is None:
                continue

            event_t = best["candidate_gps"]["timestamp"]
            past_t = event_t - GPS_APPROACH_LOOKBACK_S
            future_t = event_t + GPS_POST_IMPACT_LOOKAHEAD_S

            c_past = self._gps_sample_near(candidate_name, past_t, tolerance=0.45)
            p_past = self._gps_sample_near(partner_name, past_t, tolerance=0.45)
            c_future = self._gps_sample_near(candidate_name, future_t, tolerance=0.55)
            p_future = self._gps_sample_near(partner_name, future_t, tolerance=0.55)

            if c_past is None or p_past is None:
                continue

            past_distance = self._gps_distance_m(c_past, p_past)
            future_distance = (
                self._gps_distance_m(c_future, p_future)
                if c_future is not None and p_future is not None else None
            )

            # Closing / separation are measured footprint to footprint as well.
            past_gap = self._footprint_gap_m(candidate_name, c_past, partner_name, p_past)
            future_gap = (
                self._footprint_gap_m(candidate_name, c_future, partner_name, p_future)
                if c_future is not None and p_future is not None else None
            )
            closing = past_gap - best["gap_m"]
            post_separation = (
                future_gap - best["gap_m"]
                if future_gap is not None else None
            )

            candidate_pre_speed = self._speed_at(c_past)
            partner_pre_speed = self._speed_at(p_past)

            # The partner may already be braking/stopping because of the
            # collision.  Requiring both vehicles to exceed 6 km/h was the
            # reason the real A-B event was rejected.  The primary candidate
            # must be moving; the partner only needs demonstrable pre-event
            # motion.
            primary_moving = candidate_pre_speed >= GPS_PRIMARY_PRE_SPEED_MIN_KMH
            partner_was_moving = partner_pre_speed >= GPS_PARTNER_PRE_SPEED_MIN_KMH
            # Either car may be the stationary one (rear-end into a stopped car,
            # or the stopped car's IMU is the one that fired). Use the highest
            # speed over the whole approach window, not one sample: a car that
            # pulls away from a stop and hits the car ahead is slow at the
            # look-back instant but fast at contact.
            either_moving = max(
                self._max_speed_kmh(candidate_name, past_t, event_t),
                self._max_speed_kmh(partner_name, past_t, event_t),
            ) >= GPS_EITHER_PRE_SPEED_MIN_KMH

            approaching = closing >= GPS_CLOSING_COLLISION_MIN_M
            closing_speed = self._max_closing_speed_kmh(candidate_name, partner_name, event_t)
            closing_fast = closing_speed >= GPS_CLOSING_SPEED_MIN_KMH
            continued_separation = (
                post_separation is not None
                and post_separation >= GPS_MIN_POST_SEPARATION_M
            )
            near_contact = best["gap_m"] <= GPS_CONTACT_GAP_M
            high_relative_motion = max_relative_speed >= GPS_RELATIVE_SPEED_COLLISION_MIN_KMH
            strong_imu = probability >= CRASH_CANDIDATE_HIGH_PROB
            strong_primary = (
                probability >= SINGLE_IMU_HIGH_PROB
                or candidate_g >= SINGLE_IMU_STRONG_G
            )

            partner_imu = self._recent_partner_imu_evidence(
                partner_name, event_t
            )
            dual_imu = partner_imu is not None

            # Normal-confidence collision:
            #   1) primary IMU candidate
            #   2) partner also has crash-like IMU evidence in the same window
            #   3) footprint contact (gap <= GPS_CONTACT_GAP_M)
            #   4) at least one vehicle was moving immediately before the event
            #   5) closing speed >= GPS_CLOSING_SPEED_MIN_KMH (relative speed alone
            #      is high for cars passing in the next lane without touching)
            # Closing speed is waived only when BOTH IMUs fired and the bodies
            # actually overlap: a parallel side-swipe has ~0 closing speed
            # (run_40 A-F: 0.27 km/h, gap 0.00 m). Near passes never overlap.
            dual_imu_gate = (
                dual_imu
                and near_contact
                and either_moving
                and (closing_fast or best["gap_m"] <= 0.0)
            )

            # A real vehicle-vehicle impact also shows on the partner: it was
            # standing (the car that gets rear-ended) or its speed changed
            # abruptly. A car that just drives past while the candidate hits a
            # pole or wall keeps its speed.
            partner_affected = self._vehicle_affected(partner_name, event_t)

            # Single-IMU fallback: high model probability or a strong physical
            # shock, still with footprint contact, a partner effect and the
            # bodies CLOSING (two cars pulling away side by side also have
            # relative motion, but they separate).
            single_imu_gate = (
                strong_primary
                and near_contact
                and either_moving
                and partner_affected
                and closing_fast
            )

            hard_gate = dual_imu_gate or single_imu_gate

            score = 0
            score += 2 if dual_imu else 0
            score += 2 if near_contact else 0
            score += 2 if either_moving else 0
            score += 1 if approaching else 0
            score += 1 if high_relative_motion else 0
            score += 1 if continued_separation else 0
            score += 1 if strong_imu else 0
            score += 2 if single_imu_gate else 0

            ranked.append({
                "partner": partner_name,
                "candidate_gps": best["candidate_gps"],
                "partner_gps": best["partner_gps"],
                "event_timestamp": event_t,
                "distance_m": best["distance_m"],
                "contact_gap_m": best["gap_m"],
                "relative_speed_kmh": best["relative_speed_kmh"],
                "peak_relative_speed_kmh": max_relative_speed,
                "peak_relative_speed_timestamp": max_relative_speed_timestamp,
                "past_distance_m": past_distance,
                "future_distance_m": future_distance,
                "closing_distance_m": closing,
                "closing_speed_kmh": closing_speed,
                "post_separation_m": post_separation,
                "approaching": approaching,
                "continued_separation": continued_separation,
                "candidate_pre_speed_kmh": candidate_pre_speed,
                "partner_pre_speed_kmh": partner_pre_speed,
                "both_moving_before_event": (
                    primary_moving and partner_was_moving
                ),
                "near_contact": near_contact,
                "high_relative_motion": high_relative_motion,
                "strong_imu": strong_imu,
                "partner_imu_evidence": partner_imu,
                "dual_imu": dual_imu,
                "primary_moving": primary_moving,
                "partner_was_moving": partner_was_moving,
                "single_imu_gate": single_imu_gate,
                "hard_gate": hard_gate,
                "score": score,
            })

        if not ranked:
            return None

        ranked.sort(key=lambda x: (-x["hard_gate"], -x["score"], x["contact_gap_m"], x["distance_m"]))
        best = ranked[0]
        best["confirmed"] = bool(
            best["hard_gate"]
            and best["score"] >= GPS_PAIR_CONFIRMATION_SCORE
        )
        return best

    def _record_pair_association(self, candidate_name, timestamp, frame, probability, status, pair):
        partner = pair["partner"]
        event_id = self._event_id()
        decision = "COLLISION_CONFIRMED" if pair["confirmed"] else "PAIR_CANDIDATE"
        self.pair_csv.write({
            "timestamp_sim": f"{timestamp:.6f}",
            "frame": frame,
            "event_id": event_id,
            "candidate_vehicle_id": candidate_name,
            "candidate_plate": self.states[candidate_name]["plate"],
            "partner_vehicle_id": partner,
            "partner_plate": self.states[partner]["plate"],
            "candidate_probability": f"{probability:.8f}",
            "candidate_status": status,
            "distance_m": f"{pair['distance_m']:.4f}",
            "relative_speed_kmh": f"{pair['relative_speed_kmh']:.4f}",
            "peak_relative_speed_kmh": f"{pair.get('peak_relative_speed_kmh', pair['relative_speed_kmh']):.4f}",
            "peak_relative_speed_timestamp": "" if pair.get("peak_relative_speed_timestamp") is None else f"{pair['peak_relative_speed_timestamp']:.6f}",
            "past_distance_m": "" if pair.get("past_distance_m") is None else f"{pair['past_distance_m']:.4f}",
            "future_distance_m": "" if pair.get("future_distance_m") is None else f"{pair['future_distance_m']:.4f}",
            "closing_distance_m": "" if pair["closing_distance_m"] is None else f"{pair['closing_distance_m']:.4f}",
            "post_separation_m": "" if pair.get("post_separation_m") is None else f"{pair['post_separation_m']:.4f}",
            "approaching": int(pair["approaching"]),
            "continued_separation": int(pair.get("continued_separation", False)),
            "candidate_pre_speed_kmh": f"{pair.get('candidate_pre_speed_kmh', 0.0):.4f}",
            "partner_pre_speed_kmh": f"{pair.get('partner_pre_speed_kmh', 0.0):.4f}",
            "both_moving_before_event": int(pair.get("both_moving_before_event", False)),
            "near_contact": int(pair.get("near_contact", False)),
            "high_relative_motion": int(pair.get("high_relative_motion", False)),
            "hard_gate": int(pair.get("hard_gate", False)),
            "score": pair["score"],
            "decision": decision,
            "event_timestamp": f"{pair['event_timestamp']:.6f}",
            "gps_timestamp_candidate": f"{pair['candidate_gps']['timestamp']:.6f}",
            "gps_timestamp_partner": f"{pair['partner_gps']['timestamp']:.6f}",
            "contact_gap_m": f"{pair['contact_gap_m']:.4f}",
        })
        self._timeline(
            timestamp, frame, "COLLISION_PAIR_ASSOCIATION", candidate_name,
            "IMU+GPS", min(1.0, pair["score"] / 5.0),
            candidate_gps_speed := pair["candidate_gps"]["speed_kmh"],
            {
                "partner_vehicle_id": partner,
                "partner_plate": self.states[partner]["plate"],
                "candidate_probability": probability,
                "candidate_status": status,
                "distance_m": pair["distance_m"],
                "relative_speed_kmh": pair["relative_speed_kmh"],
                "peak_relative_speed_kmh": pair.get("peak_relative_speed_kmh"),
                "peak_relative_speed_timestamp": pair.get("peak_relative_speed_timestamp"),
                "past_distance_m": pair.get("past_distance_m"),
                "future_distance_m": pair.get("future_distance_m"),
                "closing_distance_m": pair["closing_distance_m"],
                "post_separation_m": pair.get("post_separation_m"),
                "approaching": pair["approaching"],
                "continued_separation": pair.get("continued_separation", False),
                "candidate_pre_speed_kmh": pair.get("candidate_pre_speed_kmh"),
                "partner_pre_speed_kmh": pair.get("partner_pre_speed_kmh"),
                "both_moving_before_event": pair.get("both_moving_before_event", False),
                "near_contact": pair.get("near_contact", False),
                "high_relative_motion": pair.get("high_relative_motion", False),
                "hard_gate": pair.get("hard_gate", False),
                "score": pair["score"],
                "decision": decision,
                "event_timestamp": pair["event_timestamp"],
            },
        )
        return event_id

    def _imu_worker(self):
        while True:
            if self.imu_stop and self.imu_queue.empty():
                break

            try:
                item = self.imu_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            (
                name,
                ax, ay, az,
                gx, gy, gz,
                speed,
                timestamp,
                frame,
            ) = item

            state = self.states[name]

            try:
                detector = state["detector"]
                detector.set_speed(speed)
                # New crash model: every 20 Hz sample (it keeps its own 2 s windows and warm-up)
                last_gps = state.get("last_gps")
                self.crash_trigger.add_sample(
                    name, timestamp, ax, ay, az, gx, gy, gz, speed,
                    float(last_gps["heading_deg"]) if last_gps else 0.0)
                state["dyn_history"].append(
                    (float(timestamp), math.sqrt(ax * ax + ay * ay + (az - 1.0) ** 2)))

                # Sensor warm-up: preserve raw data, but do not populate the ML
                # feature window until the IMU stream has stabilized.
                if state["imu_inference_enabled_at"] is None:
                    state["imu_inference_enabled_at"] = timestamp + IMU_WARMUP_SECONDS
                    state["imu_warmup_complete"] = False
                    result = None
                elif timestamp < state["imu_inference_enabled_at"]:
                    result = None
                else:
                    if not state["imu_warmup_complete"]:
                        detector.reset()
                        state["imu_warmup_complete"] = True
                        self._timeline(
                            timestamp, frame, "IMU_WARMUP_COMPLETE", name,
                            "IMU", 1.0, speed,
                            {"warmup_seconds": IMU_WARMUP_SECONDS}
                        )

                    # Reject only inference windows with implausible sensor spikes.
                    # Raw values remain untouched in imu_raw_readings.csv.
                    if (
                        max(abs(ax), abs(ay), abs(az)) > IMU_MAX_PLAUSIBLE_G
                        or max(abs(gx), abs(gy), abs(gz)) > IMU_MAX_PLAUSIBLE_GYRO_DEG_S
                    ):
                        result = {
                            "crash_probability": 0.0,
                            "status": "GATE_SENSOR_TRANSIENT",
                            "is_crash": False,
                            "latency_ms": 0.0,
                            "features": {
                                "g_force_peak": math.sqrt(ax*ax + ay*ay + az*az),
                                "jerk_peak": 0.0,
                                "rotational_shock": abs(gx)+abs(gy)+abs(gz),
                            },
                        }
                    else:
                        result = detector.add_sample(
                            ax, ay, az,
                            gx, gy, gz,
                        )

                if result is not None:
                    probability = float(
                        result.get(
                            "crash_probability",
                            0.0,
                        )
                    )
                    status = str(
                        result.get(
                            "status",
                            "UNKNOWN",
                        )
                    )
                    is_crash = bool(
                        result.get(
                            "is_crash",
                            False,
                        )
                    )
                    features = result.get(
                        "features",
                        {},
                    )
                    # The new model's probability replaces the old model's: max over its
                    # windows ending in the last 1 s; candidate status from the unchanged 0.35.
                    probability = self.crash_trigger.probability_at(name, timestamp)
                    status = ("IMU_IMPACT_CANDIDATE" if probability >= CRASH_CANDIDATE_MIN_PROB
                              else "NORMAL")
                    is_crash = False

                    state["max_crash_probability"] = max(
                        state["max_crash_probability"],
                        probability,
                    )

                    # Retain the complete recent IMU model evidence.  This is
                    # later used to determine whether another vehicle experienced
                    # a synchronized crash-like shock.
                    state["imu_evidence_history"].append({
                        "timestamp": timestamp,
                        "frame": frame,
                        "probability": probability,
                        "status": status,
                        "speed_kmh": float(speed),
                        "g_force_peak": float(features.get("g_force_peak", 0.0)),
                        "jerk_peak": float(features.get("jerk_peak", 0.0)),
                        "rotational_shock": float(features.get("rotational_shock", 0.0)),
                    })

                    # IMU is the FIRST gate.  Do not queue every moderate ML
                    # fluctuation.  A candidate must have both sufficient model
                    # probability and an impact-like physical signature.
                    impact_signature = self._impact_signature(features, state, timestamp, name)
                    queue_check, physical_trigger = self._queues_pair_check(
                        probability, status, features, impact_signature
                    )

                    if queue_check:
                        last_pair_check = state.get("last_pair_check_timestamp")
                        if (
                            last_pair_check is None
                            or (timestamp - last_pair_check) >= GPS_PAIR_EVENT_COOLDOWN_S
                        ):
                            self.pending_pair_candidates.append({
                                "vehicle": name,
                                "timestamp": timestamp,
                                "frame": frame,
                                "probability": probability,
                                "status": status,
                                "features": dict(features),
                                "physical": physical_trigger,
                            })
                            state["last_imu_candidate"] = {
                                "timestamp": timestamp,
                                "probability": probability,
                                "status": status,
                                "features": dict(features),
                            }
                            state["last_pair_check_timestamp"] = timestamp

                    self.detection_csv.write({
                        "timestamp_sim": f"{timestamp:.6f}",
                        "frame": frame,
                        "vehicle_id": name,
                        "plate_number": state["plate"],
                        "epc": state["epc"],
                        "crash_probability": f"{probability:.8f}",
                        "status": status,
                        "is_crash": int(is_crash),
                        "speed_kmh": f"{speed:.6f}",
                        "latency_ms": f"{float(result.get('latency_ms', 0.0)):.3f}",
                        "g_force_peak": f"{float(features.get('g_force_peak', 0.0)):.8f}",
                        "jerk_peak": f"{float(features.get('jerk_peak', 0.0)):.8f}",
                        "rotational_shock": f"{float(features.get('rotational_shock', 0.0)):.8f}",
                    })

                    self._timeline(
                        timestamp,
                        frame,
                        "IMU_DETECTION",
                        name,
                        "IMU_MODEL",
                        probability,
                        speed,
                        {
                            "status": status,
                            "is_crash": is_crash,
                            "crash_probability": probability,
                            "g_force_peak": features.get(
                                "g_force_peak",
                                0.0,
                            ),
                            "jerk_peak": features.get(
                                "jerk_peak",
                                0.0,
                            ),
                            "rotational_shock": features.get(
                                "rotational_shock",
                                0.0,
                            ),
                        },
                    )

                    self.publisher.publish({
                        "type": "imu_detection",
                        "timestamp_sim": timestamp,
                        "frame": frame,
                        "vehicle_id": name,
                        "plate_number": state["plate"],
                        "epc": state["epc"],
                        "crash_probability": probability,
                        "status": status,
                        "is_crash": is_crash,
                        "speed_kmh": speed,
                        "features": {
                            "g_force_peak": features.get(
                                "g_force_peak",
                                0.0,
                            ),
                            "jerk_peak": features.get(
                                "jerk_peak",
                                0.0,
                            ),
                            "rotational_shock": features.get(
                                "rotational_shock",
                                0.0,
                            ),
                        },
                    })

            except Exception as exc:
                self._error(
                    "IMU_WORKER",
                    name,
                    exc,
                )

            finally:
                self.imu_queue.task_done()

    def process_pending_associations(self, current_timestamp=None):
        """Resolve IMU candidates after GPS has caught up to the event window."""
        if current_timestamp is None:
            current_timestamp = float(
                self.world.get_snapshot().timestamp.elapsed_seconds
            )

        if not self.pending_pair_candidates:
            return

        # Wait for the DATA, not just the sim clock: under load the GNSS
        # callbacks lag the simulation, and run_40 A-E was given up before its
        # contact samples had arrived. data_now = the newest GPS time every live
        # vehicle has reached (stale histories, e.g. removed cars, are ignored).
        latest = [s["gps_history"][-1]["timestamp"] for s in self.states.values()
                  if s["gps_history"]]
        latest = [t for t in latest if t >= current_timestamp - 3.0]
        data_now = min([current_timestamp] + latest)

        remaining = deque(maxlen=self.pending_pair_candidates.maxlen)

        while self.pending_pair_candidates:
            c = self.pending_pair_candidates.popleft()
            name = c["vehicle"]
            timestamp = c["timestamp"]
            frame = c["frame"]
            probability = c["probability"]
            status = c["status"]
            state = self.states[name]

            # Only the SAME crash is skipped (a candidate within the cooldown
            # of this vehicle's last confirmed crash). A vehicle - the ego
            # included - can be in any number of separate crashes in one run.
            last_confirmed = state.get("last_pair_confirmed_timestamp")
            if last_confirmed is not None and \
                    abs(timestamp - last_confirmed) < CRASH_CONFIRMATION_COOLDOWN_S:
                continue

            # Wait for future GPS samples needed to evaluate post-impact separation.
            if (data_now < timestamp + GPS_PAIR_TIME_TOLERANCE_S
                    and current_timestamp < timestamp + PAIR_CHECK_MAX_WAIT_S):
                remaining.append(c)
                continue

            pair = self._find_collision_partner(
                name, timestamp, probability, status, frame,
                physical=c.get("physical", False),
                candidate_g=float(c.get("features", {}).get("g_force_peak", 0.0)),
            )
            # v1.4: the contact must be at this car's own crash shock, not a near-touch before/after
            if pair is not None and pair["confirmed"] and not self._sync_ok(name, pair["partner"], timestamp):
                pair["confirmed"] = False
                pair["contact"] = "rejected_contact_not_at_own_shock"

            if pair is None:
                if (data_now < timestamp + 1.50
                        and current_timestamp < timestamp + PAIR_CHECK_MAX_WAIT_S):
                    remaining.append(c)
                else:
                    self._check_single_vehicle_crash(c)
                continue

            self._record_pair_association(
                name, timestamp, frame, probability, status, pair
            )

            if not pair["confirmed"]:
                if (data_now < timestamp + 1.50
                        and current_timestamp < timestamp + PAIR_CHECK_MAX_WAIT_S):
                    remaining.append(c)
                else:
                    self._check_single_vehicle_crash(c)
                continue

            if self._pair_recently_reported(name, pair):
                continue                    # this pair's crash was already reported
            self._report_pair(name, timestamp, frame, probability, pair)

        self.pending_pair_candidates = remaining

    def _pair_recently_reported(self, name, pair):
        previous = self.pair_last_event.get(tuple(sorted((name, pair["partner"]))))
        return previous is not None and \
            abs(pair["event_timestamp"] - previous) < PAIR_REPEAT_SUPPRESS_S

    def _report_pair(self, name, timestamp, frame, probability, pair):
        """Publish a confirmed two-car crash: both cars' states and crash alerts."""
        state = self.states[name]
        pair_key = tuple(sorted((name, pair["partner"])))
        event_timestamp = pair["event_timestamp"]
        self.pair_last_event[pair_key] = event_timestamp
        self.confirmed_collision_pairs.add(pair_key)

        # A new crash: escape detection starts over from this crash point.
        for _crashed in (state, self.states[pair["partner"]]):
            _crashed["escape_confirmed"] = False
            _crashed["post_crash_distance_m"] = 0.0

        state["crash_confirmed"] = True
        state["first_crash_timestamp"] = event_timestamp
        state["collision_partner"] = pair["partner"]
        state["last_pair_confirmed_timestamp"] = event_timestamp
        state["crash_gps"] = dict(pair["candidate_gps"])

        print(f"[COLLISION] {name}-{pair['partner']} t={event_timestamp:.2f}s "
              f"gap={pair['contact_gap_m']:.2f} m "
              f"closing_speed={pair['closing_speed_kmh']:.1f} km/h "
              f"dual_imu={pair['dual_imu']} score={pair['score']}", flush=True)
        self._emit_crash_alert(
            name, timestamp, frame, probability,
            "COLLISION_EVENT_CONFIRMED_IMU_GPS", pair=pair
        )

        # Event-level partner association. This does NOT claim that the
        # partner's own IMU classifier independently fired.
        partner_name = pair["partner"]
        partner_state = self.states[partner_name]
        partner_state["crash_confirmed"] = True
        partner_state["first_crash_timestamp"] = event_timestamp
        partner_state["collision_partner"] = name
        partner_state["last_pair_confirmed_timestamp"] = event_timestamp
        partner_state["crash_gps"] = dict(pair["partner_gps"])

        reverse_pair = {
            **pair,
            "partner": name,
            "candidate_gps": pair["partner_gps"],
            "partner_gps": pair["candidate_gps"],
        }
        self._emit_crash_alert(
            partner_name, timestamp, frame, probability,
            "COLLISION_EVENT_CONFIRMED_PARTNER_ASSOCIATION",
            pair=reverse_pair,
        )

    def _mutual_shock_partner(self, name, t):
        """v1.6: the nearest car that felt its own shock (>= PAIR_V16_MIN_G) within
        PAIR_V16_MAX_DT_S of this car's crash shock, centres <= PAIR_V16_MAX_DIST_M apart,
        either car moving before. Returns a pair dict, or None."""
        ts = self._sync_shock_t(name, t)
        if ts is None:
            return None
        own = [g for g in list(self.states[name]["gps_history"]) if abs(g["timestamp"] - ts) <= 0.5]
        best = None
        for other in self.states:
            if other == name:
                continue
            g_other = self._impact_peak(other, ts - PAIR_V16_MAX_DT_S, ts + PAIR_V16_MAX_DT_S)[1]
            if g_other < PAIR_V16_MIN_G:
                continue
            close = [(self._gps_distance_m(c, p), c, p) for c in own
                     if (p := self._gps_sample_near(other, c["timestamp"], tolerance=0.10)) is not None]
            if not close:
                continue
            d, c, p = min(close, key=lambda x: x[0])
            if d > PAIR_V16_MAX_DIST_M:
                continue
            if max(self._max_speed_kmh(name, ts - GPS_APPROACH_LOOKBACK_S, ts),
                   self._max_speed_kmh(other, ts - GPS_APPROACH_LOOKBACK_S, ts)) < GPS_EITHER_PRE_SPEED_MIN_KMH:
                continue
            if g_other < PAIR_V18_STRONG_G and not self._shock_corr(name, other, ts) >= PAIR_V17_MIN_CORR:
                continue                    # v1.7: the two shock curves must match
            if best is None or d < best[0]:
                best = (d, other, c, p)
        if best is None:
            return None
        d, other, c, p = best
        return {
            "partner": other, "confirmed": True, "event_timestamp": ts,
            "candidate_gps": dict(c), "partner_gps": dict(p),
            "contact_gap_m": float(self._gap_near(name, other, ts) or 0.0),
            "closing_speed_kmh": 0.0, "dual_imu": True, "score": "mutual_shock_v16",
            "distance_m": d, "contact": "mutual_shock_v16",
        }

    def _shock_corr(self, a, b, ts, half=0.3):
        """v1.7: Pearson correlation of a's and b's |a| - gravity curves over ts +- half (a's samples,
        b's nearest within 0.03 s); nan with fewer than 5 matched samples or a flat curve."""
        hb = list(self.states[b]["dyn_history"])
        xs, ys = [], []
        for t_a, m_a in list(self.states[a]["dyn_history"]):
            if not ts - half <= t_a <= ts + half or not hb:
                continue
            t_b, m_b = min(hb, key=lambda q: abs(q[0] - t_a))
            if abs(t_b - t_a) <= 0.03:
                xs.append(m_a)
                ys.append(m_b)
        if len(xs) < 5 or np.std(xs) == 0 or np.std(ys) == 0:
            return float("nan")
        return float(np.corrcoef(xs, ys)[0, 1])

    def _check_single_vehicle_crash(self, c):
        """No vehicle partner confirmed: publish a single-vehicle crash alert if
        the IMU spike and speed loss are large enough (wall, pole, ...)."""
        name, timestamp = c["vehicle"], c["timestamp"]
        state = self.states[name]
        found = self._single_vehicle_crash(c)   # includes the after-crash duplicate check
        if found is None:
            return
        # v1.6: another car felt the same shock nearby -> a two-car crash with that car
        relabel = self._mutual_shock_partner(name, timestamp)
        if relabel is not None and not self._pair_recently_reported(name, relabel):
            print(f"[COLLISION-V16] {name} single-vehicle relabelled: partner {relabel['partner']} "
                  f"felt the same shock, centres {relabel['distance_m']:.1f} m apart", flush=True)
            self._report_pair(name, timestamp, c["frame"], c["probability"], relabel)
            return
        loss, gap, g_peak = found
        event_gps = self._gps_sample_near(name, timestamp)
        state["last_pair_confirmed_timestamp"] = timestamp
        state["crash_confirmed"] = True
        state["first_crash_timestamp"] = timestamp
        state["collision_partner"] = None
        state["escape_confirmed"] = False
        state["post_crash_distance_m"] = 0.0
        if event_gps is not None:
            state["crash_gps"] = dict(event_gps)
        # No partner evidence: a partner without sensors cannot be seen, so say so.
        print(f"[COLLISION] {name} single-vehicle or unknown partner t={timestamp:.2f}s "
              f"g={g_peak:.1f} "
              f"speed_loss={loss:.1f} km/h "
              f"nearest_gap={'none' if gap is None else f'{gap:.2f} m'}", flush=True)
        self._emit_crash_alert(
            name, timestamp, c["frame"], c["probability"],
            "COLLISION_EVENT_SINGLE_VEHICLE", event_gps=event_gps,
        )

    def _emit_crash_alert(
        self,
        name,
        timestamp,
        frame,
        probability,
        status,
        pair=None,
        event_gps=None,
    ):
        state = self.states[name]
        # For a fused pair alert, use the GPS sample aligned to the inferred
        # collision event rather than the vehicle's later/current position.
        if pair is None and event_gps is not None:
            gps = dict(event_gps)
            loc = carla.Location(x=float(gps["x"]), y=float(gps["y"]), z=float(gps["z"]))
        elif pair is not None and pair.get("candidate_gps") is not None:
            gps = dict(pair["candidate_gps"])
            loc = carla.Location(
                x=float(gps.get("x", state["vehicle"].get_location().x)),
                y=float(gps.get("y", state["vehicle"].get_location().y)),
                z=float(gps.get("z", state["vehicle"].get_location().z)),
            )
        else:
            gps = state["last_gps"]
            loc = state["vehicle"].get_location()

        alert_id = self._event_id()

        self.alert_csv.write({
            "timestamp_sim": f"{timestamp:.6f}",
            "frame": frame,
            "alert_id": alert_id,
            "vehicle_id": name,
            "plate_number": state["plate"],
            "epc": state["epc"],
            "status": status,
            "crash_probability": f"{probability:.8f}",
            "gps_latitude": (
                "" if gps is None else f"{gps['latitude']:.10f}"
            ),
            "gps_longitude": (
                "" if gps is None else f"{gps['longitude']:.10f}"
            ),
            "gps_altitude": (
                "" if gps is None else f"{gps['altitude']:.4f}"
            ),
            "world_x": f"{loc.x:.6f}",
            "world_y": f"{loc.y:.6f}",
            "world_z": f"{loc.z:.6f}",
            "nearest_vehicle_id": "" if pair is None else pair.get("partner", ""),
            "nearest_plate": "" if pair is None else self.states[pair.get("partner")]["plate"],
            "pair_distance_m": "" if pair is None else f"{pair.get('distance_m', 0.0):.4f}",
            "relative_speed_kmh": "" if pair is None else f"{pair.get('relative_speed_kmh', 0.0):.4f}",
            "peak_relative_speed_kmh": "" if pair is None else f"{pair.get('peak_relative_speed_kmh', pair.get('relative_speed_kmh', 0.0)):.4f}",
            "closing_distance_m": "" if pair is None or pair.get("closing_distance_m") is None else f"{pair.get('closing_distance_m'):.4f}",
            "post_separation_m": "" if pair is None or pair.get("post_separation_m") is None else f"{pair.get('post_separation_m'):.4f}",
            "association_score": "" if pair is None else pair.get("score", 0),
            "collision_confirmed": 1,
        })

        self._timeline(
            timestamp,
            frame,
            "CRASH_ALERT",
            name,
            "IMU_ALERT",
            probability,
            self._speed(state["vehicle"]),
            {
                "alert_id": alert_id,
                "status": status,
                "crash_probability": probability,
                "gps": gps,
                "world_location": {
                    "x": loc.x,
                    "y": loc.y,
                    "z": loc.z,
                },
                "collision_partner": None if pair is None else pair.get("partner"),
                "pair_distance_m": None if pair is None else pair.get("distance_m"),
                "relative_speed_kmh": None if pair is None else pair.get("relative_speed_kmh"),
                "closing_distance_m": None if pair is None else pair.get("closing_distance_m"),
                "association_score": None if pair is None else pair.get("score"),
            },
        )

        self.publisher.publish({
            "type": "crash_alert",
            "timestamp_sim": timestamp,
            "frame": frame,
            "alert_id": alert_id,
            "vehicle_id": name,
            "plate_number": state["plate"],
            "epc": state["epc"],
            "status": status,
            "crash_probability": probability,
            "gps": gps,
            "world_location": {
                "x": loc.x,
                "y": loc.y,
                "z": loc.z,
            },
            "collision_partner": None if pair is None else pair.get("partner"),
            # The detector's own partner, by its registered plate - so the
            # backend links both alerts of the pair to ONE incident.
            "collision_partner_plate": (None if pair is None else
                                        self.states[pair["partner"]]["plate"]),
            "pair_distance_m": None if pair is None else pair.get("distance_m"),
            "relative_speed_kmh": None if pair is None else pair.get("relative_speed_kmh"),
            "closing_distance_m": None if pair is None else pair.get("closing_distance_m"),
            "association_score": None if pair is None else pair.get("score"),
        })

        print(
            "\n"
            + "=" * 72
            + "\n"
            + f"[LIVE CRASH ALERT] vehicle={name} "
              f"plate={state['plate']} "
              f"EPC={state['epc']}\n"
            + f"[LIVE CRASH ALERT] timestamp={timestamp:.6f} "
              f"P(crash)={probability:.4f} "
              f"status={status}\n"
            + "=" * 72,
            flush=True,
        )

    def _make_gnss_callback(self, name):
        def callback(measurement):
            state = self.states[name]
            vehicle = state["vehicle"]

            try:
                timestamp = float(measurement.timestamp)
                frame = int(measurement.frame)

                loc = vehicle.get_location()
                speed = self._speed(vehicle)
                heading = (
                    vehicle.get_transform().rotation.yaw
                    % 360.0
                )

                gps = {
                    "timestamp": timestamp,
                    "frame": frame,
                    "latitude": float(measurement.latitude),
                    "longitude": float(measurement.longitude),
                    "altitude": float(measurement.altitude),
                    "speed_kmh": speed,
                    "heading_deg": heading,
                    "x": float(loc.x),
                    "y": float(loc.y),
                    "z": float(loc.z),
                }

                state["last_gps"] = gps
                state["gps_history"].append(gps)
                state["gps_samples"] += 1

                self.gps_csv.write({
                    "timestamp_sim": f"{timestamp:.6f}",
                    "frame": frame,
                    "vehicle_id": name,
                    "plate_number": state["plate"],
                    "epc": state["epc"],
                    "latitude": f"{gps['latitude']:.10f}",
                    "longitude": f"{gps['longitude']:.10f}",
                    "altitude": f"{gps['altitude']:.4f}",
                    "speed_kmh": f"{speed:.6f}",
                    "heading_deg": f"{heading:.6f}",
                    "world_x": f"{loc.x:.6f}",
                    "world_y": f"{loc.y:.6f}",
                    "world_z": f"{loc.z:.6f}",
                })

                self.publisher.publish({
                    "type": "gps_reading",
                    "timestamp_sim": timestamp,
                    "frame": frame,
                    "vehicle_id": name,
                    "plate_number": state["plate"],
                    "epc": state["epc"],
                    "latitude": gps["latitude"],
                    "longitude": gps["longitude"],
                    "altitude": gps["altitude"],
                    "speed_kmh": speed,
                    "heading_deg": heading,
                    "world_location": {
                        "x": loc.x,
                        "y": loc.y,
                        "z": loc.z,
                    },
                })

                self._post_crash_gps(name, gps)

            except Exception as exc:
                self._error(
                    "GNSS_CALLBACK",
                    name,
                    exc,
                )

        return callback

    def _post_crash_gps(self, name, gps):
        state = self.states[name]
        reference = state["crash_gps"]

        if reference is None:
            return

        dx = gps["x"] - reference["x"]
        dy = gps["y"] - reference["y"]
        distance = math.hypot(dx, dy)

        state["post_crash_distance_m"] = max(
            state["post_crash_distance_m"],
            distance,
        )
        state["post_crash_speed_kmh"] = gps["speed_kmh"]

        moving = gps["speed_kmh"] >= 5.0
        # v1.5: at least ESCAPE_MIN_DELAY_S after the crash, so a car PUSHED by the impact (moving
        # >= 8 m within the first ~1-3 s, then stopping) is not taken for a car driving away.
        escaped = (
            moving
            and state["post_crash_distance_m"] >= 8.0
            and gps["timestamp"] - float(reference.get("timestamp", gps["timestamp"])) >= ESCAPE_MIN_DELAY_S
        )

        if escaped and not state["escape_confirmed"]:
            state["escape_confirmed"] = True

            self._timeline(
                gps["timestamp"],
                gps["frame"],
                "POST_CRASH_ESCAPE",
                name,
                "GPS",
                1.0,
                gps["speed_kmh"],
                {
                    "distance_from_crash_m": distance,
                    "speed_kmh": gps["speed_kmh"],
                    "moving_after_crash": True,
                    "escape_confirmed": True,
                },
            )

            self.publisher.publish({
                "type": "vehicle_state",
                "timestamp_sim": gps["timestamp"],
                "frame": gps["frame"],
                "vehicle_id": name,
                "plate_number": state["plate"],
                "epc": state["epc"],
                "state": "POST_CRASH_MOVING",
                "speed_kmh": gps["speed_kmh"],
                "distance_from_crash_m": distance,
                "escape_confirmed": True,
            })

            print(
                f"[GPS ESCAPE] vehicle={name} "
                f"speed={gps['speed_kmh']:.1f}km/h "
                f"distance_from_crash={distance:.1f}m",
                flush=True,
            )

    def update_rfid(self):
        """Dispatch to the realistic reader model or the legacy per-read loop."""
        if RFID_REALISTIC_MODE:
            return self._update_rfid_realistic()
        return self._update_rfid_legacy()

    def _update_rfid_realistic(self):
        """
        Realistic UHF reader simulation (rfid_reader_model.py, shared with the
        backend's offline tools). One inventory round per world tick; one
        aggregated TAG_REPORT per tag per reporting interval, carrying RF data
        only. Vehicle id / true distance / speed go to rfid_ground_truth.csv.
        Reports are rfid_reading messages, so publish() sends them on the
        reliable (never dropped) queue.
        """

        snapshot = self.world.get_snapshot()
        timestamp = float(snapshot.timestamp.elapsed_seconds)
        frame = int(snapshot.frame)

        vehicles = []
        for name, state in self.states.items():
            vehicle = state["vehicle"]
            if not vehicle.is_alive:
                continue
            loc = vehicle.get_location()
            vehicles.append({
                "vehicle_id": name,
                "epc": state["epc"],
                "x": float(loc.x),
                "y": float(loc.y),
                "speed_kmh": self._speed(vehicle),
            })

        before = {j: set(p) for j, p in self.rfid_model.junction_present.items()}
        reports, truth = self.rfid_model.step(timestamp, frame, vehicles)
        if self.junction_entry_callback is not None:     # S10: a car entered a reader field
            name_by_epc = {v["epc"]: v["vehicle_id"] for v in vehicles}
            for junction_id, present in self.rfid_model.junction_present.items():
                for epc in present - before.get(junction_id, set()):
                    if epc in name_by_epc:
                        self.junction_entry_callback(name_by_epc[epc], junction_id, timestamp)

        for row in truth:
            self.rfid_truth_csv.write(row)

        truth_by_key = {(row["reader_id"], row["seq"]): row for row in truth}

        for report in reports:
            self.rfid_csv.write(report)
            self.publisher.publish(report)

            row = truth_by_key.get((report["reader_id"], report["seq"]))
            if row is None:
                continue
            state = self.states.get(row["vehicle_id"])
            if state is None:
                continue
            state["rfid_reads"] += 1

            # Debug timeline only (never published).
            confidence = max(
                0.50,
                1.0 - (row["true_distance_m"] / RFID_READ_RADIUS_M) * 0.25,
            )
            self._timeline(
                timestamp,
                frame,
                "RFID_READ",
                row["vehicle_id"],
                "RFID",
                confidence,
                row["speed_kmh"],
                {
                    "distance_m": row["true_distance_m"],
                    "rssi_dbm": report["rssi_dbm"],
                    "reader_range_m": 10.0,
                    "simulated": True,
                    "status": "TAG_REPORT",
                    "schema": report["schema"],
                    "seq": report["seq"],
                    "tag_seen_count": report["tag_seen_count"],
                },
                junction_id=report["junction_id"],
            )

        if reports:
            junctions = ", ".join(sorted({r["junction_id"] for r in reports}))
            print(
                f"[LIVE RFID v2] {len(reports)} tag report(s) "
                f"junctions=[{junctions}] frame={frame}",
                flush=True,
            )

    def _update_rfid_legacy(self):
        """
        Synchronous simulated RFID reader update.

        RFID is a separate evidence stream. It does not identify a vehicle
        from camera ground truth and does not affect the crash detector.
        """

        snapshot = self.world.get_snapshot()
        timestamp = float(snapshot.timestamp.elapsed_seconds)
        frame = int(snapshot.frame)

        for junction_id, junction in self.junctions.items():

            center = junction.bounding_box.location
            reader_id = f"RFID_J{junction_id:02d}_01"

            for name, state in self.states.items():

                vehicle = state["vehicle"]

                if not vehicle.is_alive:
                    continue

                loc = vehicle.get_location()

                distance = hdist(loc, center)

                if distance > RFID_READ_RADIUS_M:
                    self.rfid_seen[(name, junction_id)] = False
                    continue

                key = (name, junction_id)

                previous = self.rfid_last.get(key)

                if (
                    previous is not None
                    and timestamp - previous
                    < RFID_MIN_READ_INTERVAL_S
                ):
                    continue

                self.rfid_last[key] = timestamp

                if (
                    self.random_read()
                    > RFID_READ_PROBABILITY
                ):
                    continue

                confidence = max(
                    0.50,
                    1.0 - (
                        distance
                        / RFID_READ_RADIUS_M
                    ) * 0.25,
                )

                event_id = self._event_id()
                speed = self._speed(vehicle)

                self.rfid_csv.write({
                    "timestamp_sim": f"{timestamp:.6f}",
                    "event_id": event_id,
                    "junction_id": f"J{junction_id:02d}",
                    "reader_id": reader_id,
                    "vehicle_id": name,
                    "plate_number": state["plate"],
                    "epc": state["epc"],
                    "timestamp_reader": f"{timestamp:.6f}",
                    "distance_m": f"{distance:.6f}",
                    "speed_kmh": f"{speed:.6f}",
                    "confidence": f"{confidence:.6f}",
                    "status": "READ",
                })

                state["rfid_reads"] += 1

                details = {
                    "distance_m": distance,
                    "reader_range_m": RFID_READ_RADIUS_M,
                    "simulated": True,
                    "status": "READ",
                }

                self._timeline(
                    timestamp,
                    frame,
                    "RFID_READ",
                    name,
                    "RFID",
                    confidence,
                    speed,
                    details,
                    junction_id=f"J{junction_id:02d}",
                )

                self.publisher.publish({
                    "type": "rfid_reading",
                    "timestamp_sim": timestamp,
                    "frame": frame,
                    "event_id": event_id,
                    "junction_id": f"J{junction_id:02d}",
                    "reader_id": reader_id,
                    "vehicle_id": name,
                    "plate_number": state["plate"],
                    "epc": state["epc"],
                    "distance_m": distance,
                    "speed_kmh": speed,
                    "confidence": confidence,
                    "status": "READ",
                })

                print(
                    f"[LIVE RFID] J{junction_id} "
                    f"reader={reader_id} "
                    f"vehicle={name} "
                    f"plate={state['plate']} "
                    f"EPC={state['epc']} "
                    f"t={timestamp:.3f}",
                    flush=True,
                )

    def random_read(self):
        # Local deterministic RNG; avoids global random state changes.
        return random.random()

    def _timeline(
        self,
        timestamp,
        frame,
        event_type,
        vehicle_id,
        source,
        confidence,
        speed,
        details,
        junction_id="",
    ):
        state = self.states[vehicle_id]
        event_id = self._event_id()

        row = {
            "timestamp_sim": f"{timestamp:.6f}",
            "frame": frame,
            "event_id": event_id,
            "event_type": event_type,
            "vehicle_id": vehicle_id,
            "plate_number": state["plate"],
            "epc": state["epc"],
            "junction_id": junction_id,
            "source": source,
            "confidence": f"{float(confidence):.8f}",
            "speed_kmh": f"{float(speed):.6f}",
            "details_json": json.dumps(
                details,
                separators=(",", ":"),
            ),
        }

        self.timeline_csv.write(row)

        self.timeline_jsonl.write(
            json.dumps(
                {
                    "timestamp_sim": timestamp,
                    "frame": frame,
                    "event_id": event_id,
                    "event_type": event_type,
                    "vehicle_id": vehicle_id,
                    "plate_number": state["plate"],
                    "epc": state["epc"],
                    "junction_id": junction_id,
                    "source": source,
                    "confidence": float(confidence),
                    "speed_kmh": float(speed),
                    "details": details,
                },
                separators=(",", ":"),
            )
            + "\n"
        )
        self.timeline_jsonl.flush()

        return event_id

    def publish_camera_frame(
        self,
        junction_number,
        frame,
        frame_id,
        timestamp_sim,
        vehicles=None,
    ):
        """
        Publish the SAME processed frame used for MP4 recording.

        Therefore the live camera stream and saved MP4 both contain the
        number-plate overlay generated by draw_all_number_plates().

        All expensive work (resize, JPEG encode, base64) happens later on the
        publisher worker thread — this call only throttles and hands off the
        raw frame, so the CARLA main loop is never blocked by encoding.
        """

        try:
            # Throttle BEFORE any expensive work. The saved MP4 keeps ~20 FPS;
            # the live stream is capped at LIVE_STREAM_MIN_INTERVAL_S per frame.
            now = time.monotonic()
            last = self._last_camera_publish.get(junction_number)
            if last is not None and (now - last) < LIVE_STREAM_MIN_INTERVAL_S:
                return
            self._last_camera_publish[junction_number] = now

            message = {
                "type": "camera_frame",
                "timestamp_sim": float(timestamp_sim),
                "frame": int(frame_id),
                "camera_id": f"CAM_J{junction_number:02d}_01",
                "junction_id": f"J{junction_number:02d}",
                "encoding": "jpeg_base64",
                "has_number_plate_overlay": True,
                # Raw BGR frame; encoded on the publisher worker thread.
                "_raw_frame": frame,
            }
            if vehicles is not None:
                # Optional association metadata (older backends ignore it):
                # the projected image box of each vehicle in this frame.
                message["vehicles"] = vehicles

            self.publisher.publish_camera(int(junction_number), message)

        except Exception as exc:
            self._error(
                "CAMERA_PUBLISH",
                f"J{junction_number}",
                exc,
            )

    def status(self):
        result = {}

        for name, state in self.states.items():
            result[name] = {
                "imu_samples": state["imu_samples"],
                "gps_samples": state["gps_samples"],
                "rfid_reads": state["rfid_reads"],
                "max_crash_probability": state[
                    "max_crash_probability"
                ],
                "crash_confirmed": state[
                    "crash_confirmed"
                ],
                "post_crash_distance_m": state[
                    "post_crash_distance_m"
                ],
                "post_crash_speed_kmh": state[
                    "post_crash_speed_kmh"
                ],
                "escape_confirmed": state[
                    "escape_confirmed"
                ],
                "imu_warmup_complete": state["imu_warmup_complete"],
                "collision_partner": state["collision_partner"],
                "last_pair_confirmed_timestamp": state["last_pair_confirmed_timestamp"],
            }

        return result

    def _error(self, component, vehicle_id, exc):
        try:
            path = os.path.join(
                MULTIMODAL_OUT_DIR,
                "multimodal_errors.log",
            )
            with open(
                path,
                "a",
                encoding="utf-8",
            ) as f:
                f.write(
                    f"{time.time():.6f} "
                    f"{component} "
                    f"{vehicle_id} "
                    f"{type(exc).__name__}: {exc}\n"
                )
        except Exception:
            pass

    def close(self):
        print(
            "[MULTIMODAL] stopping IMU/GNSS sensors...",
            flush=True,
        )

        for sensor in self.sensors:
            try:
                sensor.stop()
            except Exception:
                pass

        # Stop accepting new IMU work after sensor callbacks have been stopped.
        time.sleep(0.25)

        # Drain the detector queue before destroying actors.
        try:
            self.imu_queue.join()
        except Exception:
            pass

        self.imu_stop = True

        if self.imu_worker.is_alive():
            self.imu_worker.join(timeout=20.0)

        if self.imu_worker.is_alive():
            print(
                "[MULTIMODAL] WARNING: IMU worker did not stop cleanly",
                flush=True,
            )

        for sensor in reversed(self.sensors):
            try:
                if sensor.is_alive:
                    sensor.destroy()
            except Exception:
                pass

        self.publisher.close()

        try:
            self.timeline_jsonl.flush()
            self.timeline_jsonl.close()
        except Exception:
            pass

        for writer in (
            self.imu_csv,
            self.all_vehicle_imu_csv,
            self.gps_csv,
            self.rfid_csv,
            self.rfid_truth_csv,
            self.detection_csv,
            self.alert_csv,
            self.pair_csv,
            self.timeline_csv,
        ):
            try:
                writer.close()
            except Exception:
                pass

        print(
            "[MULTIMODAL] complete. Raw GPS/IMU/RFID + model alerts saved.",
            flush=True,
        )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ASYNC VIDEO ENCODING
# Keeps MP4 encoding off the CARLA simulation/control thread.
# ---------------------------------------------------------------------------
VIDEO_QUEUE_MAX = 12

class AsyncVideoWriter:
    """One asynchronous queue for independent J1/J2/J3 MP4 writers."""
    def __init__(self, writers):
        self.writers = dict(writers)
        self.q = queue.Queue(maxsize=VIDEO_QUEUE_MAX)
        self.stop = False
        self.thread = threading.Thread(target=self._run, name="mp4-writer", daemon=False)
        self.thread.start()

    def _run(self):
        while not self.stop or not self.q.empty():
            try:
                item = self.q.get(timeout=0.05)
            except queue.Empty:
                continue
            if item is None:
                self.q.task_done()
                break
            try:
                junction, frame = item
                writer = self.writers.get(int(junction))
                if writer is not None:
                    writer.write(frame)
            except Exception as exc:
                print(f"[ASYNC VIDEO ERROR] {type(exc).__name__}: {exc}", flush=True)
            finally:
                self.q.task_done()

    def write(self, junction, frame):
        item = (int(junction), frame.copy())
        try:
            self.q.put_nowait(item)
        except queue.Full:
            # Video is the only lossy channel. Sensor/evidence records are never
            # dropped because of encoder pressure.
            try:
                old = self.q.get_nowait()
                self.q.task_done()
            except queue.Empty:
                pass
            try:
                self.q.put_nowait(item)
            except queue.Full:
                pass

    def close(self):
        try:
            self.q.join()
        finally:
            self.stop = True
            self.thread.join(timeout=10.0)
            for writer in self.writers.values():
                try:
                    writer.release()
                except Exception:
                    pass



# ---------------------------------------------------------------------------
# Manual driving helpers (V29)
# ---------------------------------------------------------------------------

def import_pygame():
    """pygame is needed only for the manual-driving window."""
    try:
        import pygame
    except ImportError as exc:
        raise RuntimeError(
            "Manual driving needs pygame: pip install pygame"
        ) from exc
    return pygame


class KeyboardDriver:
    """pygame keyboard -> carla.VehicleControl for the ego vehicle.

    Same feel as CARLA's manual_control.py: throttle/brake ramp up while held,
    steering builds up while held and re-centres when released. Nothing is
    automatic: no autopilot, no route, no target speed.
    """

    def __init__(self):
        self.control = carla.VehicleControl()
        self.reverse = False
        self.steer_cache = 0.0
        self.quit = False

    def poll(self, pygame, dt_ms):
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                self.quit = True
            elif event.type == pygame.KEYDOWN:
                if event.key == pygame.K_ESCAPE:
                    self.quit = True
                elif event.key == pygame.K_q:
                    self.reverse = not self.reverse

        keys = pygame.key.get_pressed()
        throttle = keys[pygame.K_w] or keys[pygame.K_UP]
        brake = keys[pygame.K_s] or keys[pygame.K_DOWN]
        left = keys[pygame.K_a] or keys[pygame.K_LEFT]
        right = keys[pygame.K_d] or keys[pygame.K_RIGHT]

        self.control.throttle = min(self.control.throttle + 0.1, 1.0) if throttle else 0.0
        self.control.brake = min(self.control.brake + 0.2, 1.0) if brake else 0.0

        increment = 5e-4 * max(1, dt_ms)
        if left and not right:
            self.steer_cache = min(self.steer_cache, 0.0) - increment
        elif right and not left:
            self.steer_cache = max(self.steer_cache, 0.0) + increment
        else:
            self.steer_cache = 0.0
        self.steer_cache = max(-0.7, min(0.7, self.steer_cache))
        self.control.steer = round(self.steer_cache, 2)

        self.control.hand_brake = bool(keys[pygame.K_SPACE])
        self.control.reverse = self.reverse
        self.control.manual_gear_shift = False
        return self.control


def chase_transform(vehicle_transform, previous=None, smoothing=CHASE_SMOOTHING):
    """Spectator pose behind and above the vehicle, eased toward the target
    every tick so the view follows smoothly."""
    loc = vehicle_transform.location
    yaw = vehicle_transform.rotation.yaw
    rad = math.radians(yaw)
    target = carla.Location(
        x=loc.x - CHASE_DISTANCE_M * math.cos(rad),
        y=loc.y - CHASE_DISTANCE_M * math.sin(rad),
        z=loc.z + CHASE_HEIGHT_M,
    )
    if previous is None:
        return carla.Transform(target, carla.Rotation(pitch=CHASE_PITCH_DEG, yaw=yaw))
    p = previous.location
    k = max(0.0, min(1.0, smoothing))
    eased = carla.Location(
        x=p.x + (target.x - p.x) * k,
        y=p.y + (target.y - p.y) * k,
        z=p.z + (target.z - p.z) * k,
    )
    eased_yaw = previous.rotation.yaw + wrap_angle(yaw - previous.rotation.yaw) * k
    return carla.Transform(eased, carla.Rotation(pitch=CHASE_PITCH_DEG, yaw=eased_yaw))


def attach_chase_camera(world, ego, chase_frame, chase_lock):
    """RGB camera behind the ego for the pygame window (the junction cameras
    are separate actors and are not touched)."""
    bp = world.get_blueprint_library().find("sensor.camera.rgb")
    bp.set_attribute("image_size_x", str(PYGAME_WINDOW_SIZE[0]))
    bp.set_attribute("image_size_y", str(PYGAME_WINDOW_SIZE[1]))
    bp.set_attribute("fov", "90")
    attachment = getattr(carla.AttachmentType, "SpringArmGhost", carla.AttachmentType.Rigid)
    camera = world.spawn_actor(
        bp,
        carla.Transform(
            carla.Location(x=-CHASE_DISTANCE_M, z=CHASE_HEIGHT_M),
            carla.Rotation(pitch=CHASE_PITCH_DEG),
        ),
        attach_to=ego,
        attachment_type=attachment,
    )

    def callback(image):
        try:
            bgra = np.frombuffer(image.raw_data, dtype=np.uint8).reshape(
                (image.height, image.width, 4))
            rgb = bgra[:, :, 2::-1].copy()
            with chase_lock:
                chase_frame["image"] = rgb
        except Exception as exc:
            print(f"[CHASE CAMERA ERROR] {type(exc).__name__}: {exc}", flush=True)

    camera.listen(callback)
    return camera


def attach_ego_hit_stopper(world, ego, hit_state):
    """Real sensor.other.collision attached to the EGO, so every event has the
    ego as one side. Used ONLY to find the vehicle the ego hit so the main loop
    can hold it once it has settled. It publishes nothing and is never read by
    crash detection, ANPR or RFID. Collisions with static objects (walls,
    poles, ...) are ignored; light contacts are filtered by impulse in the loop."""
    bp = world.get_blueprint_library().find("sensor.other.collision")
    sensor = world.spawn_actor(bp, carla.Transform(), attach_to=ego)

    def callback(event):
        other = event.other_actor
        if other is None or other.id == ego.id or not str(other.type_id).startswith("vehicle."):
            return
        i = event.normal_impulse
        impulse = math.sqrt(i.x * i.x + i.y * i.y + i.z * i.z)
        with hit_state["lock"]:
            hit_state["new"].append((other.id, float(event.timestamp), int(event.frame), impulse))

    sensor.listen(callback)
    return sensor


def attach_collision_truth(world, vehicles, out_dir):
    """Ground truth for evaluation ONLY: a sensor.other.collision on every
    vehicle (A-H), each event written to collisions_truth.csv. Never fed to the
    detector, the backend or the stream. Returns {vehicle name: sensor}."""
    os.makedirs(out_dir, exist_ok=True)
    fh = open(os.path.join(out_dir, "collisions_truth.csv"), "w", newline="", encoding="utf-8")
    writer = csv.writer(fh)
    writer.writerow(["timestamp_sim", "frame", "vehicle_id", "other", "impulse_Ns"])
    fh.flush()
    lock = threading.Lock()
    name_of = {v.id: n for n, v in vehicles.items()}
    bp = world.get_blueprint_library().find("sensor.other.collision")
    sensors = {}
    for name, vehicle in vehicles.items():
        sensor = world.spawn_actor(bp, carla.Transform(), attach_to=vehicle)

        def callback(event, name=name):
            other = event.other_actor
            other_id = "unknown" if other is None else name_of.get(other.id, str(other.type_id))
            i = event.normal_impulse
            impulse = math.sqrt(i.x * i.x + i.y * i.y + i.z * i.z)
            with lock:
                writer.writerow([f"{float(event.timestamp):.6f}", int(event.frame), name,
                                 other_id, f"{impulse:.2f}"])
                fh.flush()

        sensor.listen(callback)
        sensors[name] = sensor
    print(f"[TRUTH] collision sensors on {len(sensors)} vehicles -> collisions_truth.csv "
          "(evaluation only, not used by detection)", flush=True)
    return sensors


def draw_hud(pygame, display, font, lines):
    """A few lines of driving info over the chase view."""
    y = 8
    for text in lines:
        shadow = font.render(text, True, (0, 0, 0))
        label = font.render(text, True, (255, 255, 255))
        display.blit(shadow, (11, y + 1))
        display.blit(label, (10, y))
        y += label.get_height() + 2


def get_camera_location_for_junction(
    junction_id,
    road_point,
    forward,
    right,
):
    """
    Camera placement:
      J1 = 35 m farther back on the same road-relative axis.
      J2 = existing placement.
      J3 = existing placement shifted 6 m to camera-right.
    """
    if junction_id == 1:
        distance = CAMERA_DISTANCE + J1_CAMERA_BACK_OFFSET_M
        return road_point - forward * distance

    if junction_id == 3:
        distance = CAMERA_DISTANCE
        return (
            road_point
            - forward * distance
            + right * LATERAL_OFFSET[3]
        )

    return road_point - forward * CAMERA_DISTANCE


def main():
    print("[SCRIPT] RUNNING:", os.path.abspath(__file__))
    print("[SCRIPT] VERSION: V31_MANUAL_ALL_VEHICLES (original A spawn; traffic on free spawn points)")
    pygame = import_pygame()          # fail before touching the world if missing
    if PLATE_FONT is not None:
        print(f"[PLATE FONT] {PLATE_FONT_NAME} (plain zero)")
    else:
        print(f"[PLATE FONT] WARNING: {PLATE_FONT_NAME} - falling back to OpenCV "
              "Hershey, whose slashed zero reads as 8. Install Pillow "
              "(pip install pillow) and Arial/Bahnschrift.")

    client = carla.Client(HOST, PORT)
    client.set_timeout(20.0)
    world = client.get_world()

    if world.get_map().name.split("/")[-1] != MAP_NAME:
        print(f"[MAP] Loading {MAP_NAME}...")
        world = client.load_world(MAP_NAME)
        time.sleep(2.0)

    # After any map (re)load, so the preset is not reset. Only acts if NETRA_WEATHER is set.
    NSU.apply_weather(world, carla)
    global PLATE_RAIN
    PLATE_RAIN = float(world.get_weather().precipitation) / 100.0
    if PR.ENABLED:
        print(f"[PLATES] realistic plates ON: {PR.REAL_W_M} x {PR.REAL_H_M} m, scene-lit, "
              f"no outline, rain={PLATE_RAIN:.2f}, occlusion "
              f"{'ON (instance camera)' if PLATE_OCCLUSION else 'OFF (no instance camera)'}", flush=True)

    map_obj = world.get_map()
    planner = GlobalRoutePlanner(map_obj, 2.0)
    print("[ROUTER] GlobalRoutePlanner ready")

    # Traffic Manager drives the background traffic (B-H). The ego (A) is never
    # registered with it.
    tm = client.get_trafficmanager(8000)
    tm.set_synchronous_mode(True)
    try:
        tm.set_global_distance_to_leading_vehicle(TM_SAFE_DISTANCE_M)
    except Exception:
        pass
    try:
        tm.set_random_device_seed(19)
    except Exception:
        pass

    # Fresh actor set: do not allow previous test vehicles to affect this run.
    for actor in world.get_actors().filter("vehicle.*"):
        try:
            actor.destroy()
        except Exception:
            pass

    original_settings = world.get_settings()
    settings = world.get_settings()
    settings.synchronous_mode = True
    settings.fixed_delta_seconds = DT
    settings.no_rendering_mode = False
    # Physics substeps consistent with 0.05s fixed simulation step.
    try:
        settings.substepping = True
        settings.max_substep_delta_time = 0.01
        settings.max_substeps = 5
    except Exception:
        pass
    world.apply_settings(settings)
    # Traffic Manager synchronous mode must match the world's.
    tm.set_synchronous_mode(bool(world.get_settings().synchronous_mode))

    vehicle_pool = build_vehicle_pool(world)
    vehicles = {}
    controllers = {}
    secondary_routes = {}
    secondary_tm_released = set()
    cameras = {}
    writers = {}
    sensors = []
    frame_counts = {1: 0, 2: 0, 3: 0}
    writer_errors = set()
    lock = threading.Lock()
    camera_models = {}
    vehicle_bbox_geometries = {}
    vehicle_transform_history = {}
    history_limit = 180

    # Camera callbacks MUST NOT run OpenCV drawing or MP4 encoding. CARLA
    # invokes sensor callbacks from asynchronous sensor threads. We only copy
    # the newest raw frame here; the synchronous main loop renders/writes it.
    latest_camera_frames = {1: None, 2: None, 3: None}
    latest_camera_frame_ids = {1: -1, 2: -1, 3: -1}
    last_written_frame_ids = {1: -1, 2: -1, 3: -1}
    last_camera_report = time.time()

    # Integrated multimodal evidence system.
    multimodal = None

    # Low-latency H.264 -> RTSP -> MediaMTX -> WebRTC viewing stream of the
    # three junction cameras (streaming/h264_streamer.py). Separate from, and
    # in addition to, the JPEG WebSocket feed the backend ANPR/RFID uses.
    streamer = None

    # NETRA box log / MP4 frame index (created after the cameras; None until then).
    box_logger = None
    frame_index = None

    # Manual driving (V29)
    hit_state = {"lock": threading.Lock(), "new": []}
    chase_frame = {"image": None}
    chase_lock = threading.Lock()
    pygame_started = False

    try:
        # ---------------------------------------------------------------
        # Junctions
        # ---------------------------------------------------------------
        j1 = find_junction(map_obj, JUNCTIONS[1]["id"], JUNCTIONS[1]["location"])
        j2 = find_junction(map_obj, JUNCTIONS[2]["id"], JUNCTIONS[2]["location"])
        j3 = find_junction(map_obj, JUNCTIONS[3]["id"], JUNCTIONS[3]["location"])
        if not all((j1, j2, j3)):
            raise RuntimeError("Could not locate J1, J2 and J3 on the active map.")

        print(f"[J1] center={j1.bounding_box.location}")
        print(f"[J2] center={j2.bounding_box.location}")
        print(f"[J3] center={j3.bounding_box.location}")

        # ---------------------------------------------------------------
        # Cameras - exact user geometry
        # ---------------------------------------------------------------
        # Sensor callbacks only copy raw frames. All OpenCV rendering/encoding
        # happens later in the main synchronous simulation thread.
        print("========== CAMERAS ==========")
        os.makedirs(OUT_DIR, exist_ok=True)
        camera_poses = {}
        instance_frames = {1: {}, 2: {}, 3: {}}     # junction -> {carla frame: instance ids}
        occlusion_frames = {1: [0, 0], 2: [0, 0], 3: [0, 0]}   # [no ids, with ids]
        actor_ids_by_name = {}                       # filled once the vehicles exist
        if PLATE_OCCLUSION:
            print("[PLATES] occlusion ON: instance-segmentation camera at each junction", flush=True)
        for n in (1, 2, 3):
            bp = world.get_blueprint_library().find("sensor.camera.rgb")
            bp.set_attribute("image_size_x", "1280")
            bp.set_attribute("image_size_y", "720")
            bp.set_attribute("fov", str(CAMERA_FOV))
            bp.set_attribute("sensor_tick", str(DT))
            tf = camera_transform(world, n, JUNCTIONS[n]["location"])
            cam = world.spawn_actor(bp, tf)
            camera_models[n] = build_camera_model(tf, 1280, 720, CAMERA_FOV)
            camera_poses[f"J{n:02d}"] = {
                "camera_id": f"CAM_J{n:02d}_01",
                "x": float(tf.location.x), "y": float(tf.location.y),
                "z": float(tf.location.z),
                "pitch": float(tf.rotation.pitch), "yaw": float(tf.rotation.yaw),
                "roll": float(tf.rotation.roll),
                "fov": float(CAMERA_FOV), "width": 1280, "height": 720,
            }
            # Recording is preserved: the processed frame (including the
            # improved plate overlay) is written to MP4 after rendering.
            path = os.path.join(
                OUT_DIR,
                f"camera_junction_{n}_v22_final_visible_anpr_recording.mp4"
            )
            writer = cv2.VideoWriter(
                path,
                cv2.VideoWriter_fourcc(*"mp4v"),
                FPS, (1280, 720),
            )
            if not writer.isOpened():
                raise RuntimeError(f"Could not open video writer for camera {n}: {path}")

            def callback(image, junction_number=n):
                try:
                    frame = np.frombuffer(
                        image.raw_data, dtype=np.uint8
                    ).reshape((image.height, image.width, 4))[:, :, :3].copy()
                    with lock:
                        latest_camera_frames[junction_number] = frame
                        latest_camera_frame_ids[junction_number] = image.frame
                except Exception as exc:
                    # Do not silently swallow callback failures. Record them so
                    # the main thread can report them during shutdown.
                    writer_errors.add(junction_number)
                    print(
                        f"[CAMERA CALLBACK ERROR J{junction_number}] "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )

            cam.listen(callback)
            cameras[n] = cam
            writers[n] = writer
            if PLATE_OCCLUSION:
                inst = NSU.spawn_instance_camera(world, tf, 1280, 720, CAMERA_FOV, sensor_tick=DT)
                if inst is not None:
                    def inst_callback(image, junction_number=n):
                        try:
                            ids = NSU.instance_ids(image)
                            with lock:
                                frames = instance_frames[junction_number]
                                frames[image.frame] = ids
                                while len(frames) > 6:
                                    del frames[next(iter(frames))]
                        except Exception as exc:
                            print(f"[INSTANCE CAMERA ERROR J{junction_number}] "
                                  f"{type(exc).__name__}: {exc}", flush=True)
                    inst.listen(inst_callback)
                    cameras[f"inst{n}"] = inst
            if n == 1:
                print(
                    f"[CAMERA J1] moved {J1_CAMERA_BACK_OFFSET_M:.1f}m farther back "
                    f"(total road-relative distance={CAMERA_DISTANCE + J1_CAMERA_BACK_OFFSET_M:.1f}m)"
                )
            print(f"[CAMERA J{n}] {cam.get_transform()}")
            print(
                f"[CAMERA J{n} RECORDING] "
                f"1280x720 -> {path}",
                flush=True
            )

        # Exact camera poses for the backend's NETRA geometry (read-only log).
        try:
            os.makedirs(MULTIMODAL_OUT_DIR, exist_ok=True)
            with open(os.path.join(MULTIMODAL_OUT_DIR, "camera_poses.json"),
                      "w", encoding="utf-8") as fh:
                json.dump(camera_poses, fh, indent=2)
        except Exception as exc:
            print(f"[CAMERA] could not write camera_poses.json: {exc}", flush=True)

        # NETRA: lossless per-tick box log + MP4 frame index (env-switched, see
        # netra_sensor_upgrades.py); the publisher is attached once multimodal exists.
        box_logger = NSU.BoxLogger(MULTIMODAL_OUT_DIR)
        frame_index = NSU.FrameIndex(MULTIMODAL_OUT_DIR)
        NSU.write_conditions(MULTIMODAL_OUT_DIR)

        # MP4 encoding is asynchronous so it cannot stall the CARLA tick or
        # starve any of the three live camera publishers.
        async_video = AsyncVideoWriter(writers)

        # WebRTC viewing stream (one paced FFmpeg encoder thread per camera).
        # Never fatal: without FFmpeg / MediaMTX the simulation runs unchanged.
        try:
            from streaming import MultiCameraStreamer

            streamer = MultiCameraStreamer()
        except Exception as exc:
            streamer = None
            print(f"[STREAM] not started: {type(exc).__name__}: {exc}", flush=True)

        def transform_state_for_frame(frame_id):
            """Return actor transform snapshots matching the camera frame when possible."""
            if frame_id in vehicle_transform_history:
                return dict(vehicle_transform_history[frame_id])
            if not vehicle_transform_history:
                return {}
            nearest = min(vehicle_transform_history.keys(), key=lambda f: abs(f - frame_id))
            return dict(vehicle_transform_history[nearest])

        def record_latest_camera_frames():
            """Render/write each newest camera frame on the main thread."""
            for n in (1, 2, 3):
                with lock:
                    frame = latest_camera_frames[n]
                    frame_id = latest_camera_frame_ids[n]
                    last_id = last_written_frame_ids[n]
                if frame is None:
                    continue
                if frame_id <= last_id:
                    continue
                try:
                    # Copy before releasing the lock so the callback can safely
                    # replace the latest frame while drawing/encoding occurs.
                    frame = frame.copy()
                    frame_state = transform_state_for_frame(frame_id)
                    with lock:
                        frame_ids = instance_frames[n].get(frame_id) if PLATE_OCCLUSION else None
                    if PLATE_OCCLUSION:
                        occlusion_frames[n][0 if frame_ids is None else 1] += 1
                    draw_all_number_plates(
                        frame,
                        camera_models[n],
                        frame_state,
                        vehicle_bbox_geometries,
                        frame_ids,
                        actor_ids_by_name,
                    )
                    # Each writer belongs to exactly one junction:
                    # writers[1] -> J1, writers[2] -> J2, writers[3] -> J3.
                    async_video.write(n, frame)
                    frame_index.log(n, frame_id, float(world.get_snapshot().timestamp.elapsed_seconds))
                    if streamer is not None:
                        # O(1) hand-off; the frame is not modified afterwards.
                        streamer.submit(n, frame, world.get_snapshot().timestamp.elapsed_seconds, frame_id)
                    if multimodal is not None:
                        try:
                            try:
                                frame_vehicles = visible_vehicle_boxes(
                                    camera_models[n],
                                    frame_state,
                                    vehicle_bbox_geometries,
                                )
                            except Exception:
                                frame_vehicles = None   # never block the frame
                            if frame_vehicles is not None:
                                box_logger.log(float(world.get_snapshot().timestamp.elapsed_seconds),
                                               frame_id, n, frame_vehicles)
                            multimodal.publish_camera_frame(
                                n,
                                frame,
                                frame_id,
                                float(
                                    world.get_snapshot().timestamp.elapsed_seconds
                                ),
                                vehicles=frame_vehicles,
                            )
                        except Exception as _exc:
                            print(
                                f"[LIVE CAMERA PUBLISH ERROR J{n}] "
                                f"{type(_exc).__name__}: {_exc}",
                                flush=True,
                            )
                    frame_counts[n] += 1
                    last_written_frame_ids[n] = frame_id
                except Exception as exc:
                    writer_errors.add(n)
                    print(
                        f"[CAMERA RECORD ERROR J{n} frame={frame_id}] "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )

        # ---------------------------------------------------------------
        # Spawning
        # ---------------------------------------------------------------
        # A (the ego): EXACTLY the original placement - the original J1
        # crossing-lane selection and the same 45 m backtrack along A's lane,
        # spawned with the original spawn_vehicle (try_spawn_actor). Only the
        # place is reused; nothing about a collision is planned.
        selected = select_crossing_with_b_corridor(j1, planner, j2, j3)
        a_spawn_wp, a_upstream = backtrack_lane(selected["a"]["entry"], 45.0)
        b_reference_wp, _ = backtrack_lane(selected["b"]["entry"], 45.0)
        ego_vehicle = spawn_vehicle(world, vehicle_pool[0], a_spawn_wp)
        if ego_vehicle is None:
            raise RuntimeError("Could not spawn A at its original J1 location")
        ego_vehicle.set_autopilot(False)
        vehicles[EGO_NAME] = ego_vehicle
        spawn_info = {EGO_NAME: ego_vehicle.get_transform()}
        print(f"[SPAWN] {EGO_NAME}: original location {ego_vehicle.get_location()} "
              f"({a_upstream:.1f} m before J1) | PLATE={PLATE_NUMBERS[EGO_NAME]}")

        # B-H: traffic. Each goes to the nearest FREE official map spawn point to
        # where it used to start (B: its original J1 lane; C-H: the approach
        # lanes of their junctions), via try_spawn_actor; occupied points are
        # skipped. Map spawn points are laid out for the Traffic Manager, so
        # no car starts on a lane it cannot drive away from.
        used = [ego_vehicle.get_location()]
        references = (
            ("B", b_reference_wp.transform.location),
            ("C", j1, 50.0),
            ("D", j2, 72.0),
            ("E", j2, 86.0),
            ("F", j2, 90.0),
            ("G", j3, 72.0),
            ("H", j3, 86.0),
        )
        for idx, reference in enumerate(references, start=1):
            name = reference[0]
            if len(reference) == 2:
                target = reference[1]
            else:
                wp = find_safe_approach_spawn(map_obj, reference[1], used, reference[2])
                target = wp.transform.location if wp is not None else reference[1].bounding_box.location
            v, tf = spawn_on_free_spawn_point(world, vehicle_pool[idx % len(vehicle_pool)],
                                              target, used)
            if v is None:
                raise RuntimeError(f"No free spawn point found for {name}")
            v.set_autopilot(False)          # enabled below with the Traffic Manager settings
            used.append(v.get_location())
            vehicles[name] = v
            spawn_info[name] = tf
            print(f"[SPAWN] {name}: spawn point {tf.location} "
                  f"({hdist(tf.location, target):.1f} m from its usual start) "
                  f"| PLATE={PLATE_NUMBERS[name]}")

        for name, v in vehicles.items():
            vehicle_bbox_geometries[name] = cache_vehicle_bbox_geometry(v)
            actor_ids_by_name[name] = v.id
            vehicle_bbox_geometries[name]["plate_geometry"] = make_3d_plate_candidates(vehicle_bbox_geometries[name])

        ego = vehicles[EGO_NAME]

        # The ego's collision sensor: ONLY used to hold the vehicle it hits.
        sensors.append(attach_ego_hit_stopper(world, ego, hit_state))
        truth_sensors = attach_collision_truth(world, vehicles, MULTIMODAL_OUT_DIR)
        sensors.extend(truth_sensors.values())

        # ---------------------------------------------------------------
        # MULTIMODAL LIVE SENSOR START (unchanged)
        # ---------------------------------------------------------------
        # All A-H vehicles receive IMU/GNSS observation sensors.
        # RFID is simulated at J1/J2/J3 in update_rfid() after each world tick.
        # This does not alter vehicle control or physics.
        # The old crash_detector_v2.pkl is retired (crash detection model/RESULTS.md). The IMU
        # detector now only computes the rules' features; the new model gives the probability.
        crash_model_path = None
        if not os.path.exists(NEW_CRASH_MODEL_FILE):
            raise FileNotFoundError(
                f"new crash model not found: {NEW_CRASH_MODEL_FILE} "
                "(set NETRA_CRASH_MODEL_DIR to the 'crash detection model' folder)"
            )

        multimodal = MultimodalEvidence(
            world=world,
            vehicles=vehicles,
            junctions={
                1: j1,
                2: j2,
                3: j3,
            },
            model_path=crash_model_path,
        )
        multimodal.start()
        box_logger.publisher = multimodal.publisher

        # ---------------------------------------------------------------
        # Background traffic on Traffic Manager autopilot
        # ---------------------------------------------------------------
        # S10: real-world desired speeds (netra_real_traffic.py). Drawn at release,
        # re-drawn each time the car enters a junction reader field.
        rt_rng = RT.make_rng()
        rt_kmh = {}
        rt_start = {}
        rt_csv = None
        if RT.ENABLED:
            rt_csv = CSVWriter(os.path.join(MULTIMODAL_OUT_DIR, "traffic_speeds.csv"),
                               ["timestamp_sim", "vehicle_id", "junction", "desired_kmh"])
            print(f"[REAL TRAFFIC] ON: NGSIM {RT.PROFILE} speeds, seed "
                  f"{os.environ.get('NETRA_REAL_TRAFFIC_SEED', '0')}, "
                  f"{RT.MIN_KMH:.0f}-{RT.MAX_KMH:.0f} km/h, tm.set_desired_speed", flush=True)

        def set_real_speed(name, junction, kmh):
            try:
                tm.set_desired_speed(vehicles[name], kmh)
            except Exception as exc:
                print(f"[REAL TRAFFIC] {name}: set_desired_speed failed: {exc}", flush=True)
                return
            rt_kmh[name] = kmh
            t = float(world.get_snapshot().timestamp.elapsed_seconds)
            if junction == "start":
                rt_start[name] = t
            rt_csv.write({"timestamp_sim": f"{t:.3f}", "vehicle_id": name,
                          "junction": junction, "desired_kmh": f"{kmh:.2f}"})

        def on_junction_entry(name, junction_id, t):
            if name == EGO_NAME or name not in rt_kmh or not autopilot_on.get(name):
                return
            if not vehicles[name].is_alive:
                return
            if t - rt_start.get(name, t) < 1.0:     # spawned inside a reader field: not a pass
                return
            set_real_speed(name, junction_id, RT.next_speed_kmh(rt_kmh[name], rt_rng))

        if RT.ENABLED:
            multimodal.junction_entry_callback = on_junction_entry

        def release_background_tm(name):
            """TM autopilot with collision avoidance: never ignores vehicles,
            keeps a safe gap, and may change lanes to pass a stopped car."""
            vehicle = vehicles[name]
            vehicle.set_autopilot(True, tm.get_port())
            for setting, value in (
                (tm.auto_lane_change, True),
                (tm.distance_to_leading_vehicle, TM_SAFE_DISTANCE_M),
                (tm.ignore_vehicles_percentage, 0.0),
                (tm.ignore_walkers_percentage, 0.0),
                (tm.vehicle_percentage_speed_difference, TM_SPEED_DIFFERENCE_PCT),
            ):
                try:
                    setting(vehicle, value)
                except Exception as exc:
                    print(f"[TM] {name}: {setting.__name__} failed: {exc}", flush=True)
            try:
                tm.update_vehicle_lights(vehicle, True)   # TM switches headlights by weather/time
            except Exception as exc:
                print(f"[TM] {name}: update_vehicle_lights failed: {exc}", flush=True)
            if RT.ENABLED:
                set_real_speed(name, "start", RT.desired_speed_kmh(rt_rng))
            secondary_tm_released.add(name)
            autopilot_on[name] = True
            print(f"[TM] {name}: autopilot ON (lane change on, ignore vehicles 0%, "
                  f"gap {TM_SAFE_DISTANCE_M:.0f} m)")

        autopilot_on = {name: False for name in VEHICLE_IDS}
        for name in VEHICLE_IDS:
            if name != EGO_NAME:
                release_background_tm(name)
        # Ego A (manual): low beam + position lights for the night runs; lights only.
        try:
            ego.set_light_state(carla.VehicleLightState(
                carla.VehicleLightState.LowBeam | carla.VehicleLightState.Position))
            print(f"[LIGHTS] {EGO_NAME}: low beam + position ON", flush=True)
        except Exception as exc:
            print(f"[LIGHTS] {EGO_NAME}: set_light_state failed: {exc}", flush=True)

        # Every vehicle - the ego included - goes through the SAME registration:
        # vehicles dict -> MultimodalEvidence (plate, EPC, IMU + GNSS, IMU crash
        # detector, RFID reads, pairing, escape) and vehicle_bbox_geometries
        # (plate overlay + camera vehicle boxes).
        print("========== VEHICLE REGISTRATION ==========")
        for _name in VEHICLE_IDS:
            _state = multimodal.states.get(_name, {})
            _loc = spawn_info[_name].location
            print(
                f" {_name}: actor={vehicles[_name].id} "
                f"role={'EGO (manual)' if _name == EGO_NAME else 'traffic'} "
                f"plate={_state.get('plate', 'MISSING')} epc={_state.get('epc', 'MISSING')} "
                f"spawn=({_loc.x:.1f},{_loc.y:.1f},{_loc.z:.1f}) "
                f"autopilot={'ON' if autopilot_on[_name] else 'OFF'} "
                f"IMU={'yes' if _state.get('imu_sensor') else 'NO'} "
                f"GPS={'yes' if _state.get('gnss_sensor') else 'NO'}",
                flush=True,
            )

        # ---------------------------------------------------------------
        # Manual driving window + chase camera
        # ---------------------------------------------------------------
        sensors.append(attach_chase_camera(world, ego, chase_frame, chase_lock))
        pygame.init()
        pygame_started = True
        display = pygame.display.set_mode(PYGAME_WINDOW_SIZE, pygame.HWSURFACE | pygame.DOUBLEBUF)
        pygame.display.set_caption(f"AGHAT SETHU - driving {EGO_NAME} ({PLATE_NUMBERS[EGO_NAME]})")
        hud_font = pygame.font.Font(None, 24)
        clock = pygame.time.Clock()
        driver = KeyboardDriver()
        spectator = world.get_spectator()
        spectator_pose = None

        stopped_hits = {}            # actor id -> actor held with brake + hand brake
        settling = {}                # actor id -> {actor, name, start_tick, impulse}: coasting
        light_contacts = {}          # actor id -> strongest impulse below the threshold
        ego_hits = []                # what the ego hit (for the final report only)
        hold = carla.VehicleControl(throttle=0.0, steer=0.0, brake=1.0, hand_brake=True)
        coast = carla.VehicleControl(throttle=0.0, steer=0.0, brake=0.0, hand_brake=False)
        tick_index = 0
        ego_junctions = {"J1": False, "J2": False, "J3": False}
        names_by_id = {v.id: n for n, v in vehicles.items()}

        print("========== MANUAL DRIVING START ==========")
        print("[CONTROLS] W/S or Up/Down = throttle/brake | A/D or Left/Right = steer | "
              "SPACE = hand brake | Q = toggle reverse | ESC = quit")
        print("[CONTROLS] Click the pygame window first so it has keyboard focus.")
        last_status = 0.0
        # Contacts reported before the drive starts (spawn settling) never
        # count as hits.
        drive_start_frame = int(world.get_snapshot().frame)
        with hit_state["lock"]:
            hit_state["new"].clear()
        last_moving = {}             # name -> last sim time it was moving
        removed_vehicles = set()     # names CARLA destroyed mid-run (skipped from then on)
        next_stuck_report = None

        try:
            while not driver.quit:
                dt_ms = clock.tick(FPS) if REAL_TIME_PACING else clock.tick()

                # ---------- your input -> ego control (every tick) ----------
                ego.apply_control(driver.poll(pygame, dt_ms))

                # ---------- vehicles the ego hit ----------
                # 1) a contact counts only above HIT_MIN_IMPULSE_NS;
                # 2) the hit vehicle leaves autopilot and COASTS - physics, not
                #    this script, decides how it moves after the impact;
                # 3) only once it has slowed on its own (or after the settle
                #    limit) is it held with full brake + hand brake.
                tick_index += 1
                with hit_state["lock"]:
                    new_events, hit_state["new"] = hit_state["new"], []
                for actor_id, t_hit, frame_hit, impulse in new_events:
                    if frame_hit <= drive_start_frame:
                        continue
                    if actor_id in stopped_hits:
                        continue
                    if actor_id in settling:
                        settling[actor_id]["impulse"] = max(settling[actor_id]["impulse"], impulse)
                        continue
                    name = names_by_id.get(actor_id)
                    if impulse < HIT_MIN_IMPULSE_NS:
                        if impulse > light_contacts.get(actor_id, -1.0):
                            if actor_id not in light_contacts:
                                print(f"[EGO CONTACT] light contact with {name or actor_id} "
                                      f"(impulse {impulse:.0f} N*s < {HIT_MIN_IMPULSE_NS:.0f}): "
                                      f"ignored", flush=True)
                            light_contacts[actor_id] = impulse
                        continue
                    actor = vehicles.get(name) if name else world.get_actor(actor_id)
                    if actor is None:
                        continue
                    try:
                        actor.set_autopilot(False, tm.get_port())
                    except Exception:
                        pass
                    settling[actor_id] = {"actor": actor, "name": name, "start_tick": tick_index,
                                          "impulse": impulse, "frame": frame_hit}
                    ego_hits.append({"vehicle_id": name or str(actor.type_id),
                                     "plate": PLATE_NUMBERS.get(name) if name else None,
                                     "timestamp_sim": t_hit, "frame": frame_hit,
                                     "impulse_ns": round(impulse, 1)})
                    print(f"[EGO HIT] {EGO_NAME} hit {name or actor.type_id} "
                          f"(actor {actor_id}) at t={t_hit:.2f}s frame={frame_hit} "
                          f"impulse={impulse:.0f} N*s: autopilot off, coasting until it settles",
                          flush=True)
                for actor_id, info in list(settling.items()):
                    actor = info["actor"]
                    try:
                        if not actor.is_alive:
                            del settling[actor_id]
                            continue
                        waited = tick_index - info["start_tick"]
                        speed_now = speed_kmh(actor)
                        if waited >= HIT_MIN_SETTLE_TICKS and (
                                speed_now <= HIT_HOLD_BELOW_SPEED_KMH or waited >= HIT_MAX_SETTLE_TICKS):
                            del settling[actor_id]
                            stopped_hits[actor_id] = actor
                            print(f"[HIT HOLD] tick={tick_index} actor={actor_id} "
                                  f"vehicle={info['name'] or actor.type_id} "
                                  f"plate={PLATE_NUMBERS.get(info['name'], 'n/a') if info['name'] else 'n/a'} "
                                  f"impulse={info['impulse']:.0f} N*s speed={speed_now:.1f} km/h "
                                  f"after {waited} ticks -> full brake + hand brake", flush=True)
                        else:
                            actor.apply_control(coast)
                    except Exception:
                        pass
                for actor in stopped_hits.values():
                    try:
                        if actor.is_alive:
                            actor.apply_control(hold)
                    except Exception:
                        pass

                # Exactly one world tick per simulation step.
                try:
                    current_frame = int(world.tick())
                    frame_state = {}
                    for vehicle_name, vehicle in vehicles.items():
                        if vehicle_name in removed_vehicles:
                            continue
                        if not vehicle.is_alive:
                            # CARLA can destroy an actor mid-run (e.g. after a
                            # crash); skip it from now on instead of failing.
                            removed_vehicles.add(vehicle_name)
                            print(f"[VEHICLE REMOVED] {vehicle_name} was destroyed by CARLA "
                                  f"at frame {current_frame}; skipping it from now on", flush=True)
                            # Its sensors are now attached to nothing; a parentless
                            # collision sensor crashed the CARLA server (S9a, run_37).
                            orphans = [truth_sensors.get(vehicle_name)]
                            if multimodal is not None and vehicle_name in multimodal.states:
                                orphans += [multimodal.states[vehicle_name].get("imu_sensor"),
                                            multimodal.states[vehicle_name].get("gnss_sensor")]
                            for orphan in orphans:
                                try:
                                    if orphan is not None and orphan.is_alive:
                                        orphan.stop()
                                        orphan.destroy()
                                except Exception as exc:
                                    print(f"[VEHICLE REMOVED] {vehicle_name} sensor cleanup: "
                                          f"{type(exc).__name__}: {exc}", flush=True)
                            continue
                        try:
                            frame_state[vehicle_name] = transform_tuple(vehicle.get_transform())
                        except Exception as exc:
                            print(
                                f"[TRANSFORM SNAPSHOT WARNING] {vehicle_name}: "
                                f"{type(exc).__name__}: {exc}", flush=True
                            )
                    vehicle_transform_history[current_frame] = frame_state
                    while len(vehicle_transform_history) > history_limit:
                        oldest = next(iter(vehicle_transform_history))
                        del vehicle_transform_history[oldest]
                except Exception as exc:
                    print(
                        f"[WORLD TICK ERROR] type={type(exc).__name__} "
                        f"message={exc}",
                        flush=True,
                    )
                    raise

                # ---------- chase spectator ----------
                try:
                    spectator_pose = chase_transform(ego.get_transform(), spectator_pose)
                    spectator.set_transform(spectator_pose)
                except Exception:
                    pass

                # Camera sensor callbacks have now produced the newest images.
                # Overlay rendering and video encoding stay on this main thread.
                record_latest_camera_frames()

                if multimodal is not None:
                    multimodal.update_rfid()
                    # A detector error must never end the drive (run_38 stopped
                    # at t=99 s on an escaped exception here).
                    try:
                        multimodal.process_pending_associations(
                            float(world.get_snapshot().timestamp.elapsed_seconds)
                        )
                    except Exception as exc:
                        print(f"[CRASH DETECTOR ERROR] {type(exc).__name__}: {exc}", flush=True)
                        traceback.print_exc()

                ego_loc = ego.get_location()
                for key, junction in (("J1", j1), ("J2", j2), ("J3", j3)):
                    if hdist(ego_loc, junction.bounding_box.location) <= 18.0:
                        ego_junctions[key] = True

                # ---------- pygame view ----------
                with chase_lock:
                    view = chase_frame["image"]
                if view is not None:
                    display.blit(pygame.surfarray.make_surface(view.swapaxes(0, 1)), (0, 0))
                else:
                    display.fill((20, 20, 24))
                draw_hud(pygame, display, hud_font, (
                    f"{EGO_NAME}  {PLATE_NUMBERS[EGO_NAME]}   {speed_kmh(ego):5.1f} km/h   "
                    f"{'REVERSE' if driver.reverse else 'DRIVE'}"
                    f"{'   HAND BRAKE' if driver.control.hand_brake else ''}",
                    f"throttle {driver.control.throttle:.1f}  brake {driver.control.brake:.1f}  "
                    f"steer {driver.control.steer:+.2f}",
                    f"vehicles hit: {', '.join(h['vehicle_id'] for h in ego_hits) or 'none'}",
                    "W/S throttle/brake  A/D steer  SPACE hand brake  Q reverse  ESC quit",
                ))
                pygame.display.flip()

                sim_now = float(world.get_snapshot().timestamp.elapsed_seconds)
                for name in VEHICLE_IDS:
                    if name == EGO_NAME or name in removed_vehicles:
                        continue
                    if name not in last_moving or speed_kmh(vehicles[name]) > STUCK_SPEED_KMH:
                        last_moving[name] = sim_now
                if next_stuck_report is None:
                    next_stuck_report = sim_now + STUCK_REPORT_EVERY_S
                elif sim_now >= next_stuck_report:
                    next_stuck_report = sim_now + STUCK_REPORT_EVERY_S
                    stuck = []
                    for name, since in last_moving.items():
                        if sim_now - since <= STUCK_AFTER_S or name in removed_vehicles:
                            continue
                        v = vehicles[name]
                        try:
                            light = v.get_traffic_light_state() if v.is_at_traffic_light() else None
                        except Exception:
                            light = None
                        stuck.append(
                            f"{name}(actor {v.id}, {PLATE_NUMBERS[name]}, still {sim_now - since:.0f}s, "
                            f"red_light={'yes' if str(light).endswith('Red') else 'no'}, "
                            f"{'HIT-held' if v.id in stopped_hits or v.id in settling else 'autopilot ' + ('ON' if autopilot_on.get(name) else 'OFF')})"
                        )
                    print(f"[STUCK CHECK t={sim_now:.0f}s] " + ("; ".join(stuck) if stuck
                          else "all traffic moved within the last 30 s"), flush=True)

                if time.time() - last_status >= 2.5:
                    last_status = time.time()
                    print("\n[STATUS]")
                    for name in VEHICLE_IDS:
                        if name in removed_vehicles:
                            print(f" {name}: removed by CARLA")
                            continue
                        v = vehicles[name]
                        role = ("EGO (manual)" if name == EGO_NAME else
                                "HIT - held" if v.id in stopped_hits else
                                "HIT - coasting" if v.id in settling else
                                "TM autopilot" if name in secondary_tm_released else "-")
                        print(
                            f" {name}: ({v.get_location().x:7.1f},{v.get_location().y:7.1f}) "
                            f"speed={speed_kmh(v):5.1f} km/h  {role}"
                        )
                    print(f" [EGO JUNCTIONS] {ego_junctions}  [EGO HITS] "
                          f"{[h['vehicle_id'] for h in ego_hits] or 'none'}")
                    print(
                        f" [LIVE CAMERAS] J1={frame_counts[1]} frames, "
                        f"J2={frame_counts[2]} frames, J3={frame_counts[3]} frames"
                    )
                    if multimodal is not None:
                        _mm = multimodal.status()
                        for _vn in VEHICLE_IDS:
                            if _vn in _mm:
                                _s = _mm[_vn]
                                print(
                                    f" [MM {_vn}] "
                                    f"IMU={_s['imu_samples']} "
                                    f"GPS={_s['gps_samples']} "
                                    f"RFID={_s['rfid_reads']} "
                                    f"maxP={_s['max_crash_probability']:.4f} "
                                    f"crash={_s['crash_confirmed']} "
                                    f"escape={_s['escape_confirmed']}"
                                )
        except KeyboardInterrupt:
            print("\n[MANUAL] Ctrl+C - stopping the drive", flush=True)
        except Exception as exc:
            # Print it NOW: the cleanup below can abort the process before the
            # top-level handler prints anything (run_38 ended with no traceback).
            print(f"\n[DRIVE LOOP ERROR] {type(exc).__name__}: {exc}", flush=True)
            traceback.print_exc()
            sys.stdout.flush()
            raise

        # Finalize any queued IMU/GPS associations before reporting results.
        if multimodal is not None:
            try:
                for _ in range(20):
                    now_sim = float(world.get_snapshot().timestamp.elapsed_seconds)
                    multimodal.process_pending_associations(now_sim)
                    if not multimodal.pending_pair_candidates:
                        break
                    world.tick()
            except Exception as exc:
                print(
                    f"[PENDING ASSOCIATION FINALIZATION] "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )

        # ---------------------------------------------------------------
        # Validation
        # ---------------------------------------------------------------
        confirmed_pairs = sorted([list(p) for p in (
            multimodal.confirmed_collision_pairs if multimodal is not None else set())])
        print("\n========== FINAL VALIDATION (manual drive) ==========")
        print(f"Vehicles spawned: {len(vehicles)}/8")
        print("Vehicles the ego hit (ego collision sensor - report only, never given to detection): "
              + (", ".join(f"{h['vehicle_id']} @ t={h['timestamp_sim']:.2f}s" for h in ego_hits)
                 or "none"))
        print(f"Crash pairs confirmed by the IMU/GPS detector: {confirmed_pairs or 'none'}")
        for key in ("J1", "J2", "J3"):
            print(f"Ego passed {key}: {'YES' if ego_junctions[key] else 'no'}")
        print(f"Video recording: {'PASS' if not writer_errors and all(frame_counts.values()) else 'FAIL'}")
        print(f"Camera frames: {frame_counts}")
        if PLATE_OCCLUSION:
            print(f"Plate occlusion frames [no instance ids, with ids]: {occlusion_frames}")
        print("========================================")

        # Machine-readable final validation contract for the website/paper.
        try:
            mm_status = multimodal.status() if multimodal is not None else {}
            summary = {
                "version": "V31_MANUAL_ALL_VEHICLES",
                "ego_vehicle": EGO_NAME,
                # What physically happened, from the ego's collision sensor.
                "ground_truth": {"physical_collision_pairs": [
                    [EGO_NAME, h["vehicle_id"]] for h in ego_hits]},
                "ego_hits": ego_hits,
                "ego_junctions_passed": ego_junctions,
                "camera_frames": frame_counts,
                "video_recording_ok": bool(not writer_errors and all(frame_counts.values())),
                "confirmed_collision_pairs": confirmed_pairs,
                "confirmed_collision_event_count": len(confirmed_pairs),
                "vehicle_status": mm_status,
                "association_policy": {
                    "imu_candidate_probability_min": CRASH_CANDIDATE_MIN_PROB,
                    "contact_measure": "footprint gap (GPS pose + vehicle bounding box)",
                    "pair_max_footprint_gap_m": GPS_PAIR_MAX_GAP_M,
                    "contact_footprint_gap_m": GPS_CONTACT_GAP_M,
                    "either_vehicle_pre_speed_min_kmh": GPS_EITHER_PRE_SPEED_MIN_KMH,
                    "imu_physical_trigger_g": IMU_PHYSICAL_TRIGGER_G,
                    "min_relative_speed_kmh": GPS_MIN_RELATIVE_SPEED_KMH,
                    "min_pre_event_speed_kmh": GPS_MIN_PRE_EVENT_SPEED_KMH,
                    "min_closing_m": GPS_MIN_APPROACH_CLOSING_M,
                    "min_post_separation_m": GPS_MIN_POST_SEPARATION_M,
                    "required_score": GPS_PAIR_CONFIRMATION_SCORE,
                    "partner_imu_required_for_normal_confidence": True,
                    "partner_imu_min_probability": IMU_PARTNER_MIN_PROB,
                    "impact_signature": {
                        "g_force_min": IMU_IMPACT_G_MIN,
                        "jerk_min": IMU_IMPACT_JERK_MIN,
                        "rotational_min": IMU_IMPACT_ROTATIONAL_MIN,
                    },
                },
                "live_stream_contract": {
                    "junctions": ["J1", "J2", "J3"],
                    "websocket_endpoint_configured": bool(LIVE_WS_URL),
                    "camera_message_type": "camera_frame",
                    "evidence_message_types": ["imu_reading", "imu_detection", "gps_reading", "rfid_reading", "crash_alert", "vehicle_state"],
                },
            }
            with open(os.path.join(MULTIMODAL_OUT_DIR, "final_validation_summary.json"), "w", encoding="utf-8") as f:
                json.dump(summary, f, indent=2)
        except Exception as exc:
            print(f"[FINAL SUMMARY ERROR] {type(exc).__name__}: {exc}", flush=True)

    finally:

        if streamer is not None:
            try:
                streamer.close()
            except Exception as exc:
                print(f"[STREAM CLEANUP ERROR] {type(exc).__name__}: {exc}", flush=True)

        for _netra_log in (box_logger, frame_index):
            if _netra_log is not None:
                try:
                    _netra_log.close()
                except Exception as exc:
                    print(f"[NETRA CLEANUP ERROR] {type(exc).__name__}: {exc}", flush=True)

        if multimodal is not None:
            try:
                multimodal.close()
            except Exception as exc:
                print(
                    f"[MULTIMODAL CLEANUP ERROR] "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )

        print("[CLEANUP] Destroying actors...")
        for sensor in sensors:
            try:
                if sensor.is_alive:
                    sensor.stop()
                    sensor.destroy()
            except Exception:
                pass
        for camera in cameras.values():
            try:
                if camera.is_alive:
                    camera.stop()
                    camera.destroy()
            except Exception:
                pass
        try:
            if 'async_video' in locals() and async_video is not None:
                async_video.close()
            else:
                for writer in writers.values():
                    try:
                        writer.release()
                    except Exception:
                        pass
        except Exception as exc:
            print(f"[ASYNC VIDEO CLEANUP ERROR] {type(exc).__name__}: {exc}", flush=True)
        for vehicle in vehicles.values():
            try:
                if vehicle.is_alive:
                    vehicle.destroy()
            except Exception:
                pass
        try:
            tm.set_synchronous_mode(False)
        except Exception:
            pass
        try:
            world.apply_settings(original_settings)
        except Exception:
            pass
        if pygame_started:
            try:
                pygame.quit()
            except Exception:
                pass
        print("[CLEANUP] Done.")


if __name__ == "__main__":
    try:
        main()
    except BaseException as exc:
        # Never lose the actual exception when launched from an IDE/task runner.
        print("[FATAL]", type(exc).__name__, str(exc), flush=True)
        traceback.print_exc()
        try:
            log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug_frames", "run_scenario_last_error.log")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "w", encoding="utf-8") as log:
                traceback.print_exc(file=log)
        except Exception:
            pass
        raise
