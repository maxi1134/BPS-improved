"""Calibration from robot survey runs: every run makes BPS more accurate by
itself, but only when the change shows it does.

A robot run parks the calibration tag at spots whose true position is known.
At each stop, every receiver's median Bermuda distance to the tag, set against
the true 3-D distance, says how long that receiver reads, and how long the tag
reads overall. That is the same model auto-calibration fits from probe-to-probe
distances (calibration.py), with the tag standing in for a probe:

    log10(reading / true) ~= rx_j + b_tag   (+ walls, which only lengthen)

but not with the same loss. A probe's raw distance to another probe reads
long through walls and is almost never short, so auto-calibration's loss makes
a short reading expensive. The tag's readings are Bermuda's filtered distance
sensors, which read short as often as not (the median on four real runs: 6 dB
short), so the robot's rows take a symmetric robust loss (soft L1 at
ROBOT_F_SCALE): a fit near the median, which a wall's long reading can't drag.
rx_j becomes receiver j's correction (normalized like auto-calibration's, so
it only says how receivers differ) and b_tag the tag's ref-power trim
(tracker_ref_offsets), which is where a tracker's own absolute scale lives in
BPS.

Each run's stops are kept here (a Store of their own: the survey keeps only
its last MAX_RUNS runs). After every run, the candidates below are fitted on
all of them and checked on places they were not fitted on, by placing the tag
there with BPS's own trilaterate(). A candidate is applied only if it puts the
tag closer than what is in use now, by GATE_MARGIN_M on average and at most of
the places. Otherwise nothing changes, and the check says why.

    in_use    the corrections and trims BPS uses now, nothing fitted
    robot     gains and trim from the robot's stops alone (auto-calibration off)
    joint     the robot's stops inside auto-calibration's own probe solve (on)
    trim      the corrections in use, plus a trim fitted for the tag

When `joint` wins, auto-calibration's 15-minute re-solves keep the robot's
stops in from then on (joint_active): the stops of the runs that check saw,
not later ones no check has looked at. Receiver positions are never touched.

Validated on the robot's tag only: corrections apply to every tracker, the
tag's trim to the tag alone.
"""

import asyncio
import copy
import logging
import math
import time
from datetime import datetime, timezone

import numpy as np
from scipy.optimize import least_squares
from homeassistant.helpers.storage import Store

from . import survey_core as core
from .calibration import (
    CORRECTION_MAX,
    CORRECTION_MIN,
    DIFF_WEIGHT,
    GAUGE_WEIGHT,
    MIN_PAIRS,
    NEG_SCALE,
    NEG_SLOPE,
    POS_SCALE,
    AUTO_MIN_WINDOW,
    _floor_pairs,
    _normalize,
    calibration_hold,
    get_calibration_state,
    save_calibration_state,
    solve,
    solve_snapshot,
)
from .storage import BPS_FILE_LOCK, get_bps_data, get_bps_data_for_edit, save_bps_data

_LOGGER = logging.getLogger(__name__)

DOMAIN = "bps"
STORE_KEY = "bps_robot_calibration"
STORE_VERSION = 1

MIN_TRUE_M = 1.0           # a reading closer than this is mostly height and geometry
PLACE_LINK_M = core.SURVEY_NEW_SPOT_M   # stops this close are one place
MOVED_M = 0.3              # a receiver moved this far since a run: its readings are dropped
SCALE_TOL = 0.01           # a floor rescaled since a run: its stops are dropped
MAX_STOPS = 2000           # kept per floor and tracker, oldest dropped first
MIN_PLACES = 8             # before any check can apply a change
MIN_STOPS = 20
GATE_MARGIN_M = 0.03       # better on average by at least this, on held-out places
MAX_FOLDS = 10             # more places than this: grouped folds, to bound the time
# The robot's rows, together, against the probe pairs, together, in the joint
# solve: they are the truth about what BPS places (the tag, through the
# house), the pairs a stand-in (probe to probe, at mounting height) that keeps
# a receiver the robot rarely hears in line and follows drift between runs.
# A least-squares block's say is its summed SQUARED weights, so the robot's
# block gets ROBOT_SAY^2 times the pairs' whatever either's row count: more
# runs don't dilute it (see solve_joint). On four real runs the joint put the
# tag 1.07 m from the truth on held-out places at 1 (auto-calibration alone:
# 1.11 m), and 0.80 to 0.82 m anywhere from 2 to 8.
ROBOT_SAY = 3.0
ROBOT_F_SCALE = 0.1        # log10 units (3 dB): the robot rows' soft L1 knee
TRIM_MAX_DB = 20.0         # TRACKER_REF_OFFSET_MAX_DB
DB_PER_DECADE = 30.0       # BPS's trim: factor 10^(dB/30) (attenuation 3)
TRIM_EPSILON_DB = 0.05     # a trim change below this isn't worth a save
SEEN_RUNS_MAX = 500

CANDIDATE_LABELS = {
    "in_use": "what's in use now",
    "robot": "corrections and trim from the robot's stops",
    "joint": "auto-calibration with the robot's stops in it",
    "trim": "the tag's trim from the robot's stops",
}


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _xy(value):
    if isinstance(value, (list, tuple)) and len(value) >= 2 and _num(value[0]) and _num(value[1]):
        return float(value[0]), float(value[1])
    return None


# --------------------------------------------------------------------------- #
# Evidence: what a run leaves behind
# --------------------------------------------------------------------------- #
def fresh_readings(row, sensors, max_age, settle_s=core.STOP_SETTLE_S):
    """score_stop's per-receiver median Bermuda distance at one stop, from
    the readings BPS itself would have used: one older than max_age seconds
    (its `updated`, HA's last_updated, when the run recorded it) is a sensor
    stuck on a tag it lost, and the tracking loop drops it
    (READING_MAX_AGE_SECS). {receiver: metres}, with 3 readings or more."""
    t0 = float(row["t0"]) + settle_s
    t1 = float(row["t1"])
    by_receiver = {}
    for r in sensors:
        if not isinstance(r, dict) or r.get("ent") not in (None, row.get("tracker")):
            continue
        t, value = r.get("t"), r.get("value")
        if not (_num(t) and _num(value) and t0 <= t <= t1):
            continue
        updated = r.get("updated")
        if max_age and _num(updated) and t - updated > max_age:
            continue
        by_receiver.setdefault(r.get("receiver"), []).append(float(value))
    return {str(rid): core.percentile(v, 50) for rid, v in by_receiver.items()
            if rid is not None and len(v) >= 3}


def evidence_from_run(run_id, header, stop_rows, scores, sensors=None, max_age=None):
    """One record per kept stop of a scored run: where the robot stood, the
    tag's height, and per receiver the median Bermuda reading (metres, before
    BPS's correction and trim) with where that receiver was on the map then.
    The readings come from the run's recorded sensors when given (stale ones
    dropped: fresh_readings), else from score_stop's reading_m. A receiver
    the run's link check named (header["unlinked"]: left out of the solve, or
    read with another probe's distances) carries nothing. Stops with fewer
    than 3 receivers carry nothing."""
    layout = (header or {}).get("layout") or {}
    floors = layout.get("floors") or {}
    scales = (header or {}).get("scales") or {}
    unlinked = {str(f.get("receiver")) for f in ((header or {}).get("unlinked") or [])
                if isinstance(f, dict) and f.get("receiver")}
    scored = {s.get("label"): s for s in ((scores or {}).get("stops") or []) if isinstance(s, dict)}
    out = []
    for row in stop_rows or []:
        if not isinstance(row, dict) or row.get("valid") is not True:
            continue
        score = scored.get(row.get("label"))
        truth = _xy(row.get("truth_px"))
        floor = row.get("floor")
        info = floors.get(floor) or {}
        scale = info.get("scale") or scales.get(floor)
        if score is None or truth is None or not _num(scale) or scale <= 0:
            continue
        placed = info.get("receivers") or {}
        if sensors is not None and _num(row.get("t0")) and _num(row.get("t1")):
            readings = fresh_readings(row, sensors, max_age)
        else:
            readings = {rid: (r or {}).get("reading_m")
                        for rid, r in (score.get("receivers") or {}).items()}
        rx = {}
        for rid, reading in readings.items():
            pos = placed.get(rid) or {}
            if str(rid) in unlinked:
                continue
            if _num(reading) and reading > 0 and _num(pos.get("x")) and _num(pos.get("y")):
                rx[str(rid)] = [round(float(reading), 4), round(float(pos["x"]), 1),
                                round(float(pos["y"]), 1)]
        if len(rx) < 3:
            continue
        height = row.get("height_m")
        out.append({
            "run": str(run_id), "t": float(row["t0"]) if _num(row.get("t0")) else None,
            "label": row.get("label"), "floor": floor, "tracker": row.get("tracker"),
            "truth": [round(truth[0], 1), round(truth[1], 1)],
            "h": float(height) if _num(height) else None, "scale": float(scale), "rx": rx,
        })
    return out


def evidence_from_payload(payload, max_age=None):
    """evidence_from_run for a raw run file (version 1 or 2; version 1's
    readings have no `updated`, so none is known stale)."""
    if not isinstance(payload, dict):
        return []
    header = payload.get("header") or {}
    sensors = payload.get("sensors")
    return evidence_from_run(payload.get("id") or header.get("run_id"), header,
                             payload.get("stops"), payload.get("scores"),
                             sensors if isinstance(sensors, list) else None, max_age)


def merge_evidence(kept, new, max_stops=MAX_STOPS):
    """kept + new, without a run twice, capped per floor and tracker (the
    oldest go first)."""
    runs = {s.get("run") for s in new}
    merged = [s for s in kept if s.get("run") not in runs] + list(new)
    merged.sort(key=lambda s: (s.get("t") or 0.0))
    by_key = {}
    for s in merged:
        by_key.setdefault((s.get("floor"), s.get("tracker")), []).append(s)
    out = []
    for stops in by_key.values():
        out.extend(stops[-max_stops:])
    out.sort(key=lambda s: (s.get("t") or 0.0))
    return out


# --------------------------------------------------------------------------- #
# The house as it is now
# --------------------------------------------------------------------------- #
def _receiver_height(rx):
    h = rx.get("height")
    return float(h) if _num(h) and 0 <= h <= 10 else None


def _in_use_log(floor_info):
    """log10 of every receiver's correction in use (0 for none)."""
    out = {}
    for rid, rx in (floor_info.get("receivers") or {}).items():
        c = rx.get("correction")
        out[rid] = math.log10(c) if _num(c) and c > 0 else 0.0
    return out


def usable_stops(stops, floor_name, floor_info):
    """The stops of this floor still comparable with the layout now: same
    scale, and per stop only the receivers still placed where they were."""
    scale = floor_info.get("scale")
    placed = floor_info.get("receivers") or {}
    if not _num(scale) or scale <= 0:
        return []
    out = []
    for s in stops:
        if s.get("floor") != floor_name or not _num(s.get("scale")):
            continue
        if abs(s["scale"] / scale - 1.0) > SCALE_TOL:
            continue
        rx = {}
        for rid, (reading, x0, y0) in (s.get("rx") or {}).items():
            now = placed.get(rid)
            if now is None or math.hypot(now["x"] - x0, now["y"] - y0) / scale > MOVED_M:
                continue
            rx[rid] = reading
        if len(rx) >= 3:
            out.append({**s, "rx_now": rx})
    return out


def place_ids(stops, scale, link_m=PLACE_LINK_M):
    """Stops within link_m of each other (single linkage) are one place.
    Returns a place index per stop, numbered by first appearance."""
    n = len(stops)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    cell = link_m * scale
    grid = {}
    for i, s in enumerate(stops):
        x, y = s["truth"]
        grid.setdefault((math.floor(x / cell), math.floor(y / cell)), []).append(i)
    for (gx, gy), members in grid.items():
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid.get((gx + dx, gy + dy), ()):
                    for i in members:
                        if i < j and math.hypot(stops[i]["truth"][0] - stops[j]["truth"][0],
                                                stops[i]["truth"][1] - stops[j]["truth"][1]) <= cell:
                            ri, rj = find(i), find(j)
                            if ri != rj:
                                parent[max(ri, rj)] = min(ri, rj)
    numbering, out = {}, []
    for i in range(n):
        out.append(numbering.setdefault(find(i), len(numbering)))
    return out


def fit_rows(stops, floor_info, places, receivers=None):
    """(receiver, tracker, log10(reading/true), weight) for every reading at
    least MIN_TRUE_M from the truth (of the given receivers only, if any).
    A place's k stops share one stop's weight (1/k each): a spot's readings
    repeat, visit after visit, so the spots the plan keeps driving don't
    outvote the new ones. The loss squares the weights, so such a place's say
    is 1/k of a place visited once, not equal to it. Equal say (1/sqrt(k)
    each) was tried: on four real runs (20 places, 1 to 10 visits each) it
    put the tag 0.96 m from the truth on held-out places against 0.82 m."""
    scale = floor_info["scale"]
    placed = floor_info.get("receivers") or {}
    per_place = {}
    for p in places:
        per_place[p] = per_place.get(p, 0) + 1
    rows = []
    for s, p in zip(stops, places):
        tx, ty = s["truth"]
        for rid, reading in s["rx_now"].items():
            if receivers is not None and rid not in receivers:
                continue
            rx = placed[rid]
            horizontal = math.hypot(rx["x"] - tx, rx["y"] - ty) / scale
            h = _receiver_height(rx)
            true_m = math.hypot(horizontal, h - s["h"]) if h is not None and s.get("h") is not None \
                else horizontal
            if true_m < MIN_TRUE_M:
                continue
            rows.append((rid, s.get("tracker"), math.log10(reading / true_m),
                         1.0 / (1.0 + true_m) / per_place[p]))
    return rows


def checked_receivers(stops, places, groups):
    """The receivers heard in at least two held-out groups: only those can
    have had a fitted value scored (a receiver heard at one group's places
    only is unfitted whenever those places are the held-out ones)."""
    group_of = {p: g for g, members in enumerate(groups) for p in members}
    seen = {}
    for s, p in zip(stops, places):
        for rid in s["rx_now"]:
            seen.setdefault(rid, set()).add(group_of.get(p))
    return {rid for rid, gs in seen.items() if len(gs) >= 2}


# --------------------------------------------------------------------------- #
# Fits
# --------------------------------------------------------------------------- #
def _rho(e):
    """calibration.solve's asymmetric loss: a reading longer than predicted
    (walls) is cheap, a shorter one (physically impossible) expensive."""
    e_pos = np.clip(e, 0.0, None)
    e_neg = np.clip(-e, 0.0, None)
    return POS_SCALE * np.log1p(e_pos / POS_SCALE) - NEG_SLOPE * NEG_SCALE * np.log1p(e_neg / NEG_SCALE)


def _drho(e):
    return np.where(e >= 0.0, 1.0 / (1.0 + np.clip(e, 0.0, None) / POS_SCALE),
                    NEG_SLOPE / (1.0 + np.clip(-e, 0.0, None) / NEG_SCALE))


def _sym(e, f=ROBOT_F_SCALE):
    """A residual whose square is soft L1 (least_squares' "soft_l1", but per
    row): quadratic near 0, linear beyond f, the same either side."""
    u = e / f
    return np.sign(u) * f * np.sqrt(2.0 * (np.sqrt(1.0 + u * u) - 1.0))


def _dsym(e, f=ROBOT_F_SCALE):
    u = e / f
    g = np.sqrt(2.0 * (np.sqrt(1.0 + u * u) - 1.0))
    with np.errstate(divide="ignore", invalid="ignore"):
        d = np.abs(u) / (g * np.sqrt(1.0 + u * u))
    return np.where(g > 1e-12, d, 1.0)


def fit_robot(rows, in_use_log, in_use_trims_db, trim_only=False):
    """Corrections and trims from robot rows alone.

    corrected log ratio = log10(reading/true) + log10(correction) + log10(trim),
    fitted with the symmetric robust loss (_sym). The corrections fitted are shifted, with
    the trims taking the opposite shift, so that their geometric mean equals
    the one in use for the same receivers: robot corrections change how the
    receivers differ, never the overall scale every other tracker sees. With
    trim_only, the corrections in use stay and only the trims are fitted.

    Returns ({receiver: correction} for the receivers in the rows,
    {tracker: trim dB})."""
    receivers = sorted({r[0] for r in rows})
    trackers = sorted({r[1] for r in rows})
    if not receivers or not trackers:
        raise ValueError("no robot readings to fit")
    ri = {r: i for i, r in enumerate(receivers)}
    ti = {t: i for i, t in enumerate(trackers)}
    y = np.array([r[2] for r in rows])
    w = np.array([r[3] for r in rows])
    r_idx = np.array([ri[r[0]] for r in rows])
    t_idx = np.array([ti[r[1]] for r in rows])
    target = float(np.mean([in_use_log.get(r, 0.0) for r in receivers]))
    c_fixed = np.array([in_use_log.get(r, 0.0) for r in receivers])
    nr, nt = len(receivers), len(trackers)
    c_lo, c_hi = math.log10(CORRECTION_MIN), math.log10(CORRECTION_MAX)
    t_lim = TRIM_MAX_DB / DB_PER_DECADE
    t0 = np.array([np.clip((in_use_trims_db.get(t) or 0.0) / DB_PER_DECADE, -t_lim, t_lim)
                   for t in trackers])

    if trim_only:
        def split(x):
            return c_fixed, x
        x0, lo, hi = t0, np.full(nt, -t_lim), np.full(nt, t_lim)
    else:
        def split(x):
            return x[:nr], x[nr:]
        x0 = np.concatenate([np.clip(c_fixed, c_lo, c_hi), t0])
        lo = np.concatenate([np.full(nr, c_lo), np.full(nt, -t_lim)])
        hi = np.concatenate([np.full(nr, c_hi), np.full(nt, t_lim)])

    def residuals(x):
        c, t = split(x)
        e = y + c[r_idx] + t[t_idx]
        res = _sym(e) * w
        if not trim_only:
            res = np.append(res, GAUGE_WEIGHT * (np.mean(c) - target))
        return res

    def jacobian(x):
        c, t = split(x)
        e = y + c[r_idx] + t[t_idx]
        d = _dsym(e) * w
        rows_n = len(y)
        if trim_only:
            jac = np.zeros((rows_n, nt))
            jac[np.arange(rows_n), t_idx] = d
            return jac
        jac = np.zeros((rows_n + 1, nr + nt))
        jac[np.arange(rows_n), r_idx] = d
        jac[np.arange(rows_n), nr + t_idx] = d
        jac[rows_n, :nr] = GAUGE_WEIGHT / nr
        return jac

    fit = least_squares(residuals, x0, jac=jacobian, bounds=(lo, hi), method="trf")
    c, t = split(fit.x)
    c, t = np.array(c, dtype=float), np.array(t, dtype=float)
    if not trim_only:
        shift = target - float(np.mean(c))
        c, t = c + shift, t - shift
    corrections = {} if trim_only else {
        r: round(min(CORRECTION_MAX, max(CORRECTION_MIN, 10.0 ** float(c[i]))), 4)
        for r, i in ri.items()}
    trims = {k: round(max(-TRIM_MAX_DB, min(TRIM_MAX_DB, DB_PER_DECADE * float(t[i]))), 2)
             for k, i in ti.items()}
    return corrections, trims


def solve_joint(snap, floor_name, rows, say=ROBOT_SAY):
    """calibration.solve with the robot's rows in it: the tag is one more
    transmitter whose bias b_tag is free (outside the probes' gauge), and
    whose readings share each receiver's receive bias with the probes'. The
    probe pairs keep auto-calibration's asymmetric loss, the robot's rows
    take the symmetric one (see the module's docstring).
    The robot's block weighs `say`^2 times the pairs' block, whatever their
    counts: a block's pull in least squares is its summed squared weights, so
    that is what's matched (summed plain weights would let the robot's say
    fall as 1/rows). Corrections are normalized over the
    probes, as auto-calibration does, so a receiver only the tag hears is
    scaled like the rest.

    Returns ({receiver: correction}, {tracker: trim dB}, stats); raises
    ValueError with too few probe pairs."""
    pairs = _floor_pairs(snap, floor_name)
    if len(pairs) < MIN_PAIRS:
        raise ValueError(f"Only {len(pairs)} usable receiver pairs (need at least {MIN_PAIRS}).")
    participants = sorted({p[0] for p in pairs} | {p[1] for p in pairs})
    only_robot = sorted({r[0] for r in rows} - set(participants))
    all_rx = participants + only_robot
    trackers = sorted({r[1] for r in rows})
    n, m, k = len(participants), len(all_rx), len(trackers)
    p_index = {s: i for i, s in enumerate(participants)}
    a_index = {s: i for i, s in enumerate(all_rx)}
    t_index = {t: i for i, t in enumerate(trackers)}

    y_p = np.array([math.log10(p[3] / p[2]) for p in pairs])
    w_p = np.array([1.0 / (1.0 + p[2]) for p in pairs])
    tx_p = np.array([p_index[p[0]] for p in pairs])
    rx_p = np.array([a_index[p[1]] for p in pairs])
    by_key = {(p[0], p[1]): i for i, p in enumerate(pairs)}
    diff = [(i_ab, by_key[(b, a)]) for (a, b), i_ab in by_key.items()
            if a < b and (b, a) in by_key]
    d_ab = np.array([d[0] for d in diff], dtype=int)
    d_ba = np.array([d[1] for d in diff], dtype=int)
    y_r = np.array([r[2] for r in rows]) if rows else np.zeros(0)
    w_r = np.array([r[3] for r in rows]) if rows else np.zeros(0)
    if len(w_r) and (w_r * w_r).sum() > 0:
        w_r = w_r * (say * math.sqrt((w_p * w_p).sum() / (w_r * w_r).sum()))
    rx_r = np.array([a_index[r[0]] for r in rows], dtype=int) if rows else np.zeros(0, dtype=int)
    tk_r = np.array([t_index[r[1]] for r in rows], dtype=int) if rows else np.zeros(0, dtype=int)
    n_vars = m + n + k

    def parts(x):
        return x[:m], x[m:m + n], x[m + n:]

    def residuals(x):
        rx, tx, b = parts(x)
        res = _rho(y_p - (rx[rx_p] + tx[tx_p])) * w_p
        if len(diff):
            pred = (rx[rx_p[d_ab]] + tx[tx_p[d_ab]]) - (rx[rx_p[d_ba]] + tx[tx_p[d_ba]])
            res = np.append(res, DIFF_WEIGHT * (pred - (y_p[d_ab] - y_p[d_ba])))
        if len(y_r):
            res = np.append(res, _sym(y_r - (rx[rx_r] + b[tk_r])) * w_r)
        return np.append(res, GAUGE_WEIGHT * np.mean(tx))

    def jacobian(x):
        rx, tx, b = parts(x)
        blocks = []
        e = y_p - (rx[rx_p] + tx[tx_p])
        d = -_drho(e) * w_p
        jp = np.zeros((len(y_p), n_vars))
        jp[np.arange(len(y_p)), rx_p] += d
        jp[np.arange(len(y_p)), m + tx_p] += d
        blocks.append(jp)
        if len(diff):
            jd = np.zeros((len(diff), n_vars))
            rows_d = np.arange(len(diff))
            np.add.at(jd, (rows_d, rx_p[d_ab]), DIFF_WEIGHT)
            np.add.at(jd, (rows_d, m + tx_p[d_ab]), DIFF_WEIGHT)
            np.add.at(jd, (rows_d, rx_p[d_ba]), -DIFF_WEIGHT)
            np.add.at(jd, (rows_d, m + tx_p[d_ba]), -DIFF_WEIGHT)
            blocks.append(jd)
        if len(y_r):
            e = y_r - (rx[rx_r] + b[tk_r])
            d = -_dsym(e) * w_r
            jr = np.zeros((len(y_r), n_vars))
            jr[np.arange(len(y_r)), rx_r] += d
            jr[np.arange(len(y_r)), m + n + tk_r] += d
            blocks.append(jr)
        jg = np.zeros((1, n_vars))
        jg[0, m:m + n] = GAUGE_WEIGHT / n
        blocks.append(jg)
        return np.vstack(blocks)

    fit = least_squares(residuals, np.zeros(n_vars), jac=jacobian, bounds=(-1.0, 1.0),
                        method="trf")
    rx, tx, b = parts(fit.x)
    log_mean = float(np.mean([-rx[a_index[s]] for s in participants]))
    corrections = {s: round(min(CORRECTION_MAX, max(CORRECTION_MIN,
                                                   10.0 ** (-float(rx[i]) - log_mean))), 4)
                   for s, i in a_index.items()}
    trims = {t: round(max(-TRIM_MAX_DB, min(TRIM_MAX_DB,
                                            DB_PER_DECADE * (log_mean - float(b[i])))), 2)
             for t, i in t_index.items()}

    def typical(values):
        return float(np.median(np.abs(values))) if len(values) else 0.0
    stats = {
        "pairs_used": len(pairs), "bidirectional_pairs": len(diff), "robot_rows": len(y_r),
        "error_factor_before": round(10 ** typical(y_p), 3),
        "error_factor_after": round(10 ** typical(y_p - (rx[rx_p] + tx[tx_p])), 3),
        "pairs": pairs, "participants": participants,
    }
    return corrections, trims, stats


# --------------------------------------------------------------------------- #
# Placing a stop as BPS would
# --------------------------------------------------------------------------- #
def place_error_m(stop, floor_info, corrections, trim_factor, tracker_h, trilaterate, min_wr_m):
    """Where BPS's solver puts the tag from this stop's readings with these
    corrections and this trim, and how far that is from the truth (m), or None
    when it can't place it. Fed as update_receiver_radii feeds it: correction
    x trim, then the slant to horizontal with the floored projection, the
    measured slant as the weight radius, the floor's bounds."""
    scale = floor_info["scale"]
    placed = floor_info.get("receivers") or {}
    pts, xs, ys = [], [], []
    for rid, reading in stop["rx_now"].items():
        rx = placed[rid]
        c = corrections.get(rid)
        d = reading * (c if _num(c) and c > 0 else 1.0) * trim_factor
        horizontal = d
        h = _receiver_height(rx)
        if h is not None:
            dz = h - tracker_h
            floor_sq = min(d * d, min_wr_m * min_wr_m)
            horizontal = math.sqrt(max(d * d - dz * dz, floor_sq))
        pts.append((rx["x"], rx["y"], scale * horizontal, 1.0, scale * d))
        xs.append(rx["x"])
        ys.append(rx["y"])
    if len(pts) < 3:
        return None
    for zone in floor_info.get("zones") or []:
        for p in zone.get("cords") or []:
            if _xy(p):
                xs.append(float(p[0]))
                ys.append(float(p[1]))
    margin = 0.1 * max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
    bounds = (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)
    fix = trilaterate(pts, bounds=bounds, min_weight_radius=min_wr_m * scale)
    if fix is None:
        return None
    return math.hypot(fix[0] - stop["truth"][0], fix[1] - stop["truth"][1]) / scale


# --------------------------------------------------------------------------- #
# The check
# --------------------------------------------------------------------------- #
def folds_for(places, max_folds=MAX_FOLDS):
    """Held-out groups: one place each, or places dealt round-robin into
    max_folds groups once there are more."""
    n = max(places) + 1 if places else 0
    if n <= max_folds:
        return [[p] for p in range(n)]
    groups = [[] for _ in range(max_folds)]
    for p in range(n):
        groups[p % max_folds].append(p)
    return groups


def enough(stops, floor_name, layout):
    """(enough to check, why not): MIN_STOPS usable stops at MIN_PLACES places."""
    info = core.layout_snapshot(layout if isinstance(layout, dict) else {})["floors"].get(floor_name)
    if not info or not info.get("scale"):
        return False, f"Floor '{floor_name}' has no scale in the BPS layout."
    usable = usable_stops(stops, floor_name, info)
    places = place_ids(usable, info["scale"]) if usable else []
    n_places = max(places) + 1 if places else 0
    if len(usable) < MIN_STOPS or n_places < MIN_PLACES:
        return False, (f"{len(usable)} stop(s) at {n_places} place(s) so far; a check needs "
                       f"{MIN_STOPS} stops at {MIN_PLACES} places.")
    return True, None


def check(stops, floor_name, layout, trilaterate, min_wr_m, tracker_height, probe_snap=None):
    """Every candidate fitted with each fold's places left out, and scored on
    them; the decision; and, for the winner, its corrections and trims fitted
    on everything. Pure: the caller applies."""
    snap = core.layout_snapshot(layout if isinstance(layout, dict) else {})
    info = snap["floors"].get(floor_name)
    report = {"floor": floor_name, "checked_at": time.time(), "stops": 0, "places": 0,
              "candidates": [], "decision": "not_enough", "chosen": None, "why": None}
    if not info or not info.get("scale"):
        report["why"] = f"Floor '{floor_name}' has no scale in the BPS layout."
        return report
    usable = usable_stops(stops, floor_name, info)
    places = place_ids(usable, info["scale"]) if usable else []
    n_places = max(places) + 1 if places else 0
    report.update(stops=len(usable), places=n_places)
    if len(usable) < MIN_STOPS or n_places < MIN_PLACES:
        report["why"] = (f"{len(usable)} stop(s) at {n_places} place(s) so far; a check needs "
                         f"{MIN_STOPS} stops at {MIN_PLACES} places.")
        return report

    in_log = _in_use_log(info)
    in_corr = {rid: 10.0 ** v for rid, v in in_log.items()}
    trims_now = {t: v for t, v in (snap.get("tracker_ref_offsets") or {}).items()
                 if _num(v) and abs(v) <= TRIM_MAX_DB}
    trackers = sorted({s.get("tracker") for s in usable})
    heights = {t: tracker_height(layout, t) for t in trackers}

    kinds = ["in_use", "trim"]
    if probe_snap is not None:
        kinds.insert(1, "joint")
    else:
        kinds.insert(1, "robot")

    def fit(kind, train, receivers=None):
        """(corrections to place with, trims to place with, the corrections
        the candidate changes)."""
        rows = fit_rows(train, info, place_ids(train, info["scale"]), receivers)
        if kind == "trim":
            _c, trims = fit_robot(rows, in_log, trims_now, trim_only=True)
            return dict(in_corr), {**trims_now, **trims}, {}
        if kind == "robot":
            fitted, trims = fit_robot(rows, in_log, trims_now)
        else:
            fitted, trims, _stats = solve_joint(probe_snap, floor_name, rows)
        fitted = {rid: c for rid, c in fitted.items() if rid in info["receivers"]}
        return {**in_corr, **fitted}, {**trims_now, **trims}, fitted

    def errors(stops_idx, corrections, trims):
        out = {}
        for i in stops_idx:
            s = usable[i]
            factor = 10.0 ** ((trims.get(s.get("tracker")) or 0.0) / DB_PER_DECADE)
            out[i] = place_error_m(s, info, corrections, factor, heights[s.get("tracker")],
                                   trilaterate, min_wr_m)
        return out

    held = {kind: {} for kind in kinds}
    # What's in use is scored on every stop. After an apply that is in
    # sample (the corrections in use were fitted on these stops), so it
    # looks a little better than it is, and the bar for the next change is a
    # little higher than GATE_MARGIN_M: never lower.
    held["in_use"] = errors(range(len(usable)), in_corr, trims_now)
    failed = {}
    groups = folds_for(places)
    for group in groups:
        out_set = set(group)
        test = [i for i, p in enumerate(places) if p in out_set]
        train = [s for s, p in zip(usable, places) if p not in out_set]
        for kind in kinds[1:]:
            if kind in failed:
                continue
            try:
                corrections, trims, _changed = fit(kind, train)
            except (ValueError, np.linalg.LinAlgError) as e:
                failed[kind] = str(e)
                continue
            held[kind].update(errors(test, corrections, trims))

    def per_place(errs):
        sums = {}
        for i, p in enumerate(places):
            e = errs.get(i)
            if e is not None and held["in_use"].get(i) is not None:
                sums.setdefault(p, []).append(e)
        return {p: sum(v) / len(v) for p, v in sums.items()}

    base = per_place(held["in_use"])
    base_mean = sum(base.values()) / len(base) if base else None
    best = None
    for kind in kinds:
        entry = {"kind": kind, "label": CANDIDATE_LABELS[kind]}
        if kind in failed:
            entry["error"] = failed[kind]
            report["candidates"].append(entry)
            continue
        mine = per_place(held[kind])
        common = [p for p in base if p in mine]
        if not common:
            entry["error"] = "it placed no held-out stop"
            report["candidates"].append(entry)
            continue
        mean = sum(mine[p] for p in common) / len(common)
        ref = sum(base[p] for p in common) / len(common)
        wins = sum(1 for p in common if mine[p] < base[p])
        entry.update(error_m=round(mean, 3), in_use_m=round(ref, 3), places=len(common), wins=wins,
                     passes=kind != "in_use" and ref - mean >= GATE_MARGIN_M and wins * 2 > len(common))
        report["candidates"].append(entry)
        if entry["passes"] and (best is None or mean < best[1]):
            best = (kind, mean)
    report["in_use_m"] = round(base_mean, 3) if base_mean is not None else None
    if best is None:
        report["decision"] = "kept"
        others = [c for c in report["candidates"] if c["kind"] != "in_use" and "error_m" in c]
        top = min(others, key=lambda c: c["error_m"]) if others else None
        report["why"] = ("No candidate could be fitted." if top is None else
                         f"Best was {top['error_m']:.2f} m against {top['in_use_m']:.2f} m in use, "
                         f"better at {top['wins']} of {top['places']} places; a change needs "
                         f"{GATE_MARGIN_M:.2f} m better at most places.")
        return report
    kind = best[0]
    try:
        # Fitted on every stop, but only for the receivers a held-out score
        # tried a fitted value on: the others keep what's in use, as they did
        # for the places that hear them.
        _corrections, trims, changed = fit(kind, usable, checked_receivers(usable, places, groups))
    except (ValueError, np.linalg.LinAlgError) as e:
        report.update(decision="kept", why=f"The final fit failed: {e}")
        return report
    report.update(decision="apply", chosen=kind, corrections=changed,
                  trims_db={t: trims[t] for t in trackers if t in trims},
                  runs=sorted({str(s.get("run")) for s in usable}))
    entry = next(c for c in report["candidates"] if c["kind"] == kind)
    report["why"] = (f"{entry['error_m']:.2f} m against {entry['in_use_m']:.2f} m in use on places "
                     f"it wasn't fitted on, better at {entry['wins']} of {entry['places']}.")
    return report


def joint_auto_result(snap, floor_name, stops, layout):
    """auto-calibration's solve of a floor while the robot's stops are in it
    (a check picked `joint`): its usual report (calibration.solve, which raises
    ValueError as usual), with the corrections of the joint solve and the
    tags' trims (robot_trims_db) to apply alongside."""
    result = solve(snap, floor_name)
    rows = joint_rows(stops, floor_name, layout)
    if not rows:
        return result
    corrections, trims, stats = solve_joint(snap, floor_name, rows)
    result = dict(result)
    result["receivers"] = corrections
    result["rx_bias_db_equident"] = {slug: round(-DB_PER_DECADE * math.log10(c), 1)
                                     for slug, c in corrections.items()}
    result["error_factor_after"] = stats["error_factor_after"]
    result["matrix"] = [{**row, "corrected_m": round(row["measured_m"]
                                                     * corrections.get(row["rx"], 1.0), 2)}
                        for row in result.get("matrix") or []]
    result["robot"] = {"rows": stats["robot_rows"], "trims_db": trims}
    result["robot_trims_db"] = trims
    return result


def joint_rows(stops, floor_name, layout):
    """The robot rows auto-calibration's joint re-solve takes, built against
    the layout now."""
    snap = core.layout_snapshot(layout if isinstance(layout, dict) else {})
    info = snap["floors"].get(floor_name)
    if not info or not info.get("scale"):
        return []
    usable = usable_stops(stops, floor_name, info)
    if not usable:
        return []
    places = place_ids(usable, info["scale"])
    return fit_rows(usable, info, places, checked_receivers(usable, places, folds_for(places)))


# --------------------------------------------------------------------------- #
# State and the Home Assistant side
# --------------------------------------------------------------------------- #
def _empty_state():
    # joint: {floor: {"runs": [the runs the check that picked it saw],
    #                 "trim": whether its re-solves set the tag's trim}}
    # trim_owner: {tracker: the floor whose check last set its trim}
    return {"version": 1, "enabled": True, "evidence": [], "seen_runs": [], "backfilled": False,
            "joint": {}, "last": {}, "previous": {}, "trim_owner": {}, "autocal_checked": True}


def _joint_entry(value):
    if isinstance(value, dict) and isinstance(value.get("runs"), list):
        return {"runs": [str(r) for r in value["runs"] if isinstance(r, str)],
                "trim": value.get("trim") is not False}
    return None


def _normalize_state(raw):
    state = _empty_state()
    if not isinstance(raw, dict):
        return state
    if isinstance(raw.get("enabled"), bool):
        state["enabled"] = raw["enabled"]
    state["evidence"] = [s for s in raw.get("evidence") or [] if isinstance(s, dict)
                         and isinstance(s.get("rx"), dict) and _xy(s.get("truth"))]
    state["seen_runs"] = [r for r in raw.get("seen_runs") or [] if isinstance(r, str)][-SEEN_RUNS_MAX:]
    state["backfilled"] = raw.get("backfilled") is True
    for key in ("joint", "last", "previous", "trim_owner"):
        if isinstance(raw.get(key), dict):
            state[key] = {k: v for k, v in raw[key].items() if isinstance(k, str)}
    state["joint"] = {k: e for k, e in ((k, _joint_entry(v)) for k, v in state["joint"].items()) if e}
    state["trim_owner"] = {k: v for k, v in state["trim_owner"].items() if isinstance(v, str)}
    state["autocal_checked"] = raw.get("autocal_checked") is not False
    return state


def _when(entry):
    """When a kept entry was made (a check's checked_at, an undo's at), or 0."""
    value = entry.get("checked_at", entry.get("at")) if isinstance(entry, dict) else None
    return value if _num(value) else 0.0


def _layout_floor_names(layout):
    floors = (layout.get("floor") or []) if isinstance(layout, dict) else []
    return {f["name"] for f in floors if isinstance(f, dict) and isinstance(f.get("name"), str)}


def _spelled(names, floor_name):
    """A floor name as the layout spells it: BPS tells floors apart by name,
    ignoring case and spaces at either end (the panel never makes two that
    differ only so).
    The name itself when the layout has it, or has no one floor it could be."""
    if not isinstance(floor_name, str) or floor_name in names:
        return floor_name
    same = [n for n in names if _normalize(n) == _normalize(floor_name)]
    return same[0] if len(same) == 1 else floor_name


class RobotCalibration:
    """The evidence store, the checks after each run and their outcome."""

    def __init__(self, hass):
        self.hass = hass
        self._store = Store(hass, STORE_VERSION, STORE_KEY)
        self.data = None
        self._load_lock = asyncio.Lock()
        self._check_lock = asyncio.Lock()
        self._pending = {}       # floor -> checks asked for and not yet over
        self.tasks = set()

    @property
    def check_lock(self):
        """Held by a check while it runs, and by a floor rename
        (BPSRenameFloorAPI), so no check reads one name and writes another."""
        return self._check_lock

    def is_checking(self, floor_name=None):
        """A check is asked for or running (on this floor, or on any). Kept
        by the name as BPS compares it, so a floor spelled another way while
        its check waits still says so."""
        if floor_name is None:
            return any(self._pending.values())
        return self._pending.get(_normalize(floor_name), 0) > 0

    def _mark(self, floor_name, step):
        key = _normalize(floor_name)
        left = self._pending.get(key, 0) + step
        if left > 0:
            self._pending[key] = left
        else:
            self._pending.pop(key, None)

    async def async_ensure_loaded(self):
        if self.data is not None:
            return
        async with self._load_lock:
            if self.data is None:
                try:
                    raw = await self._store.async_load()
                except Exception as e:  # noqa: BLE001 - a bad file must not take BPS down
                    _LOGGER.warning("Robot calibration: couldn't load its state, starting empty: %s", e)
                    raw = None
                self.data = _normalize_state(raw)

    async def _save(self):
        await self._store.async_save(copy.deepcopy(self.data))

    # ---- evidence ------------------------------------------------------------
    async def async_add(self, records, run_id=None):
        await self.async_ensure_loaded()
        if run_id is not None:
            seen = [r for r in self.data["seen_runs"] if r != run_id] + [run_id]
            self.data["seen_runs"] = seen[-SEEN_RUNS_MAX:]
        if records:
            self.data["evidence"] = merge_evidence(self.data["evidence"], records)
        await self._save()

    async def async_backfill(self, payloads_by_id):
        """Runs the survey still has files for, once: so the runs made before
        this version count. payloads_by_id: {run id: loader -> payload}."""
        await self.async_ensure_loaded()
        if self.data["backfilled"]:
            return 0
        max_age = reading_max_age(self.hass)
        added = 0
        for run_id, load in payloads_by_id.items():
            if run_id in self.data["seen_runs"]:
                continue
            try:
                payload = await self.hass.async_add_executor_job(load)
            except Exception as e:  # noqa: BLE001 - one unreadable file skips one run
                _LOGGER.debug("Robot calibration: couldn't read run %s: %s", run_id, e)
                continue
            records = evidence_from_payload(payload, max_age)
            self.data["evidence"] = merge_evidence(self.data["evidence"], records)
            self.data["seen_runs"] = (self.data["seen_runs"] + [run_id])[-SEEN_RUNS_MAX:]
            added += len(records)
        self.data["backfilled"] = True
        await self._save()
        return added

    def evidence_for(self, floor_name):
        return [s for s in (self.data or {}).get("evidence") or [] if s.get("floor") == floor_name]

    async def async_match_floor_names(self, layout):
        """What's kept under a floor's name goes with the name as BPS compares
        it: kept under another spelling of a name the layout has, it moves to
        the layout's. Floors have no id, so a floor deleted, or made again
        under another name, keeps nothing; made again under the same name, it
        gets back what it had (the stops still pass the moved-receiver and
        scale checks). Saved when anything moved."""
        if self.data is None:
            return
        names = _layout_floor_names(layout)
        moved = False
        for old in sorted(self._kept_names() - names):
            new = _spelled(names, old)
            if new != old:
                self._move_floor(old, new)
                moved = True
        if moved:
            await self._save()

    def resolve_floor(self, floor_name, layout=None):
        """The layout's spelling of a floor name (_spelled), for a run, a
        check or the panel that has it another way."""
        return _spelled(_layout_floor_names(get_bps_data(self.hass) if layout is None else layout),
                        floor_name)

    def _kept_names(self):
        data = self.data
        names = {s.get("floor") for s in data["evidence"]} | set(data["last"]) | set(data["previous"]) \
            | set(data["joint"]) | set(data["trim_owner"].values())
        for prev in data["previous"].values():
            if isinstance(prev, dict) and isinstance(prev.get("trim_owner"), dict):
                names |= set(prev["trim_owner"].values())
        return {n for n in names if isinstance(n, str)}

    def _move_floor(self, old, new):
        data = self.data
        for stop in data["evidence"]:
            if stop.get("floor") == old:
                stop["floor"] = new
        for key in ("last", "previous", "joint"):
            entry = data[key].pop(old, None)
            # Kept under both spellings: the newer stays.
            if entry is not None and (new not in data[key] or _when(entry) > _when(data[key][new])):
                data[key][new] = entry
        owners = [data["trim_owner"]] + [p["trim_owner"] for p in data["previous"].values()
                                         if isinstance(p, dict) and isinstance(p.get("trim_owner"), dict)]
        for table in owners:
            for tracker, owner in list(table.items()):
                if owner == old:
                    table[tracker] = new
        _LOGGER.info("Robot calibration: floor '%s' is spelled '%s' now; its stops follow", old, new)

    def _drop_leftovers(self, key):
        """What a floor deleted since left under a name (any spelling): its
        stops, reports, Undo, joint solve and the trims it set. Nothing prunes
        them when a floor goes, so a floor renamed to that name would merge
        with them, and a leftover Undo or stop is another floor's. True when
        anything went."""
        data = self.data
        hit = lambda name: isinstance(name, str) and _normalize(name) == key  # noqa: E731
        before = len(data["evidence"])
        data["evidence"] = [s for s in data["evidence"] if not hit(s.get("floor"))]
        dropped = before - len(data["evidence"])
        for table in ("last", "previous", "joint"):
            for name in [n for n in data[table] if hit(n)]:
                data[table].pop(name)
                dropped += 1
        for tracker in [t for t, owner in data["trim_owner"].items() if hit(owner)]:
            data["trim_owner"].pop(tracker)
            dropped += 1
        # Another floor's Undo says the deleted floor owned a trim before its
        # check took it: an Undo there now gives it back to nobody (None), not
        # to the renamed floor, and still lets go of it.
        for prev in data["previous"].values():
            table = prev.get("trim_owner") if isinstance(prev, dict) else None
            if isinstance(table, dict):
                for tracker in [t for t, owner in table.items() if hit(owner)]:
                    table[tracker] = None
                    dropped += 1
        if dropped:
            _LOGGER.info("Robot calibration: dropped %d things a deleted floor left under '%s'", dropped, key)
        return dropped > 0

    async def async_rename_floor(self, old, new):
        """A floor renamed in the panel (floor_edit): what's kept under its
        name, any spelling of it, goes to the new name, with its reports.
        Called with the layout already renamed. True when anything moved."""
        await self.async_ensure_loaded()
        key = _normalize(old)
        moved = False
        if _normalize(new) != key:
            moved = self._drop_leftovers(_normalize(new))
        for name in sorted(self._kept_names()):
            if _normalize(name) == key and name != new:
                self._move_floor(name, new)
                moved = True
        # The reports say which floor they're about too (the panel shows it).
        for table in ("last", "previous", "joint"):
            for entry in self.data[table].values():
                if isinstance(entry, dict) and isinstance(entry.get("floor"), str) \
                        and _normalize(entry["floor"]) == key and entry["floor"] != new:
                    entry["floor"] = new
                    moved = True
        if moved:
            await self._save()
        return moved

    async def async_forget_run(self, run_id):
        """A run deleted from the survey: its stops stop counting. Its id
        stays seen, so the backfill never brings it back. Returns the floors
        it had stops on."""
        await self.async_ensure_loaded()
        gone = [s for s in self.data["evidence"] if s.get("run") == run_id]
        if not gone:
            return []
        self.data["evidence"] = [s for s in self.data["evidence"] if s.get("run") != run_id]
        for entry in self.data["joint"].values():
            entry["runs"] = [r for r in entry["runs"] if r != run_id]
        if run_id not in self.data["seen_runs"]:
            self.data["seen_runs"] = (self.data["seen_runs"] + [run_id])[-SEEN_RUNS_MAX:]
        await self._save()
        return sorted({s.get("floor") for s in gone if isinstance(s.get("floor"), str)})

    # ---- the check -------------------------------------------------------------
    def joint_active(self, floor_name):
        return bool(self.data and self.data["enabled"] and self.data["joint"].get(floor_name))

    def joint_stops(self, floor_name):
        """The stops a joint re-solve takes: the runs the check that picked
        joint saw, not the ones no check has looked at since."""
        entry = (self.data or {}).get("joint", {}).get(floor_name)
        if not entry:
            return []
        runs = set(entry["runs"])
        return [s for s in self.evidence_for(floor_name) if s.get("run") in runs]

    def joint_trims(self, floor_name, trims):
        """Of a joint re-solve's trims, those it may write: not when a later
        check set the tag's trim by itself, and only for the tags whose trim
        this floor's check set last (a tag's trim is one number for every
        floor)."""
        entry = (self.data or {}).get("joint", {}).get(floor_name)
        if not entry or not entry.get("trim"):
            return {}
        owner = self.data["trim_owner"]
        return {t: db for t, db in trims.items() if owner.get(t) == floor_name}

    def spawn_check(self, floor_name, reason):
        """A check in the background (after a run, after auto-calibration's
        first solve): nothing waits on it, and it never raises. It counts as
        checking from now, so the status answering the request already says so."""
        self._mark(floor_name, 1)
        task = self.hass.async_create_background_task(
            self._safe_check(floor_name, reason), "bps robot calibration check")
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def _safe_check(self, floor_name, reason):
        try:
            await self.async_check(floor_name, reason)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Robot calibration: the check for %s failed", floor_name)
        finally:
            self._mark(floor_name, -1)

    async def async_check(self, floor_name, reason, apply=True):
        self._mark(floor_name, 1)
        try:
            await self.async_ensure_loaded()
            if not self.data["enabled"]:
                return None
            async with self._check_lock:
                return await self._check_locked(floor_name, reason, apply)
        finally:
            self._mark(floor_name, -1)

    async def _check_locked(self, floor_name, reason, apply):
        from . import MIN_WEIGHT_RADIUS_M, _tracker_height, trilaterate  # noqa: PLC0415 (cycle)
        hass = self.hass
        layout = copy.deepcopy(get_bps_data(hass))
        await self.async_match_floor_names(layout)
        floor_name = self.resolve_floor(floor_name, layout)
        names = _layout_floor_names(layout)
        # Asked for under a name the floor had before a rename (a check that
        # waited while the rename held the lock): it checks the floor.
        renamed = (hass.data.get("bps_renamed_floors") or {}).get(_normalize(floor_name))
        if floor_name not in names and renamed in names:
            floor_name = renamed
        cal = get_calibration_state(hass)
        probe = None
        if isinstance(layout, dict) and layout.get("auto_calibration"):
            # With auto calibration on, its own solve overwrites corrections
            # every 15 minutes: the robot can only join it (or trim the tag),
            # so the check waits for a probe window to join.
            started = cal.get("started_at")
            warm = cal.get("mode") == "auto" and bool(cal.get("receivers")) \
                and _num(started) and time.time() - started >= AUTO_MIN_WINDOW
            if warm:
                probe = solve_snapshot(cal)
                if len(_floor_pairs(probe, floor_name)) < MIN_PAIRS:
                    # Auto calibration runs but can't solve this floor, so it
                    # leaves its corrections alone: the robot may set them.
                    probe = None
            else:
                ok, why = enough(self.evidence_for(floor_name), floor_name, layout)
                self.data["autocal_checked"] = False
                report = {"floor": floor_name, "checked_at": time.time(), "reason": reason,
                          "decision": "waiting" if ok else "not_enough",
                          "stops": len(self.evidence_for(floor_name)),
                          "why": "Waiting for auto calibration's next solve, to check with it."
                          if ok else why}
                self.data["last"][floor_name] = _report_view(report)
                await self._save()
                return report
        stops = copy.deepcopy(self.evidence_for(floor_name))
        report = await hass.async_add_executor_job(
            check, stops, floor_name, layout, trilaterate, MIN_WEIGHT_RADIUS_M, _tracker_height,
            probe)
        report["reason"] = reason
        report["auto_calibration"] = probe is not None
        if report["decision"] == "apply" and apply:
            report = await self._apply(floor_name, report, layout)
        self.data["last"][floor_name] = _report_view(report)
        await self._save()
        return report

    async def _apply(self, floor_name, report, checked_layout):
        hass = self.hass
        async with BPS_FILE_LOCK:
            if not self.data["enabled"]:
                report.update(decision="kept",
                              why="Calibrate from runs was turned off during the check.")
                return report
            if calibration_hold(hass):
                report.update(decision="postponed", why="A robot survey started; the next check "
                              "after it decides again.")
                return report
            coords = get_bps_data_for_edit(hass)
            floor = _find_floor(coords, floor_name)
            if floor is None:
                report.update(decision="kept", why=f"Floor '{floor_name}' is gone.")
                return report
            if _calibration_inputs(coords, floor_name) != _calibration_inputs(checked_layout, floor_name):
                report.update(decision="postponed", why="The layout or its corrections changed "
                              "during the check; the next check decides again.")
                return report
            offsets = coords.get("tracker_ref_offsets")
            offsets = dict(offsets) if isinstance(offsets, dict) else {}
            previous = {
                "at": time.time(), "kind": report["chosen"],
                "corrections": {str(r.get("entity_id")): r.get("correction")
                                for r in floor.get("receivers") or [] if isinstance(r, dict)},
                "trims": {t: offsets.get(t) for t in report["trims_db"]},
                "wrote_trims": dict(report["trims_db"]),
                "trim_owner": {t: self.data["trim_owner"].get(t) for t in report["trims_db"]},
                "calibration": copy.deepcopy(floor.get("calibration")),
                "joint": copy.deepcopy(self.data["joint"].get(floor_name)),
            }
            for receiver in floor.get("receivers") or []:
                c = report["corrections"].get(str(receiver.get("entity_id")))
                if c is not None:
                    receiver["correction"] = c
            for tracker, db in report["trims_db"].items():
                if abs(db) < 0.005:
                    offsets.pop(tracker, None)
                else:
                    offsets[tracker] = db
            coords["tracker_ref_offsets"] = offsets
            chosen = next(c for c in report["candidates"] if c["kind"] == report["chosen"])
            if report["chosen"] != "trim":
                floor["calibration"] = {
                    "applied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "auto": report["chosen"] == "joint", "source": "robot",
                    "robot": report["chosen"], "stops": report["stops"], "places": report["places"],
                    "held_out_before_m": chosen["in_use_m"], "held_out_after_m": chosen["error_m"],
                }
                cal = get_calibration_state(hass)
                cal["applied"][floor.get("name")] = {
                    str(r.get("entity_id")): r["correction"] for r in floor.get("receivers") or []
                    if isinstance(r, dict) and _num(r.get("correction"))}
            # The bookkeeping first, then the saves, shielded: an unload
            # landing mid-save mustn't leave new corrections in the file with
            # no Undo for them, or an Undo for corrections never written.
            if report["chosen"] == "joint":
                self.data["joint"][floor_name] = {"runs": list(report.get("runs") or []),
                                                  "trim": True}
            elif report["chosen"] == "robot":
                self.data["joint"].pop(floor_name, None)
            elif floor_name in self.data["joint"]:
                # The tag's trim alone, on a floor auto calibration solves
                # with the robot's stops: its re-solves leave this trim be.
                self.data["joint"][floor_name]["trim"] = False
            for tracker in report["trims_db"]:
                self.data["trim_owner"][tracker] = floor_name
            self.data["previous"][floor_name] = previous
            report["decision"] = "applied"
            self.data["last"][floor_name] = _report_view(report)
            await asyncio.shield(self._persist(coords, report["chosen"] != "trim"))
            _LOGGER.info("Robot calibration applied %s on %s: %s", report["chosen"], floor_name,
                         report["why"])
            return report

    async def _persist(self, coords, corrections_changed):
        await save_bps_data(self.hass, coords)
        if corrections_changed:
            await save_calibration_state(self.hass)
        await self._save()

    def undo_state(self, floor_name, layout=None):
        """(Undo can run, why not): there is a change of the robot's on this
        floor, and nothing has replaced it since (a manual calibration, a
        reset, auto calibration's own solve, a trim set by hand)."""
        previous = (self.data or {}).get("previous", {}).get(floor_name)
        if not previous:
            return False, "Nothing to undo on this floor."
        layout = get_bps_data(self.hass) if layout is None else layout
        floor = _find_floor(layout, floor_name)
        if floor is None:
            return False, f"Floor '{floor_name}' is gone."
        if previous.get("kind", "robot") != "trim":
            if (floor.get("calibration") or {}).get("source") != "robot":
                return False, ("A newer calibration replaced the robot's change: there is nothing "
                               "of it left to undo.")
            return True, None
        offsets = (layout.get("tracker_ref_offsets") if isinstance(layout, dict) else None) or {}
        if not any(_same_trim(offsets.get(t), db) for t, db in previous["wrote_trims"].items()):
            return False, "The tag's trim was changed since: there is nothing of it left to undo."
        return True, None

    async def async_undo(self, floor_name):
        """Put back the corrections and trims the last applied check replaced,
        if nothing has replaced them since (undo_state). A trim set by hand
        since stays."""
        await self.async_ensure_loaded()
        await self.async_match_floor_names(get_bps_data(self.hass))
        floor_name = self.resolve_floor(floor_name)
        previous = self.data["previous"].get(floor_name)
        if not previous:
            raise ValueError("Nothing to undo on this floor.")
        async with BPS_FILE_LOCK:
            coords = get_bps_data_for_edit(self.hass)
            ok, why = self.undo_state(floor_name, coords)
            if not ok:
                raise ValueError(why)
            floor = _find_floor(coords, floor_name)
            kind = previous.get("kind", "robot")
            receivers = (floor.get("receivers") or []) if kind != "trim" else []
            for receiver in receivers:
                rid = str(receiver.get("entity_id"))
                if rid in previous["corrections"]:
                    old = previous["corrections"][rid]
                    if _num(old) and old > 0:
                        receiver["correction"] = old
                    else:
                        receiver.pop("correction", None)
            offsets = coords.get("tracker_ref_offsets")
            offsets = dict(offsets) if isinstance(offsets, dict) else {}
            wrote = previous.get("wrote_trims") or {}
            for tracker, old in (previous.get("trims") or {}).items():
                # The robot's own trim (or one its joint re-solves keep): put
                # back. One changed by hand since: left be.
                if not (_same_trim(offsets.get(tracker), wrote.get(tracker))
                        or (kind == "joint" and self.joint_trims(floor_name, {tracker: 0.0}))):
                    continue
                if _num(old) and old != 0:
                    offsets[tracker] = old
                else:
                    offsets.pop(tracker, None)
            coords["tracker_ref_offsets"] = offsets
            if kind != "trim":
                if previous.get("calibration"):
                    floor["calibration"] = previous["calibration"]
                else:
                    floor.pop("calibration", None)
                cal = get_calibration_state(self.hass)
                cal["applied"][floor.get("name")] = {
                    str(r.get("entity_id")): r["correction"] for r in floor.get("receivers") or []
                    if isinstance(r, dict) and _num(r.get("correction"))}
            if previous.get("joint"):
                self.data["joint"][floor_name] = copy.deepcopy(previous["joint"])
            else:
                self.data["joint"].pop(floor_name, None)
            for tracker, owner in (previous.get("trim_owner") or {}).items():
                if owner:
                    self.data["trim_owner"][tracker] = owner
                else:
                    self.data["trim_owner"].pop(tracker, None)
            self.data["previous"].pop(floor_name, None)
            last = self.data["last"].get(floor_name) or {}
            self.data["last"][floor_name] = {**last, "decision": "undone", "undone_at": time.time()}
            await asyncio.shield(self._persist(coords, kind != "trim"))

    async def async_set_enabled(self, enabled):
        await self.async_ensure_loaded()
        self.data["enabled"] = bool(enabled)
        if not enabled:
            self.data["joint"] = {}
        await self._save()

    def view(self, floor_name):
        floor_name = self.resolve_floor(floor_name)
        data = self.data or _empty_state()
        stops = self.evidence_for(floor_name) if floor_name else []
        layout = get_bps_data(self.hass)
        layout = layout if isinstance(layout, dict) else {}
        last = data["last"].get(floor_name)
        offsets = layout.get("tracker_ref_offsets") if isinstance(layout.get("tracker_ref_offsets"), dict) \
            else {}
        return {
            "enabled": data["enabled"], "checking": bool(floor_name) and self.is_checking(floor_name),
            "stops": len(stops), "runs": len({s.get("run") for s in stops}),
            "last": last,
            "can_undo": bool(floor_name) and self.undo_state(floor_name, layout)[0],
            # Only while auto calibration is on: off, it solves nothing.
            "joint": bool(data["joint"].get(floor_name)) and bool(layout.get("auto_calibration")),
            # The tags' trims in use now (a joint re-solve moves them after a check).
            "trims_now": {t: offsets.get(t) if _num(offsets.get(t)) else 0.0
                          for t in ((last or {}).get("trims_db") or {})},
            "min_stops": MIN_STOPS, "min_places": MIN_PLACES, "margin_m": GATE_MARGIN_M,
        }

    # ---- auto-calibration's side ---------------------------------------------
    async def async_auto_result(self, cal, floor_name):
        """joint_auto_result for auto-calibration's loop, off the event loop."""
        snap = solve_snapshot(cal)
        layout = copy.deepcopy(get_bps_data(self.hass))
        stops = copy.deepcopy(self.joint_stops(floor_name))
        result = await self.hass.async_add_executor_job(joint_auto_result, snap, floor_name, stops,
                                                        layout)
        if "robot_trims_db" in result:
            result = {**result, "robot_trims_db": self.joint_trims(floor_name,
                                                                   result["robot_trims_db"])}
        return result

    async def async_note_autocal_on(self):
        """Auto calibration was turned on: its first solve checks again.
        Saved, so a restart before that solve still does."""
        await self.async_ensure_loaded()
        self.data["autocal_checked"] = False
        await self._save()

    def after_auto_solve(self, floors):
        """auto-calibration's first solve since it was turned on: check again
        with it, since the candidates differ with it on."""
        if not self.data or not self.data["enabled"] or self.data["autocal_checked"]:
            return
        self.data["autocal_checked"] = True
        # The floors it solved, and those whose check is waiting for it (a
        # floor it can't solve yet gets no result, and is checked without it).
        waiting = {f for f, last in self.data["last"].items()
                   if isinstance(last, dict) and last.get("decision") == "waiting"}
        for floor_name in sorted(set(floors) | waiting):
            if self.evidence_for(floor_name):
                self.spawn_check(floor_name, "auto-calibration was turned on")

    async def async_shutdown(self):
        for task in list(self.tasks):
            task.cancel()


def _report_view(report):
    """What the panel shows of a check (the corrections themselves are in the
    layout once applied)."""
    keep = ("floor", "checked_at", "reason", "stops", "places", "candidates", "decision", "chosen",
            "why", "in_use_m", "trims_db", "auto_calibration")
    view = {k: report.get(k) for k in keep if k in report}
    if report.get("corrections"):
        view["changed"] = len(report["corrections"])
    return view


def _same_trim(value, db):
    """A trim in the layout (None: none) is the one written (db)."""
    now = float(value) if _num(value) else 0.0
    return _num(db) and abs(now - db) < TRIM_EPSILON_DB


def reading_max_age(hass):
    """The tracking loop's stale-reading limit (seconds; 0 or None: none)."""
    from . import _reading_max_age  # noqa: PLC0415 (cycle)
    return _reading_max_age(get_bps_data(hass))


def _find_floor(coords, floor_name):
    for floor in (coords or {}).get("floor", []) if isinstance(coords, dict) else []:
        if isinstance(floor, dict) and _normalize(floor.get("name")) == _normalize(floor_name):
            return floor
    return None


def _calibration_inputs(layout, floor_name):
    """What a check's answer depends on in the layout: the floor's receivers
    (position, height, correction), its scale and the trims."""
    snap = core.layout_snapshot(layout if isinstance(layout, dict) else {})
    return (snap["floors"].get(floor_name), sorted((snap.get("tracker_ref_offsets") or {}).items()))


def get_robot_calibration(hass):
    bucket = hass.data.setdefault(DOMAIN, {})
    robot = bucket.get("robot_calibration")
    if robot is None:
        robot = bucket["robot_calibration"] = RobotCalibration(hass)
    return robot
