"""Calibration from robot runs (robot_calibration.py): fits that recover what
a simulated house is really like, a gate that applies them only when they
place the tag closer on places they weren't fitted on, and the plumbing that
keeps the stops, applies, undoes and joins auto-calibration."""
import asyncio
import copy
import math
import re
import time

import numpy as np
import pytest

import bps
from bps import calibration as cal_mod
from bps import robot_calibration as rc
from bps import survey_core as core
from conftest import make_hass

SCALE = 50.0                       # px per metre
TRACKER = "device_tracker.calibration_tag"
TAG_H = 0.1
RX_H = 2.0
RX_M = {
    "rx_nw": (0.5, 0.5), "rx_n": (6.0, 0.5), "rx_ne": (11.5, 0.5), "rx_e": (11.5, 4.5),
    "rx_se": (11.5, 8.5), "rx_s": (6.0, 8.5), "rx_sw": (0.5, 8.5), "rx_w": (0.5, 4.5),
}
# How long each receiver reads, in BPS's dB (30 per decade of distance).
GAINS_DB = {"rx_nw": 6.0, "rx_n": -4.0, "rx_ne": 2.0, "rx_e": -6.0,
            "rx_se": 4.0, "rx_s": 0.0, "rx_sw": -3.0, "rx_w": 5.0}
TAG_DB = -5.0                      # the tag reads short overall, as the real one does
PLACES_M = [(x, y) for x in (1.5, 3.3, 5.1, 6.9, 8.7, 10.5) for y in (1.5, 3.5, 5.5, 7.5)]


def make_layout(corrections=None, trims=None, auto=False):
    return {
        "floor": [{
            "name": "Home", "scale": SCALE,
            "zones": [{"entity_id": "room", "poly": True,
                       "cords": [{"x": 0, "y": 0}, {"x": 12 * SCALE, "y": 0},
                                 {"x": 12 * SCALE, "y": 9 * SCALE}, {"x": 0, "y": 9 * SCALE}]}],
            "receivers": [{"entity_id": rid, "cords": {"x": x * SCALE, "y": y * SCALE},
                           "height": RX_H,
                           **({"correction": corrections[rid]} if corrections and rid in corrections else {})}
                          for rid, (x, y) in RX_M.items()],
        }],
        "tracker_heights": {TRACKER: TAG_H},
        "tracker_ref_offsets": dict(trims or {}),
        "auto_calibration": auto,
    }


def make_evidence(gains_db=GAINS_DB, tag_db=TAG_DB, places=PLACES_M, visits=2, noise_db=1.0,
                  seed=0, run="20261220-120000", t0=1000.0, tracker=TRACKER):
    """Stops a robot run would leave behind in this house: each place visited
    `visits` times, a few centimetres apart, readings off by the receivers'
    gains, the tag's own bias and some noise."""
    rng = np.random.default_rng(seed)
    out = []
    t = t0
    for i, (px, py) in enumerate(places):
        for v in range(visits):
            x, y = px + rng.uniform(-0.1, 0.1), py + rng.uniform(-0.1, 0.1)
            rx = {}
            for rid, (rx_x, rx_y) in RX_M.items():
                true = math.hypot(math.hypot(rx_x - x, rx_y - y), RX_H - TAG_H)
                db = gains_db.get(rid, 0.0) + tag_db + rng.normal(0.0, noise_db)
                rx[rid] = [round(true * 10 ** (db / 30.0), 4), rx_x * SCALE, rx_y * SCALE]
            out.append({"run": run, "t": t, "label": f"p{i}-{v}", "floor": "Home",
                        "tracker": tracker, "truth": [x * SCALE, y * SCALE], "h": TAG_H,
                        "scale": SCALE, "rx": rx})
            t += 60.0
    return out


def expected():
    """What a fit should find: corrections that only say how the receivers
    differ (geometric mean 1, as in use), the tag's trim taking the rest."""
    mean = sum(GAINS_DB.values()) / len(GAINS_DB)
    corrections = {rid: 10 ** ((mean - g) / 30.0) for rid, g in GAINS_DB.items()}
    return corrections, -(mean + TAG_DB)


def _check(stops, layout, probe=None):
    return rc.check(stops, "Home", layout, bps.trilaterate, bps.MIN_WEIGHT_RADIUS_M,
                    bps._tracker_height, probe)


def probe_snap(layout, gains_db=GAINS_DB, seed=1, noise_db=0.5):
    """Auto-calibration's probe samples for the same house: every receiver
    also beacons, with a transmit bias of its own."""
    rng = np.random.default_rng(seed)
    receivers = cal_mod._build_receiver_map(layout)
    tx_db = {rid: rng.normal(0.0, 3.0) for rid in RX_M}
    samples = {}
    for a, (ax, ay) in RX_M.items():
        for b, (bx, by) in RX_M.items():
            if a == b:
                continue
            true = math.hypot(ax - bx, ay - by)
            samples[f"{a}|{b}"] = [true * 10 ** ((gains_db[b] + tx_db[a] + rng.normal(0, noise_db)) / 30.0)
                                   for _ in range(6)]
    return {"samples": samples, "receivers": receivers}


# --------------------------------------------------------------------------- #
# Constants that must match the rest of BPS
# --------------------------------------------------------------------------- #
def test_constants_match_bps():
    assert rc.TRIM_MAX_DB == bps.TRACKER_REF_OFFSET_MAX_DB
    assert rc.DB_PER_DECADE == 10.0 * bps.PATH_LOSS_EXPONENT
    assert core.tracker_trim_factor({"tracker_ref_offsets": {"t": 6.0}}, "t") == pytest.approx(
        10 ** (6.0 / rc.DB_PER_DECADE))
    assert rc.PLACE_LINK_M == core.SURVEY_NEW_SPOT_M
    assert (rc.POS_SCALE, rc.NEG_SLOPE, rc.NEG_SCALE) == (cal_mod.POS_SCALE, cal_mod.NEG_SLOPE,
                                                         cal_mod.NEG_SCALE)
    assert cal_mod.ROBOT_TRIM_EPSILON_DB == rc.TRIM_EPSILON_DB


def test_the_robust_loss_and_its_derivative_agree():
    e = np.linspace(-1.0, 1.0, 41)
    h = 1e-6
    numeric = (rc._sym(e + h) - rc._sym(e - h)) / (2 * h)
    assert np.allclose(rc._dsym(e), numeric, atol=1e-5)
    assert np.allclose(rc._sym(e) ** 2, 2 * rc.ROBOT_F_SCALE ** 2 * (np.sqrt(1 + (e / rc.ROBOT_F_SCALE) ** 2) - 1))
    assert np.allclose(rc._sym(-e), -rc._sym(e))          # the same either side


# --------------------------------------------------------------------------- #
# Placing a stop as BPS does
# --------------------------------------------------------------------------- #
def test_true_readings_place_the_tag_where_it_stood():
    layout = make_layout()
    info = core.layout_snapshot(layout)["floors"]["Home"]
    stops = rc.usable_stops(make_evidence(gains_db={}, tag_db=0.0, noise_db=0.0), "Home", info)
    errs = [rc.place_error_m(s, info, {}, 1.0, TAG_H, bps.trilaterate, bps.MIN_WEIGHT_RADIUS_M)
            for s in stops]
    assert max(errs) < 0.15, errs
    # A tag reading 6 dB short, put right by its trim, lands as well.
    short = rc.usable_stops(make_evidence(gains_db={}, tag_db=-6.0, noise_db=0.0), "Home", info)
    fixed = [rc.place_error_m(s, info, {}, 10 ** (6.0 / 30), TAG_H, bps.trilaterate,
                              bps.MIN_WEIGHT_RADIUS_M) for s in short]
    off = [rc.place_error_m(s, info, {}, 1.0, TAG_H, bps.trilaterate, bps.MIN_WEIGHT_RADIUS_M)
           for s in short]
    assert max(fixed) < 0.15 and sum(off) / len(off) > sum(fixed) / len(fixed) + 0.1
    # The slant is taken off with the tag's own height: placed as if at 2 m,
    # the same readings land elsewhere.
    tall = [rc.place_error_m(s, info, {}, 1.0, RX_H, bps.trilaterate, bps.MIN_WEIGHT_RADIUS_M)
            for s in stops]
    assert sum(tall) / len(tall) > sum(errs) / len(errs) + 0.1


def test_a_stop_is_fed_to_trilaterate_as_the_tracking_loop_feeds_it():
    """What update_receiver_radii hands trilaterate: (x, y, horizontal px,
    1.0, slant px), the horizontal floored at MIN_WEIGHT_RADIUS_M when the
    reading is shorter than the height gap, bounds around receivers and
    zones with a 10% margin, the weight radius floor in px."""
    seen = {}

    def fake(pts, bounds=None, min_weight_radius=None):
        seen.update(pts=pts, bounds=bounds, mwr=min_weight_radius)
        return (100.0, 100.0)
    info = {"scale": SCALE, "zones": [{"cords": [[0.0, 0.0], [600.0, 450.0]]}], "receivers": {
        "a": {"x": 100.0, "y": 100.0, "height": 2.0, "correction": 2.0},
        "b": {"x": 300.0, "y": 100.0, "height": None, "correction": None},
        "c": {"x": 100.0, "y": 300.0, "height": 2.0},
    }}
    stop = {"truth": [100.0, 150.0], "rx_now": {"a": 0.5, "b": 4.0, "c": 3.0}}
    err = rc.place_error_m(stop, info, {"a": 2.0}, 1.5, 0.1, fake, 0.5)
    assert err == pytest.approx(1.0)                       # 50 px at 50 px/m
    a, b, c = seen["pts"]
    # a: 0.5 x 2.0 x 1.5 = 1.5 m slant, under the 1.9 m height gap: floored at 0.5 m.
    assert a == pytest.approx((100.0, 100.0, 0.5 * SCALE, 1.0, 1.5 * SCALE))
    # b: no height, no correction in use: the reading as it is, times the trim.
    assert b == pytest.approx((300.0, 100.0, 6.0 * SCALE, 1.0, 6.0 * SCALE))
    # c: 4.5 m slant, 1.9 m gap.
    assert c == pytest.approx((100.0, 300.0, math.sqrt(4.5 ** 2 - 1.9 ** 2) * SCALE, 1.0, 4.5 * SCALE))
    assert seen["bounds"] == pytest.approx((-60.0, -60.0, 660.0, 510.0))   # 10% of the larger span, both ways
    assert seen["mwr"] == pytest.approx(0.5 * SCALE)
    # Fewer than 3 receivers, or no fix: not placed.
    assert rc.place_error_m({"truth": [0, 0], "rx_now": {"a": 1.0, "b": 1.0}}, info, {}, 1.0, 0.1,
                            fake, 0.5) is None
    assert rc.place_error_m(stop, info, {}, 1.0, 0.1, lambda *a, **k: None, 0.5) is None


# --------------------------------------------------------------------------- #
# Evidence
# --------------------------------------------------------------------------- #
def _run_parts(n_receivers=3):
    receivers = {f"rx{i}": {"x": 10.0 * i, "y": 5.0, "height": 2.0, "correction": 1.0}
                 for i in range(n_receivers)}
    header = {"layout": {"floors": {"Home": {"scale": SCALE, "zones": [], "receivers": receivers}}}}
    stop_rows = [
        {"label": "a-1", "valid": True, "truth_px": [100.0, 120.0], "floor": "Home",
         "tracker": TRACKER, "height_m": 0.1, "t0": 5.0},
        {"label": "b-1", "valid": False, "truth_px": [200.0, 120.0], "floor": "Home",
         "tracker": TRACKER, "height_m": 0.1, "t0": 6.0},
        {"label": "c-1", "valid": True, "truth_px": None, "floor": "Home", "tracker": TRACKER},
    ]
    scores = {"stops": [
        {"label": "a-1", "receivers": {rid: {"reading_m": 2.0 + i, "true_m": 2.0}
                                       for i, rid in enumerate(receivers)}},
        {"label": "b-1", "receivers": {rid: {"reading_m": 2.0} for rid in receivers}},
        {"label": "c-1", "receivers": {rid: {"reading_m": 2.0} for rid in receivers}},
    ]}
    return header, stop_rows, scores


def test_evidence_keeps_valid_stops_with_three_receivers():
    header, stop_rows, scores = _run_parts()
    records = rc.evidence_from_run("r1", header, stop_rows, scores)
    assert [r["label"] for r in records] == ["a-1"]
    rec = records[0]
    assert rec["run"] == "r1" and rec["floor"] == "Home" and rec["tracker"] == TRACKER
    assert rec["truth"] == [100.0, 120.0] and rec["h"] == 0.1 and rec["scale"] == SCALE
    assert rec["rx"] == {"rx0": [2.0, 0.0, 5.0], "rx1": [3.0, 10.0, 5.0], "rx2": [4.0, 20.0, 5.0]}
    # Two receivers say nothing a solve can use.
    assert rc.evidence_from_run("r1", *_run_parts(2)) == []
    # A receiver missing from the layout, or with no reading, is left out.
    header, stop_rows, scores = _run_parts(5)
    scores["stops"][0]["receivers"]["rx4"] = {"reading_m": None}
    del header["layout"]["floors"]["Home"]["receivers"]["rx2"]
    assert set(rc.evidence_from_run("r1", header, stop_rows, scores)[0]["rx"]) == {"rx0", "rx1", "rx3"}
    del header["layout"]["floors"]["Home"]["receivers"]["rx3"]
    assert rc.evidence_from_run("r1", header, stop_rows, scores) == []
    # A raw run file says the same.
    header, stop_rows, scores = _run_parts()
    payload = {"id": "r9", "header": header, "stops": stop_rows, "scores": scores}
    assert rc.evidence_from_payload(payload)[0]["run"] == "r9"
    for junk in (None, [], "x", {"header": None}):
        assert rc.evidence_from_payload(junk) == []


def test_merge_replaces_a_run_and_caps_per_tracker():
    a = make_evidence(places=PLACES_M[:3], visits=1, run="a", t0=0.0)
    b = make_evidence(places=PLACES_M[:3], visits=1, run="b", t0=1000.0)
    merged = rc.merge_evidence(a, b)
    assert [s["run"] for s in merged] == ["a"] * 3 + ["b"] * 3
    # The same run again replaces itself, it doesn't add.
    again = rc.merge_evidence(merged, make_evidence(places=PLACES_M[:2], visits=1, run="a", t0=0.0))
    assert [s["run"] for s in again] == ["a"] * 2 + ["b"] * 3
    # The cap keeps the newest, per floor and tracker.
    other = make_evidence(places=PLACES_M[:2], visits=1, run="c", t0=500.0, tracker="other")
    capped = rc.merge_evidence(merged + other, [], max_stops=2)
    assert [(s["run"], s["tracker"]) for s in capped] == [("c", "other"), ("c", "other"),
                                                         ("b", TRACKER), ("b", TRACKER)]


def test_usable_stops_drop_moved_receivers_and_a_rescaled_floor():
    layout = make_layout()
    stops = make_evidence(places=PLACES_M[:2], visits=1)
    info = core.layout_snapshot(layout)["floors"]["Home"]
    assert [len(s["rx_now"]) for s in rc.usable_stops(stops, "Home", info)] == [8, 8]
    # One receiver moved 0.5 m on the map since: its readings go.
    moved = copy.deepcopy(layout)
    moved["floor"][0]["receivers"][0]["cords"]["x"] += 0.5 * SCALE
    info = core.layout_snapshot(moved)["floors"]["Home"]
    assert all("rx_nw" not in s["rx_now"] for s in rc.usable_stops(stops, "Home", info))
    # 0.2 m is a nudge, kept.
    nudged = copy.deepcopy(layout)
    nudged["floor"][0]["receivers"][0]["cords"]["x"] += 0.2 * SCALE
    info = core.layout_snapshot(nudged)["floors"]["Home"]
    assert all("rx_nw" in s["rx_now"] for s in rc.usable_stops(stops, "Home", info))
    # The floor rescaled: none of it compares any more.
    rescaled = copy.deepcopy(layout)
    rescaled["floor"][0]["scale"] = SCALE * 1.05
    info = core.layout_snapshot(rescaled)["floors"]["Home"]
    assert rc.usable_stops(stops, "Home", info) == []
    # Another floor's stops aren't this floor's.
    assert rc.usable_stops(stops, "Upstairs", core.layout_snapshot(layout)["floors"]["Home"]) == []


def test_places_link_stops_a_metre_apart():
    def at(*xs):
        return [{"truth": [x * SCALE, 0.0]} for x in xs]
    # 0.8 m steps chain into one place (single linkage); 1.2 m is another.
    assert rc.place_ids(at(0.0, 0.8, 1.6, 2.8), SCALE) == [0, 0, 0, 1]
    assert rc.place_ids(at(5.0, 0.0, 5.5), SCALE) == [0, 1, 0]
    assert rc.place_ids([], SCALE) == []


def test_a_place_counts_once_however_often_the_robot_stopped_there():
    layout = make_layout()
    info = core.layout_snapshot(layout)["floors"]["Home"]
    once = rc.usable_stops(make_evidence(places=PLACES_M[:4], visits=1), "Home", info)
    thrice = rc.usable_stops(make_evidence(places=PLACES_M[:4], visits=3), "Home", info)
    # A place's stops share one stop's weight, one visit or three.
    w1 = sum(r[3] for r in rc.fit_rows(once, info, rc.place_ids(once, SCALE)))
    w3 = sum(r[3] for r in rc.fit_rows(thrice, info, rc.place_ids(thrice, SCALE)))
    assert w3 == pytest.approx(w1, rel=0.02)
    # Only the receivers asked for.
    assert {r[0] for r in rc.fit_rows(once, info, rc.place_ids(once, SCALE), {"rx_n", "rx_s"})} == \
        {"rx_n", "rx_s"}
    # A receiver closer than MIN_TRUE_M (in 3-D: a tag held up at its height) carries no row.
    near = [{**once[0], "truth": [0.6 * SCALE, 0.6 * SCALE], "h": RX_H}]
    rows = rc.fit_rows(near, info, [0])
    assert "rx_nw" not in {r[0] for r in rows} and len(rows) == 7


# --------------------------------------------------------------------------- #
# Fits
# --------------------------------------------------------------------------- #
def test_the_robot_fit_recovers_the_gains_and_the_tags_trim():
    layout = make_layout()
    info = core.layout_snapshot(layout)["floors"]["Home"]
    stops = rc.usable_stops(make_evidence(), "Home", info)
    rows = rc.fit_rows(stops, info, rc.place_ids(stops, SCALE))
    corrections, trims = rc.fit_robot(rows, rc._in_use_log(info), {})
    want, want_trim = expected()
    for rid, c in corrections.items():
        assert 30 * math.log10(c / want[rid]) == pytest.approx(0.0, abs=0.6), rid
    assert trims[TRACKER] == pytest.approx(want_trim, abs=0.6)
    # Their geometric mean stays the one in use: other trackers see the same scale.
    assert np.mean(np.log10(list(corrections.values()))) == pytest.approx(0.0, abs=2e-5)
    # With corrections already in use, the fit keeps their mean and moves the trim.
    in_use = {rid: 1.2 for rid in RX_M}
    info2 = core.layout_snapshot(make_layout(corrections=in_use))["floors"]["Home"]
    c2, t2 = rc.fit_robot(rows, rc._in_use_log(info2), {})
    assert np.mean(np.log10(list(c2.values()))) == pytest.approx(math.log10(1.2), abs=2e-5)
    # The shift that puts the mean back is the trim's to absorb: corrected
    # readings come out the same whichever mean the corrections keep.
    for rid in RX_M:
        assert 30 * math.log10(c2[rid] / corrections[rid]) + t2[TRACKER] - trims[TRACKER] \
            == pytest.approx(0.0, abs=0.02), rid
    assert t2[TRACKER] == pytest.approx(want_trim - 30 * math.log10(1.2), abs=0.6)
    # Trim only: the corrections in use stay, the trim makes up the tag's bias.
    c3, t3 = rc.fit_robot(rows, {rid: math.log10(want[rid]) for rid in RX_M}, {}, trim_only=True)
    assert c3 == {} and t3[TRACKER] == pytest.approx(want_trim, abs=0.6)
    with pytest.raises(ValueError):
        rc.fit_robot([], {}, {})


def test_walls_dont_drag_the_robot_fit():
    """A few readings far too long (through walls) barely move a receiver's
    correction: the loss is robust on both sides."""
    layout = make_layout()
    info = core.layout_snapshot(layout)["floors"]["Home"]
    stops = rc.usable_stops(make_evidence(), "Home", info)
    walls = copy.deepcopy(stops)
    for s in walls[::4]:
        s["rx_now"]["rx_e"] *= 10 ** (15 / 30)       # +15 dB on a quarter of its readings
    places = rc.place_ids(stops, SCALE)
    clean, _ = rc.fit_robot(rc.fit_rows(stops, info, places), rc._in_use_log(info), {})
    dirty, _ = rc.fit_robot(rc.fit_rows(walls, info, places), rc._in_use_log(info), {})
    assert abs(30 * math.log10(dirty["rx_e"] / clean["rx_e"])) < 2.0


def test_the_joint_solve_without_robot_rows_is_auto_calibrations():
    layout = make_layout()
    snap = probe_snap(layout)
    plain = cal_mod.solve(snap, "Home")
    corrections, trims, stats = rc.solve_joint(snap, "Home", [])
    assert trims == {} and stats["robot_rows"] == 0
    for rid, c in plain["receivers"].items():
        assert 30 * math.log10(corrections[rid] / c) == pytest.approx(0.0, abs=0.05), rid
    assert stats["error_factor_after"] == pytest.approx(plain["error_factor_after"], abs=0.005)
    assert stats["pairs_used"] == plain["pairs_used"]
    with pytest.raises(ValueError):
        rc.solve_joint({"samples": {}, "receivers": snap["receivers"]}, "Home", [])


def test_the_joint_solve_recovers_the_house_with_the_tags_trim():
    layout = make_layout()
    info = core.layout_snapshot(layout)["floors"]["Home"]
    stops = rc.usable_stops(make_evidence(), "Home", info)
    rows = rc.fit_rows(stops, info, rc.place_ids(stops, SCALE))
    corrections, trims, stats = rc.solve_joint(probe_snap(layout), "Home", rows)
    want, want_trim = expected()
    for rid, c in corrections.items():
        assert 30 * math.log10(c / want[rid]) == pytest.approx(0.0, abs=0.6), rid
    assert trims[TRACKER] == pytest.approx(want_trim, abs=0.6)
    assert stats["robot_rows"] == len(rows)
    # The robot's say: with probe pairs that disagree (a receiver they make
    # 9 dB longer than it is), the robot's rows pull it most of the way back.
    wrong = dict(GAINS_DB, rx_e=GAINS_DB["rx_e"] + 9.0)
    off, _t, _s = rc.solve_joint(probe_snap(layout, gains_db=wrong), "Home", rows)
    alone, _t, _s = rc.solve_joint(probe_snap(layout, gains_db=wrong), "Home", [])
    miss = abs(30 * math.log10(off["rx_e"] / want["rx_e"]))
    assert miss < 0.5 * abs(30 * math.log10(alone["rx_e"] / want["rx_e"]))


# --------------------------------------------------------------------------- #
# The gate
# --------------------------------------------------------------------------- #
def test_the_gate_applies_what_the_robot_found():
    report = _check(make_evidence(), make_layout())
    assert report["decision"] == "apply" and report["chosen"] == "robot", report
    assert report["stops"] == 48 and report["places"] == 24
    entry = next(c for c in report["candidates"] if c["kind"] == "robot")
    assert entry["passes"] and entry["error_m"] < entry["in_use_m"] - 0.2
    assert entry["wins"] * 2 > entry["places"]
    want, want_trim = expected()
    assert set(report["corrections"]) == set(RX_M)
    for rid, c in report["corrections"].items():
        assert 30 * math.log10(c / want[rid]) == pytest.approx(0.0, abs=0.6)
    assert report["trims_db"][TRACKER] == pytest.approx(want_trim, abs=0.6)
    assert [c["kind"] for c in report["candidates"]] == ["in_use", "robot", "trim"]


def test_the_gate_keeps_a_house_with_nothing_to_fix():
    report = _check(make_evidence(gains_db={}, tag_db=0.0), make_layout())
    assert report["decision"] == "kept", report
    assert "needs" in report["why"] and report.get("corrections") is None


def test_the_gate_keeps_what_is_in_use_when_it_is_already_right():
    want, want_trim = expected()
    layout = make_layout(corrections=want, trims={TRACKER: round(want_trim, 2)})
    assert _check(make_evidence(), layout)["decision"] == "kept"


def test_a_tag_that_reads_short_gets_a_trim_alone():
    want, _ = expected()
    layout = make_layout(corrections=want)        # the receivers are right, the tag isn't
    report = _check(make_evidence(), layout)
    assert report["decision"] == "apply" and report["chosen"] in ("trim", "robot")
    assert report["trims_db"][TRACKER] == pytest.approx(expected()[1], abs=0.6)


@pytest.mark.parametrize("candidate, decision", [
    ({p: 0.95 for p in range(24)}, "apply"),                        # 0.05 m better everywhere
    ({p: 0.98 for p in range(24)}, "kept"),                         # better everywhere, by 0.02 only
    ({**{p: 0.0 for p in range(3)}, **{p: 1.01 for p in range(3, 24)}}, "kept"),  # mean only
    ({**{p: 0.85 for p in range(12)}, **{p: 1.0 for p in range(12, 24)}}, "kept"),  # half isn't most
    ({**{p: 0.85 for p in range(13)}, **{p: 1.0 for p in range(13, 24)}}, "apply"),
])
def test_the_gate_needs_the_margin_and_most_places(monkeypatch, candidate, decision):
    """In use lands 1.0 m off at each of 24 places; the robot's candidate as
    given. It needs 0.03 m better on average and better at most places."""
    stops = make_evidence()
    layout = make_layout()
    info = core.layout_snapshot(layout)["floors"]["Home"]
    places = rc.place_ids(rc.usable_stops(stops, "Home", info), SCALE)
    by_label = {s["label"]: p for s, p in zip(rc.usable_stops(stops, "Home", info), places)}
    monkeypatch.setattr(rc, "fit_robot", lambda rows, in_log, trims, trim_only=False: (
        ({}, {TRACKER: 0.0}) if trim_only else ({rid: 2.0 for rid in RX_M}, {TRACKER: 0.0})))

    def place(stop, info, corrections, factor, h, tri, mwr):
        fitted = corrections.get("rx_n") == 2.0
        return candidate[by_label[stop["label"]]] if fitted else 1.0
    monkeypatch.setattr(rc, "place_error_m", place)
    report = _check(stops, layout)
    assert report["decision"] == decision, report["candidates"]
    robot = next(c for c in report["candidates"] if c["kind"] == "robot")
    assert robot["passes"] is (decision == "apply")
    trim = next(c for c in report["candidates"] if c["kind"] == "trim")
    assert trim["passes"] is False and trim["error_m"] == 1.0


def test_too_few_stops_or_places_change_nothing():
    few_places = make_evidence(places=PLACES_M[:7], visits=4)
    report = _check(few_places, make_layout())
    assert report["decision"] == "not_enough" and report["places"] == 7
    assert "8 places" in report["why"]
    few_stops = make_evidence(places=PLACES_M[:19], visits=1)
    assert _check(few_stops, make_layout())["decision"] == "not_enough"
    assert rc.enough(few_stops, "Home", make_layout())[0] is False
    assert rc.enough(make_evidence(), "Home", make_layout()) == (True, None)
    assert _check(make_evidence(), {"floor": []})["decision"] == "not_enough"


def test_folds_never_fit_on_the_place_they_score(monkeypatch):
    events = []
    real_rows, real_place = rc.fit_rows, rc.place_error_m

    def rows_spy(stops, info, places, receivers=None):
        events.append(("fit", {s["label"].split("-")[0] for s in stops}))
        return real_rows(stops, info, places, receivers)

    def place_spy(stop, *a, **k):
        events.append(("place", stop["label"].split("-")[0]))
        return real_place(stop, *a, **k)
    monkeypatch.setattr(rc, "fit_rows", rows_spy)
    monkeypatch.setattr(rc, "place_error_m", place_spy)
    report = _check(make_evidence(visits=3), make_layout())
    assert report["decision"] == "apply"
    trained, scored = None, 0
    for kind, what in events:
        if kind == "fit":
            trained = what
        elif trained is not None:
            assert what not in trained, what      # every visit of a place is held out together
            scored += 1
    assert scored == 2 * 72                       # robot and trim, every stop once
    assert events[-1][0] == "fit" and len(events[-1][1]) == 24    # the final fit, on all
    assert rc.folds_for(list(range(5))) == [[0], [1], [2], [3], [4]]
    groups = rc.folds_for(list(range(24)))
    assert len(groups) == rc.MAX_FOLDS and sorted(p for g in groups for p in g) == list(range(24))


def test_with_auto_calibration_the_robot_joins_it():
    layout = make_layout(auto=True)
    report = _check(make_evidence(), layout, probe=probe_snap(layout))
    assert [c["kind"] for c in report["candidates"]] == ["in_use", "joint", "trim"]
    assert report["decision"] == "apply" and report["chosen"] == "joint", report
    want, want_trim = expected()
    for rid, c in report["corrections"].items():
        assert 30 * math.log10(c / want[rid]) == pytest.approx(0.0, abs=0.7)
    assert report["trims_db"][TRACKER] == pytest.approx(want_trim, abs=0.7)
    # joint_auto_result: auto-calibration's report, with the joint's corrections and trims.
    result = rc.joint_auto_result(probe_snap(layout), "Home", make_evidence(), layout)
    assert result["robot"]["rows"] > 0 and result["robot_trims_db"][TRACKER] == pytest.approx(
        want_trim, abs=0.7)
    assert result["receivers"] == pytest.approx(rc.solve_joint(
        probe_snap(layout), "Home", rc.joint_rows(make_evidence(), "Home", layout))[0])
    assert all(row["corrected_m"] == pytest.approx(row["measured_m"] * result["receivers"][row["rx"]],
                                                   abs=0.01) for row in result["matrix"])
    # No stops left that compare: auto-calibration's own solve, untouched.
    plain = rc.joint_auto_result(probe_snap(layout), "Home", [], layout)
    assert "robot" not in plain and plain["receivers"] == cal_mod.solve(probe_snap(layout), "Home")["receivers"]


# --------------------------------------------------------------------------- #
# State, apply, undo
# --------------------------------------------------------------------------- #
def _robot(tmp_path, layout=None):
    hass = make_hass(tmp_path)
    tasks = []

    def background(coro, name, eager_start=True):
        task = asyncio.get_running_loop().create_task(coro, name=name)
        tasks.append(task)
        return task
    hass.async_create_background_task = background
    hass.tasks = tasks
    robot = rc.get_robot_calibration(hass)
    return hass, robot


def test_state_survives_a_bad_file():
    for raw in (None, [], "x", {"enabled": "yes", "evidence": [1, {"rx": {}}], "joint": {"Home": 1},
                                "seen_runs": ["a", 2], "autocal_checked": None}):
        state = rc._normalize_state(raw)
        assert state["enabled"] is True and state["joint"] == {} and state["autocal_checked"] is True
        assert all(isinstance(r, str) for r in state["seen_runs"])
        assert state["evidence"] == []
    good = rc._normalize_state({"enabled": False, "evidence": make_evidence()[:2],
                                "joint": {"Home": {"runs": ["r1", 2], "trim": False}, "Attic": True},
                                "trim_owner": {"tag": "Home", "x": 1},
                                "backfilled": True, "autocal_checked": False})
    assert good["enabled"] is False and len(good["evidence"]) == 2
    assert good["joint"] == {"Home": {"runs": ["r1"], "trim": False}}
    assert good["trim_owner"] == {"tag": "Home"}
    assert good["backfilled"] is True and good["autocal_checked"] is False
    assert rc._normalize_state({"joint": {"Home": {"runs": []}}})["joint"] == {"Home": {"runs": [], "trim": True}}


def test_apply_writes_corrections_and_trim_and_undo_puts_them_back(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        start = make_layout(corrections={"rx_n": 1.1}, trims={"other": 2.0})
        start["floor"][0]["calibration"] = {"applied_at": "x", "auto": False}
        await bps.save_bps_data(hass, start)
        await robot.async_add(make_evidence(), "20261220-120000")
        assert robot.data["seen_runs"] == ["20261220-120000"]
        report = await robot.async_check("Home", "test")
        assert report["decision"] == "applied" and report["chosen"] == "robot", report
        layout = bps.get_bps_data(hass)
        floor = layout["floor"][0]
        want, want_trim = expected()
        got = {r["entity_id"]: r["correction"] for r in floor["receivers"]}
        # The robot's corrections keep the mean in use (rx_n's 1.1 among 1.0s).
        mean_in_use = math.log10(1.1) / 8
        for rid, c in got.items():
            assert 30 * (math.log10(c) - mean_in_use - math.log10(want[rid])) == pytest.approx(0, abs=0.6)
        assert layout["tracker_ref_offsets"]["other"] == 2.0
        assert layout["tracker_ref_offsets"][TRACKER] == pytest.approx(want_trim - 30 * mean_in_use, abs=0.6)
        calib = floor["calibration"]
        assert calib["source"] == "robot" and calib["robot"] == "robot" and calib["auto"] is False
        assert calib["held_out_after_m"] < calib["held_out_before_m"]
        assert calib["stops"] == 48 and calib["places"] == 24
        assert cal_mod.get_calibration_state(hass)["applied"]["Home"] == got
        view = robot.view("Home")
        assert view["can_undo"] and view["last"]["decision"] == "applied" and view["last"]["changed"] == 8
        assert view["stops"] == 48 and view["runs"] == 1 and view["checking"] is False
        # Saved: a restart keeps the evidence, the outcome and the undo.
        assert hass._store_backing["bps_robot_calibration"]["previous"]["Home"]["corrections"]["rx_n"] == 1.1

        await robot.async_undo("Home")
        layout = bps.get_bps_data(hass)
        floor = layout["floor"][0]
        assert {r["entity_id"]: r.get("correction") for r in floor["receivers"]} == \
            {rid: (1.1 if rid == "rx_n" else None) for rid in RX_M}
        assert layout["tracker_ref_offsets"] == {"other": 2.0}
        assert floor["calibration"] == {"applied_at": "x", "auto": False}
        assert cal_mod.get_calibration_state(hass)["applied"]["Home"] == {"rx_n": 1.1}
        view = robot.view("Home")
        assert not view["can_undo"] and view["last"]["decision"] == "undone"
        with pytest.raises(ValueError):
            await robot.async_undo("Home")
    asyncio.run(main())


def test_undo_restores_a_floor_that_had_no_calibration(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        assert (await robot.async_check("Home", "test"))["decision"] == "applied"
        assert bps.get_bps_data(hass)["floor"][0]["calibration"]["source"] == "robot"
        await robot.async_undo("Home")
        floor = bps.get_bps_data(hass)["floor"][0]
        assert "calibration" not in floor and all("correction" not in r for r in floor["receivers"])
        assert bps.get_bps_data(hass)["tracker_ref_offsets"] == {}
    asyncio.run(main())


def test_undoing_a_second_joint_change_keeps_the_robot_in(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        layout = make_layout(auto=True)
        await bps.save_bps_data(hass, layout)
        await robot.async_add(make_evidence(), "r1")
        cal = cal_mod.get_calibration_state(hass)
        cal.update(mode="auto", started_at=time.time() - cal_mod.AUTO_MIN_WINDOW - 1,
                   receivers=cal_mod._build_receiver_map(layout), samples=probe_snap(layout)["samples"])
        assert (await robot.async_check("Home", "test"))["chosen"] == "joint"
        # Auto calibration's re-solve wanders off; the next check joins again.
        edited = copy.deepcopy(bps.get_bps_data(hass))
        for r in edited["floor"][0]["receivers"]:
            r["correction"] = 1.0
        edited["tracker_ref_offsets"] = {}
        await bps.save_bps_data(hass, edited)
        assert (await robot.async_check("Home", "test"))["chosen"] == "joint"
        await robot.async_undo("Home")
        # The first joint change is still in force: so is the robot's place in the solve.
        assert robot.joint_active("Home")
        assert all(r["correction"] == 1.0 for r in bps.get_bps_data(hass)["floor"][0]["receivers"])
    asyncio.run(main())


def test_off_from_the_stored_state_keeps_the_robot_out_of_the_solve():
    robot = rc.RobotCalibration(make_hass())
    robot.data = rc._normalize_state({"enabled": False, "joint": {"Home": {"runs": ["r1"]}}})
    assert robot.data["joint"] == {"Home": {"runs": ["r1"], "trim": True}} and not robot.joint_active("Home")
    robot.data["enabled"] = True
    assert robot.joint_active("Home")


def test_a_joint_floor_whose_stops_no_longer_compare_is_plain_auto_calibration(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        layout = make_layout(auto=True)
        await bps.save_bps_data(hass, layout)
        # Stops from before the floor was rescaled: none of them compare.
        await robot.async_add(make_evidence(), "r1")
        rescaled = copy.deepcopy(layout)
        rescaled["floor"][0]["scale"] = SCALE * 1.2
        await bps.save_bps_data(hass, rescaled)
        robot.data["joint"]["Home"] = {"runs": ["r1"], "trim": True}
        robot.data["trim_owner"][TRACKER] = "Home"
        cal = cal_mod.get_calibration_state(hass)
        cal.update(mode="auto", receivers=cal_mod._build_receiver_map(rescaled),
                   samples=probe_snap(rescaled)["samples"])
        await cal_mod._auto_solve_and_apply_locked(hass, cal)
        calib = bps.get_bps_data(hass)["floor"][0]["calibration"]
        assert calib["auto"] is True and "source" not in calib and "robot" not in calib
        assert "robot" not in cal["results"]["Home"]
    asyncio.run(main())


def test_auto_calibrations_loop_tells_the_robot_after_each_solve(tmp_path, monkeypatch):
    hass = make_hass(tmp_path)

    class Stop(Exception):
        pass
    calls = []

    class FakeRobot:
        def after_auto_solve(self, floors):
            calls.append(floors)
    hass.data.setdefault("bps", {})["robot_calibration"] = FakeRobot()

    async def nothing(*a, **k):
        return {}
    outcomes = [None, RuntimeError("solve broke")]

    async def solve_and_apply(hass, cal):
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        cal["results"]["Home"] = {}

    async def sleep(_s):
        if not outcomes:
            raise Stop()
    monkeypatch.setattr(cal_mod, "_dump_devices", nothing)
    monkeypatch.setattr(cal_mod, "_ingest_dump", lambda *a: None)
    monkeypatch.setattr(cal_mod, "save_calibration_state", nothing)
    monkeypatch.setattr(cal_mod, "_auto_solve_and_apply", solve_and_apply)
    monkeypatch.setattr(cal_mod, "AUTO_MIN_WINDOW", 0)
    monkeypatch.setattr(cal_mod, "AUTO_SOLVE_INTERVAL", 0)
    monkeypatch.setattr(cal_mod.asyncio, "sleep", sleep)
    cal = cal_mod.get_calibration_state(hass)
    with pytest.raises(Stop):
        asyncio.run(cal_mod._auto_loop(hass, cal))
    # Told after the solve that worked, not after the one that failed.
    assert calls == [["Home"]]


def test_a_check_never_applies_under_a_hold_or_over_a_change(tmp_path, monkeypatch):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        cal_mod.get_calibration_state(hass)["hold"] = {"by": "robot survey", "since": 0}
        report = await robot.async_check("Home", "test")
        assert report["decision"] == "postponed"
        assert all("correction" not in r for r in bps.get_bps_data(hass)["floor"][0]["receivers"])
        assert not robot.view("Home")["can_undo"]
        cal_mod.get_calibration_state(hass)["hold"] = None

        # The layout changed while the check ran (a receiver moved, a
        # correction saved): its answer no longer fits, nothing is written.
        real = rc.check

        def check_then_edit(*args):
            out = real(*args)
            edited = copy.deepcopy(bps.get_bps_data(hass))
            edited["floor"][0]["receivers"][0]["correction"] = 0.9
            hass.data["bps"]["layout"] = edited
            return out
        monkeypatch.setattr(rc, "check", check_then_edit)
        report = await robot.async_check("Home", "test")
        assert report["decision"] == "postponed" and "changed" in report["why"]
        assert [r.get("correction") for r in bps.get_bps_data(hass)["floor"][0]["receivers"]][:2] == [0.9, None]
        # A floor gone since: kept, and said.
        monkeypatch.setattr(rc, "check", real)
        assert (await robot.async_check("Nowhere", "test"))["decision"] == "not_enough"
    asyncio.run(main())


def test_off_means_no_checks(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        await robot.async_set_enabled(False)
        assert await robot.async_check("Home", "test") is None
        assert robot.view("Home")["enabled"] is False and robot.view("Home")["last"] is None
        assert not robot.is_checking()
        robot.data["joint"]["Home"] = True
        await robot.async_set_enabled(False)
        assert robot.data["joint"] == {} and not robot.joint_active("Home")
    asyncio.run(main())


def test_a_spawned_check_shows_as_checking_until_it_ends(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        task = robot.spawn_check("Home", "test")
        assert robot.view("Home")["checking"] is True and robot.is_checking()
        assert robot.view("Elsewhere")["checking"] is False
        await task
        assert robot.view("Home")["checking"] is False and not robot.is_checking()
        assert robot.view("Home")["last"]["decision"] == "applied"
        # One that ends early (off by then) clears all the same.
        await robot.async_set_enabled(False)
        await robot.spawn_check("Home", "test")
        assert not robot.is_checking()
        # One that fails is logged, never raised, and clears too.
        await robot.async_set_enabled(True)
        robot.data["evidence"] = None
        await robot.spawn_check("Home", "test")
        assert not robot.is_checking()
    asyncio.run(main())


def test_backfill_reads_each_run_once(tmp_path):
    hass, robot = _robot(tmp_path)
    reads = []
    header, stop_rows, scores = _run_parts()

    def loader(run_id, fail=False):
        def load():
            reads.append(run_id)
            if fail:
                raise OSError("gone")
            return {"id": run_id, "header": header, "stops": stop_rows, "scores": scores}
        return load

    async def main():
        await robot.async_add([], "seen")
        added = await robot.async_backfill({"seen": loader("seen"), "new": loader("new"),
                                            "bad": loader("bad", fail=True)})
        assert added == 1 and reads == ["new", "bad"]
        assert [s["run"] for s in robot.data["evidence"]] == ["new"]
        assert robot.data["backfilled"] is True and "new" in robot.data["seen_runs"]
        assert await robot.async_backfill({"other": loader("other")}) == 0 and reads == ["new", "bad"]
    asyncio.run(main())


def test_with_auto_calibration_on_a_check_waits_for_its_window(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        layout = make_layout(auto=True)
        await bps.save_bps_data(hass, layout)
        await robot.async_add(make_evidence(), "r1")
        cal = cal_mod.get_calibration_state(hass)
        cal.update(mode="auto", started_at=time.time(), receivers=cal_mod._build_receiver_map(layout))
        report = await robot.async_check("Home", "test")
        assert report["decision"] == "waiting" and robot.data["autocal_checked"] is False
        # Too few stops says so, rather than waiting.
        few = make_evidence(places=PLACES_M[:3], run="r0")
        robot.data["evidence"] = few
        assert (await robot.async_check("Home", "test"))["decision"] == "not_enough"
        robot.data["evidence"] = make_evidence()

        # The window is warm but the probes can't solve the floor: auto
        # calibration leaves it alone, so the robot may set it.
        cal["started_at"] = time.time() - cal_mod.AUTO_MIN_WINDOW - 1
        cal["samples"] = {}
        report = await robot.async_check("Home", "test")
        assert report["chosen"] == "robot" and report["auto_calibration"] is False
        await robot.async_undo("Home")

        # Warm, with probe pairs: the robot joins auto calibration.
        cal["samples"] = probe_snap(layout)["samples"]
        report = await robot.async_check("Home", "test")
        assert report["decision"] == "applied" and report["chosen"] == "joint", report
        assert robot.joint_active("Home") and report["auto_calibration"] is True
        floor = bps.get_bps_data(hass)["floor"][0]
        assert floor["calibration"]["auto"] is True and floor["calibration"]["robot"] == "joint"

        # From then on auto-calibration's own re-solves carry the robot's
        # stops, and the tag's trim with them.
        edited = copy.deepcopy(bps.get_bps_data(hass))
        edited["tracker_ref_offsets"] = {}
        await bps.save_bps_data(hass, edited)
        await cal_mod._auto_solve_and_apply_locked(hass, cal)
        layout_now = bps.get_bps_data(hass)
        want, want_trim = expected()
        assert layout_now["tracker_ref_offsets"][TRACKER] == pytest.approx(want_trim, abs=0.7)
        assert layout_now["floor"][0]["calibration"]["source"] == "robot"
        assert cal["results"]["Home"]["robot"]["rows"] > 0
        # Nothing moved since: no rewrite.
        saved = len(hass._store_saves)
        await cal_mod._auto_solve_and_apply_locked(hass, cal)
        assert len(hass._store_saves) == saved
        # Undo puts auto calibration back on its own.
        await robot.async_undo("Home")
        assert not robot.joint_active("Home")
        await cal_mod._auto_solve_and_apply_locked(hass, cal)
        assert "robot" not in cal["results"]["Home"]
        assert "source" not in bps.get_bps_data(hass)["floor"][0]["calibration"]
    asyncio.run(main())


def test_turning_auto_calibration_on_checks_again_at_its_first_solve(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        spawned = []
        robot.spawn_check = lambda floor, reason: spawned.append((floor, reason))
        robot.after_auto_solve(["Home"])
        assert spawned == []                              # nothing turned on yet
        await robot.async_note_autocal_on()
        assert hass._store_backing["bps_robot_calibration"]["autocal_checked"] is False   # saved
        robot.after_auto_solve(["Home", "Empty"])
        assert spawned == [("Home", "auto-calibration was turned on")]
        robot.after_auto_solve(["Home"])
        assert len(spawned) == 1                          # once
        # A resume at startup is not a turn-on.
        hass.async_create_task = lambda coro, *a, **k: asyncio.get_running_loop().create_task(coro)
        notes = []
        async def note():
            notes.append(1)
        robot.async_note_autocal_on = note
        cal_mod.get_calibration_state(hass)
        await cal_mod.set_auto_calibration(hass, True, resumed=True)
        assert notes == []
        await cal_mod.set_auto_calibration(hass, False)
        await cal_mod.set_auto_calibration(hass, True)
        assert notes == [1]
        await cal_mod.set_auto_calibration(hass, True)
        assert notes == [1]                               # already on
        await cal_mod.set_auto_calibration(hass, False)
    asyncio.run(main())


def test_the_calibration_api_says_where_corrections_came_from(tmp_path):
    hass = make_hass(tmp_path)

    async def main():
        layout = make_layout(corrections={"rx_n": 1.1})
        layout["floor"][0]["calibration"] = {"source": "robot"}
        layout["floor"].append({"name": "Up", "scale": 50, "receivers": [],
                                "calibration": {"auto": True}})
        layout["floor"].append({"name": "Attic", "scale": 50, "receivers": [],
                                "calibration": {"source": "something else"}})
        await bps.save_bps_data(hass, layout)
        payload = cal_mod._api_payload(hass, cal_mod.get_calibration_state(hass))
        assert payload["in_use_source"] == {"Home": "robot"}
        hass.data["bps"]["layout"] = {"floor": [None, {"name": 3, "calibration": {"source": "robot"}}]}
        assert cal_mod._corrections_source(hass) == {}
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# The survey's side: each run feeds it, the panel drives it
# --------------------------------------------------------------------------- #
def _survey_env(tmp_path, monkeypatch):
    from test_survey import Env
    return Env(tmp_path, monkeypatch)


def test_a_finished_run_keeps_its_stops_and_checks(tmp_path, monkeypatch):
    from bps import survey
    seen = []
    real = rc.evidence_from_run

    def spy(run_id, header, stop_rows, scores, sensors=None, max_age=None):
        seen.append((run_id, header, stop_rows, scores))
        assert real(run_id, header, stop_rows, scores, sensors, max_age) == []   # two receivers: nothing
        # The run's own readings, and the tracking loop's age limit.
        assert {r["receiver"] for r in sensors} == {"probe_a", "probe_b"} and max_age == 30
        return make_evidence(places=PLACES_M[:2], visits=1, run=run_id)
    monkeypatch.setattr(rc, "evidence_from_run", spy)

    async def main():
        env = _survey_env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        run_id = body["run"]["id"]
        await env.mgr.task
        (got_id, header, stop_rows, scores), = seen
        assert got_id == run_id and header["layout"]["floors"]["F"]["receivers"]
        assert [s["label"] for s in stop_rows] == ["hall-1", "kitchen-1"]
        assert all(s["valid"] for s in stop_rows)
        assert {r for s in scores["stops"] for r in s["receivers"]} == {"probe_a", "probe_b"}
        robot = rc.get_robot_calibration(env.hass)
        assert [s["run"] for s in robot.data["evidence"]] == [run_id, run_id]
        assert robot.data["seen_runs"] == [run_id]
        await asyncio.gather(*robot.tasks)
        status, st = await env.get()
        view = st["robot_calibration"]
        assert view["last"]["decision"] == "not_enough" and view["last"]["reason"] == f"after run {run_id}"
        assert view["enabled"] is True and view["checking"] is False

        # Off: the stops are still kept, no check runs.
        status, _ = await env.post("calibrate_enable", enabled=False)
        assert status == 200
        robot.data["last"] = {}
        spawned = []
        monkeypatch.setattr(robot, "spawn_check", lambda *a: spawned.append(a))
        env.world.advance(600)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        await env.mgr.task
        assert len(seen) == 2 and len(robot.data["evidence"]) == 4 and robot.data["last"] == {}
        assert spawned == []
    asyncio.run(main())


def test_the_panel_actions(tmp_path, monkeypatch):
    from bps import survey

    async def main():
        env = _survey_env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        robot = rc.get_robot_calibration(env.hass)
        status, res = await env.post("calibrate_enable", enabled="yes")
        assert status == 400
        status, res = await env.post("calibrate_enable", enabled=False)
        assert status == 200 and res["robot_calibration"]["enabled"] is False
        status, res = await env.post("calibrate_check")
        assert status == 400 and "off" in res["error"]
        status, res = await env.post("calibrate_enable", enabled=True)
        assert status == 200 and res["robot_calibration"]["enabled"] is True

        # A check: the answer already says it runs, then its outcome shows.
        # (Held on an event: the test's executor runs inline and never yields.)
        gate = asyncio.Event()
        real_locked = rc.RobotCalibration._check_locked

        async def held(self, *args):
            await gate.wait()
            return await real_locked(self, *args)
        monkeypatch.setattr(rc.RobotCalibration, "_check_locked", held)
        status, res = await env.post("calibrate_check")
        assert status == 200 and res["robot_calibration"]["checking"] is True
        status, again = await env.post("calibrate_check")
        assert status == 400 and "already" in again["error"]
        status, undo = await env.post("calibrate_undo")
        assert status == 400 and "running" in undo["error"]
        gate.set()
        await asyncio.gather(*robot.tasks)
        status, st = await env.get()
        assert st["robot_calibration"]["checking"] is False
        assert st["robot_calibration"]["last"]["decision"] == "not_enough"
        assert st["robot_calibration"]["last"]["reason"] == "checked again from the panel"
        status, undo = await env.post("calibrate_undo")
        assert status == 400 and "Nothing to undo" in undo["error"]

        # Never queued behind a slow survey action (the survey's lock held).
        async with env.mgr._lock:
            status, res = await asyncio.wait_for(env.post("calibrate_enable", enabled=True), 5)
            assert status == 200

        # Not while a run is on.
        monkeypatch.setattr(survey.SurveyManager, "active", property(lambda self: True))
        for action in ("calibrate_check", "calibrate_undo"):
            status, res = await env.post(action)
            assert status == 400 and "running" in res["error"], action
    asyncio.run(main())


def test_runs_made_before_count_from_the_first_start(tmp_path, monkeypatch):
    from bps import survey

    async def main():
        env = _survey_env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        run_id = body["run"]["id"]
        await env.mgr.task
        # As if this version had just been installed: nothing kept yet.
        robot = rc.get_robot_calibration(env.hass)
        await asyncio.gather(*robot.tasks)
        robot.data = rc._empty_state()
        loaded = []
        real = rc.evidence_from_payload

        def spy(payload, max_age=None):
            loaded.append(payload["header"]["run_id"])
            assert max_age == 30
            return real(payload, max_age)
        monkeypatch.setattr(rc, "evidence_from_payload", spy)
        await survey.async_setup_survey(env.hass)
        await asyncio.gather(*robot.tasks)
        assert loaded == [run_id] and robot.data["backfilled"] is True
        assert robot.data["seen_runs"] == [run_id]
        # Once: the next start reads nothing.
        await survey.async_setup_survey(env.hass)
        await asyncio.gather(*robot.tasks)
        assert loaded == [run_id]
        await survey.async_shutdown_survey(env.hass)
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# The panel
# --------------------------------------------------------------------------- #
def test_the_panel_says_what_the_last_check_did(tmp_path):
    from test_panel_js import NODE, SCRIPT, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("surveyNum") + _fn("surveyWhen") + _fn("surveyFmtTime") + _fn("surveyCalibText") + r"""
const m = (v, d) => v.toFixed(d) + " m";
const cands = [
  { kind: "in_use", label: "what's in use now", error_m: 1.23, in_use_m: 1.23, places: 20, wins: 0 },
  { kind: "robot", label: "corrections and trim from the robot's stops", error_m: 0.82, in_use_m: 1.23, places: 20, wins: 15 },
];
const rc = (over) => Object.assign({ enabled: true, checking: false, stops: 72, runs: 4, joint: false }, over);
console.log(JSON.stringify({
  none: surveyCalibText(null, m),
  off: surveyCalibText(rc({ enabled: false }), m),
  checking: surveyCalibText(rc({ checking: true }), m),
  fresh: surveyCalibText(rc({ stops: 0, runs: 0, last: null }), m),
  unchecked: surveyCalibText(rc({ stops: 1, runs: 1, last: null }), m),
  applied: surveyCalibText(rc({ last: { decision: "applied", chosen: "robot", candidates: cands,
    checked_at: 1766500000, trims_db: { "device_tracker.tag": 5.53 } } }), m),
  joint: surveyCalibText(rc({ joint: true, last: { decision: "kept", why: "Best was 1.12 m." } }), m),
  short: surveyCalibText(rc({ last: { decision: "not_enough", why: "2 stop(s) at 2 place(s) so far." } }), m),
  undone: surveyCalibText(rc({ last: { decision: "undone", undone_at: 1766500000 } }), m),
  // A joint re-solve moved the trim since the check: the one in use now.
  moved: surveyCalibText(rc({ trims_now: { "device_tracker.tag": 6.21 }, last: { decision: "applied",
    chosen: "robot", candidates: cands, checked_at: 1766500000, trims_db: { "device_tracker.tag": 5.53 } } }), m),
  // Kept: in the grid's unit, from the candidates.
  feet: surveyCalibText(rc({ margin_m: 0.03, last: { decision: "kept", chosen: null, checked_at: 1766500000,
    why: "Best was 0.82 m", candidates: [cands[0], Object.assign({}, cands[1], { wins: 9, passes: false })] } }),
    (v, d) => (v * 3.28084).toFixed(d) + " ft"),
  // Kept although one passed (turned off mid-check, the floor gone): its why.
  offmid: surveyCalibText(rc({ last: { decision: "kept", chosen: "robot", checked_at: 1766500000,
    why: "Calibrate from runs was turned off during the check.",
    candidates: [cands[0], Object.assign({}, cands[1], { passes: true })] } }), m),
}).replace(/[\u007f-\uffff]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0")));
""")
    out = _node(tmp_path, js)
    assert out["none"] == ""
    assert out["off"].startswith("Off:")
    assert out["checking"] == "Checking the robot's stops…"
    assert out["fresh"].startswith("No stops kept yet")
    assert out["unchecked"] == "1 stop kept from 1 run; not checked yet."
    assert "corrections and trim from the robot's stops" in out["applied"]
    assert "0.82 m from the truth instead of 1.23 m, closer at 15 of 20." in out["applied"]
    assert "device_tracker.tag +5.5 dB" in out["applied"]
    assert out["joint"].startswith("Checked ") and "kept what's in use. Best was 1.12 m." in out["joint"]
    assert out["joint"].endswith("Auto calibration keeps the robot's stops in its solve.")
    assert out["short"] == "2 stop(s) at 2 place(s) so far."
    assert out["undone"].startswith("Undone ")
    assert "device_tracker.tag +6.2 dB" in out["moved"] and "5.5" not in out["moved"]
    assert out["feet"].endswith("kept what's in use. Best was 2.69 ft against 4.04 ft in use, better at "
                                "9 of 20 places; a change needs 0.10 ft better at most places.")
    assert out["offmid"].endswith("kept what's in use. Calibrate from runs was turned off during the check.")
    # The panel speaks the backend's decisions, and nothing else.
    for decision in ("applied", "kept", "undone"):
        assert f'"{decision}"' in _fn("surveyCalibText")


def test_the_calibration_tab_says_when_the_robot_set_the_corrections(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("selectedFloorResult") + _fn("calibCorrectionsInUse") + _fn("calibRobotNote")
          + _fn("calibNotInUseNote") + _fn("renderCalibration") + r"""
const sameFloorName = (a, b) => String(a).toLowerCase() === String(b).toLowerCase();
const mapname = { value: "Home" };
let calibInUse = { Home: { a: 1.2 }, Up: {} }, calibInUseSource = { Home: "robot" };
const out = { robot: calibNotInUseNote({ floor: "home" }), empty: calibNotInUseNote({ floor: "Up" }) };
calibInUseSource = null; out.older = calibNotInUseNote({ floor: "Home" });
calibInUseSource = {}; out.auto = calibNotInUseNote({ floor: "Home" });
// Without a probe solve to show (auto calibration off, or it can't solve
// the floor), the robot's corrections still say where they came from.
const el = () => ({ style: {}, disabled: false, checked: false, textContent: "", innerHTML: "" });
const calibAuto = el(), calibManualControls = el(), calibStart = el(), calibCancel = el(), calibApply = el(),
      calibDuration = el(), calibReset = el(), calibHold = el(), calibStatus = el(), calibResults = el();
let calibLastResults = {}, surveyReady = false;
const surveyRunActive = () => false, pollSurvey = () => {}, renderCalibrationResult = () => {},
      calibMissingNow = () => ({ missUnmatched: [], missNoData: [] });
renderCalibration({ mode: "off", state: "idle", results: {}, in_use: { Home: { a: 1.2 } },
                    in_use_source: { Home: "robot" } });
out.idle = calibStatus.textContent;
renderCalibration({ mode: "auto", state: "sampling", results: {}, in_use: { Home: { a: 1.2 } },
                    in_use_source: { Home: "robot" } });
out.auto_none = calibStatus.textContent;
renderCalibration({ mode: "off", state: "idle", results: {}, in_use: {}, in_use_source: {} });
out.idle_plain = calibStatus.textContent;
console.log(JSON.stringify(out).replace(/[\u007f-\uffff]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0")));
""")
    out = _node(tmp_path, js)
    assert out["robot"].startswith("The corrections in use came from the robot's runs")
    assert out["empty"].startswith("No corrections in use on this floor")
    assert out["older"] == "" and out["auto"] == ""
    robot_note = "The corrections in use came from the robot's runs (Robot survey tab, Calibrate from runs)."
    assert out["idle"].startswith("Idle.") and out["idle"].endswith(robot_note)
    assert out["auto_none"].startswith("Auto calibration running") and out["auto_none"].endswith(robot_note)
    assert robot_note not in out["idle_plain"]


def test_the_card_escapes_and_hides_what_it_should(tmp_path):
    from test_calibration_reset import _esc_html
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_esc_html() + _fn("surveyNum") + _fn("surveyWhen") + _fn("surveyFmtTime") + _fn("surveyMetres")
          + _fn("surveyRunActive") + _fn("surveyCalibText") + _fn("renderSurveyCalibration") + r"""
const el = () => ({ style: {}, disabled: false, checked: false, textContent: "", innerHTML: "" });
const surveyCalibOn = el(), surveyCalibStatus = el(), surveyCalibDetail = el(),
      surveyCalibCheckBtn = el(), surveyCalibUndoBtn = el();
let surveyBusy = "", gridUnit = "m";
const surveyRendered = {};
const last = { decision: "kept", why: "x", candidates: [
  { kind: "in_use", label: "<img src=x onerror=alert(1)>", error_m: 1.0, in_use_m: 1.0, places: 9, wins: 0 },
  { kind: "robot", label: "robot", error: "<b>failed</b>" }] };
const st = (rc, extra) => Object.assign({ state: "idle", is_admin: true, robot_calibration: rc }, extra);
const view = () => ({ on: surveyCalibOn.checked, onDis: surveyCalibOn.disabled,
  check: surveyCalibCheckBtn.style.display, checkDis: surveyCalibCheckBtn.disabled,
  undo: surveyCalibUndoBtn.style.display, undoDis: surveyCalibUndoBtn.disabled,
  html: surveyCalibDetail.innerHTML, text: surveyCalibStatus.textContent });
const out = {};
renderSurveyCalibration(st({ enabled: true, checking: false, can_undo: false, stops: 30, runs: 2, last }));
out.kept = view();
renderSurveyCalibration(st({ enabled: true, checking: false, can_undo: true, stops: 30, runs: 2, last }));
out.undoable = view();
renderSurveyCalibration(st({ enabled: true, checking: true, can_undo: true, stops: 30, runs: 2, last }));
out.checking = view();
renderSurveyCalibration(st({ enabled: true, checking: false, can_undo: true, stops: 30, runs: 2,
  last: Object.assign({}, last, { decision: "applied", chosen: "in_use" }) }));
out.applied = view();
renderSurveyCalibration(st({ enabled: true, checking: false, can_undo: false, stops: 30, runs: 2,
  last: Object.assign({}, last, { decision: "postponed", chosen: "in_use" }) }));
out.postponed = view();
renderSurveyCalibration(st({ enabled: true, checking: false, can_undo: true, stops: 30, runs: 2, last }, { state: "running" }));
out.running = view();
renderSurveyCalibration(st({ enabled: true, checking: false, can_undo: true, stops: 30, runs: 2, last }, { is_admin: false }));
out.viewer = view();
renderSurveyCalibration(st({ enabled: false, checking: false, can_undo: true, stops: 30, runs: 2, last }));
out.off = view();
renderSurveyCalibration(st(null));
out.old_backend = view();
console.log(JSON.stringify(out));
""")
    out = _node(tmp_path, js)
    kept = out["kept"]
    assert kept["on"] is True and kept["onDis"] is False and kept["check"] == "" and kept["checkDis"] is False
    assert kept["undo"] == "none"
    assert "<img" not in kept["html"] and "&lt;img" in kept["html"]
    assert "<b>" not in kept["html"] and "&lt;b&gt;failed" in kept["html"]
    assert out["undoable"]["undo"] == "" and out["undoable"]["undoDis"] is False
    assert out["checking"]["checkDis"] is True and out["checking"]["undoDis"] is True
    assert out["checking"]["onDis"] is True     # its outcome would land after the switch
    # Green only for a change that was applied.
    assert "bps-survey-ok" not in kept["html"] and "bps-survey-ok" in out["applied"]["html"]
    assert "bps-survey-ok" not in out["postponed"]["html"]     # picked, but never applied
    assert out["running"]["checkDis"] is True and out["running"]["undoDis"] is True
    viewer = out["viewer"]
    assert viewer["onDis"] is True and viewer["check"] == "none" and viewer["undo"] == "none"
    assert out["off"]["on"] is False and out["off"]["checkDis"] is True and out["off"]["html"] == ""
    assert out["old_backend"]["onDis"] is True and out["old_backend"]["text"] == ""


def test_the_tab_looks_again_quickly_while_a_check_runs(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("surveyRunActive") + _fn("surveySchedule") + r"""
let surveyTimer = null, surveyStatus = null, shown = true;
const surveyTabShown = () => shown;
const delays = [];
globalThis.setTimeout = (fn, ms) => { delays.push(ms); return 1; };
globalThis.clearTimeout = () => {};
const pollSurvey = () => {};
const out = {};
const at = (st, tab) => { surveyStatus = st; shown = tab; delays.length = 0; surveyTimer = null;
  surveySchedule(); return delays.slice(); };
out.idle = at({ state: "idle", robot_calibration: { checking: false } }, true);
out.checking = at({ state: "idle", robot_calibration: { checking: true } }, true);
out.checking_hidden = at({ state: "idle", robot_calibration: { checking: true } }, false);
out.hidden = at({ state: "idle", robot_calibration: { checking: false } }, false);
out.running = at({ state: "running" }, false);
out.old = at({ state: "idle" }, true);
console.log(JSON.stringify(out));
""")
    assert _node(tmp_path, js) == {"idle": [15000], "checking": [2000], "checking_hidden": [2000],
                                   "hidden": [], "running": [2000], "old": [15000]}


# --------------------------------------------------------------------------- #
# What the review found
# --------------------------------------------------------------------------- #
def _warm_auto(hass, layout):
    cal = cal_mod.get_calibration_state(hass)
    cal.update(mode="auto", started_at=time.time() - cal_mod.AUTO_MIN_WINDOW - 1,
               receivers=cal_mod._build_receiver_map(layout), samples=probe_snap(layout)["samples"])
    return cal


def test_a_check_ending_after_the_switch_went_off_changes_nothing(tmp_path, monkeypatch):
    hass, robot = _robot(tmp_path)

    async def main():
        layout = make_layout(auto=True)
        await bps.save_bps_data(hass, layout)
        _warm_auto(hass, layout)
        await robot.async_add(make_evidence(), "r1")
        real = rc.check

        def switched_off_meanwhile(*a, **k):
            report = real(*a, **k)
            assert report["decision"] == "apply" and report["chosen"] == "joint"
            robot.data["enabled"] = False      # calibrate_enable, while this ran in the executor
            robot.data["joint"] = {}
            return report
        monkeypatch.setattr(rc, "check", switched_off_meanwhile)
        report = await robot.async_check("Home", "test")
        assert report["decision"] == "kept" and "turned off" in report["why"]
        now = bps.get_bps_data(hass)
        assert all("correction" not in r for r in now["floor"][0]["receivers"])
        assert now["tracker_ref_offsets"] == {} and "calibration" not in now["floor"][0]
        assert robot.data["joint"] == {} and robot.data["previous"] == {} and robot.data["trim_owner"] == {}
    asyncio.run(main())


def test_undo_never_undoes_a_newer_calibration(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        assert (await robot.async_check("Home", "test"))["decision"] == "applied"
        assert robot.view("Home")["can_undo"]
        # A manual calibration since: the robot's change is gone, so is its Undo.
        manual = copy.deepcopy(bps.get_bps_data(hass))
        for r in manual["floor"][0]["receivers"]:
            r["correction"] = 0.777
        manual["floor"][0]["calibration"] = {"applied_at": "y", "auto": False, "pairs_used": 30}
        await bps.save_bps_data(hass, manual)
        assert robot.view("Home")["can_undo"] is False
        with pytest.raises(ValueError, match="newer calibration"):
            await robot.async_undo("Home")
        assert bps.get_bps_data(hass) == manual
    asyncio.run(main())


def test_undo_leaves_a_trim_set_by_hand_since(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout(trims={TRACKER: 1.0}))
        await robot.async_add(make_evidence(), "r1")
        assert (await robot.async_check("Home", "test"))["chosen"] == "robot"
        edited = copy.deepcopy(bps.get_bps_data(hass))
        edited["tracker_ref_offsets"][TRACKER] = 9.0
        await bps.save_bps_data(hass, edited)
        await robot.async_undo("Home")
        now = bps.get_bps_data(hass)
        assert all("correction" not in r for r in now["floor"][0]["receivers"])
        assert now["tracker_ref_offsets"] == {TRACKER: 9.0}
    asyncio.run(main())


def _trim_report(db=3.0):
    return {"floor": "Home", "decision": "apply", "chosen": "trim", "corrections": {},
            "trims_db": {TRACKER: db}, "stops": 48, "places": 24, "why": "x", "runs": ["r1"],
            "candidates": [{"kind": "trim", "label": "t", "error_m": 0.5, "in_use_m": 1.0}]}


def test_a_trim_alone_on_a_joint_floor_stays_and_undoes(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        layout = make_layout(auto=True)
        await bps.save_bps_data(hass, layout)
        await robot.async_ensure_loaded()
        robot.data["joint"]["Home"] = {"runs": ["r1"], "trim": True}
        robot.data["trim_owner"][TRACKER] = "Home"
        checked = copy.deepcopy(bps.get_bps_data(hass))
        report = await robot._apply("Home", _trim_report(), checked)
        assert report["decision"] == "applied"
        assert bps.get_bps_data(hass)["tracker_ref_offsets"] == {TRACKER: 3.0}
        # The joint re-solves keep the robot's stops in, and leave this trim be.
        assert robot.data["joint"]["Home"] == {"runs": ["r1"], "trim": False}
        assert robot.joint_trims("Home", {TRACKER: 5.0}) == {}
        assert "calibration" not in bps.get_bps_data(hass)["floor"][0]
        assert robot.view("Home")["can_undo"]
        await robot.async_undo("Home")
        assert bps.get_bps_data(hass)["tracker_ref_offsets"] == {}
        assert robot.data["joint"]["Home"] == {"runs": ["r1"], "trim": True}
        # A trim-only change whose trim was changed by hand since: nothing left to undo.
        report = await robot._apply("Home", _trim_report(2.0), copy.deepcopy(bps.get_bps_data(hass)))
        edited = copy.deepcopy(bps.get_bps_data(hass))
        edited["tracker_ref_offsets"][TRACKER] = 4.0
        await bps.save_bps_data(hass, edited)
        assert robot.undo_state("Home") == (False, "The tag's trim was changed since: there is nothing "
                                                   "of it left to undo.")
    asyncio.run(main())


def test_a_tags_trim_belongs_to_one_floor():
    robot = rc.RobotCalibration(make_hass())
    robot.data = rc._empty_state()
    robot.data["joint"] = {"Home": {"runs": ["r1"], "trim": True}, "Up": {"runs": ["r2"], "trim": True}}
    robot.data["trim_owner"] = {TRACKER: "Up"}
    trims = {TRACKER: 4.0, "other": 1.0}
    assert robot.joint_trims("Home", trims) == {}
    assert robot.joint_trims("Up", trims) == {TRACKER: 4.0}
    assert robot.joint_trims("Attic", trims) == {}


def test_auto_calibration_solves_only_with_the_runs_a_check_saw(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        layout = make_layout(auto=True)
        await bps.save_bps_data(hass, layout)
        cal = _warm_auto(hass, layout)
        first = make_evidence(run="r1")
        await robot.async_add(first, "r1")
        report = await robot.async_check("Home", "test")
        assert report["chosen"] == "joint" and robot.data["joint"]["Home"] == {"runs": ["r1"], "trim": True}
        assert robot.data["trim_owner"] == {TRACKER: "Home"}
        # A later run no check has looked at yet: not in the re-solve.
        await robot.async_add(make_evidence(run="r2", t0=1e6, tag_db=+5.0, seed=3), "r2")
        result = await robot.async_auto_result(cal, "Home")
        layout_now = bps.get_bps_data(hass)
        assert result["robot"]["rows"] == len(rc.joint_rows(first, "Home", layout_now))
        # Deleted: out of the re-solve too.
        await robot.async_forget_run("r1")
        assert robot.data["joint"]["Home"]["runs"] == []
        assert "robot" not in await robot.async_auto_result(cal, "Home")
    asyncio.run(main())


def test_undoing_a_joint_change_brings_back_the_runs_before_it(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        layout = make_layout(auto=True)
        await bps.save_bps_data(hass, layout)
        _warm_auto(hass, layout)
        await robot.async_add(make_evidence(run="r1"), "r1")
        assert (await robot.async_check("Home", "test"))["chosen"] == "joint"
        await robot.async_add(make_evidence(run="r2", t0=1e6, seed=4), "r2")
        edited = copy.deepcopy(bps.get_bps_data(hass))
        for r in edited["floor"][0]["receivers"]:
            r["correction"] = 1.0
        await bps.save_bps_data(hass, edited)
        assert (await robot.async_check("Home", "test"))["chosen"] == "joint"
        assert robot.data["joint"]["Home"]["runs"] == ["r1", "r2"]
        await robot.async_undo("Home")
        assert robot.data["joint"]["Home"]["runs"] == ["r1"]
    asyncio.run(main())


def test_deleting_a_run_takes_its_stops_out(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await robot.async_add(make_evidence(run="r1"), "r1")
        await robot.async_add(make_evidence(run="r2", t0=1e6), "r2")
        assert await robot.async_forget_run("r1") == ["Home"]
        assert {s["run"] for s in robot.data["evidence"]} == {"r2"}
        assert "r1" in robot.data["seen_runs"]
        assert hass._store_backing["bps_robot_calibration"]["evidence"] == robot.data["evidence"]
        assert await robot.async_forget_run("r1") == []
        # The backfill never brings it back.
        robot.data["backfilled"] = False
        assert await robot.async_backfill({"r1": lambda: {"id": "r1"}}) == 0
    asyncio.run(main())


def test_deleting_a_run_from_the_panel_checks_again_without_it(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "evidence_from_run",
                        lambda run_id, *a, **k: make_evidence(places=PLACES_M[:2], visits=1, run=run_id))

    async def main():
        env = _survey_env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        run_id = body["run"]["id"]
        await env.mgr.task
        robot = rc.get_robot_calibration(env.hass)
        await asyncio.gather(*robot.tasks)
        assert len(robot.data["evidence"]) == 2
        spawned = []
        monkeypatch.setattr(robot, "spawn_check", lambda *a: spawned.append(a))
        status, _ = await env.post("delete_run", id=run_id)
        assert status == 200
        assert robot.data["evidence"] == [] and spawned == [("Home", f"run {run_id} was deleted")]
    asyncio.run(main())


def test_a_floor_waiting_for_auto_calibration_is_checked_after_its_first_solve():
    hass = make_hass()
    robot = rc.RobotCalibration(hass)
    robot.data = rc._empty_state()
    robot.data["evidence"] = make_evidence(places=PLACES_M[:2], visits=1)
    robot.data["last"] = {"Home": {"decision": "waiting"}, "Up": {"decision": "kept"}}
    robot.data["autocal_checked"] = False
    spawned = []
    robot.spawn_check = lambda floor, why: spawned.append(floor)
    robot.after_auto_solve([])          # it couldn't solve Home: no result for it
    assert spawned == ["Home"]


def test_apply_and_undo_save_what_is_applied(tmp_path, monkeypatch):
    hass, robot = _robot(tmp_path)
    saves = []
    real = rc.save_calibration_state

    async def spy(h):
        saves.append(dict(cal_mod.get_calibration_state(h)["applied"]))
        await real(h)
    monkeypatch.setattr(rc, "save_calibration_state", spy)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        await robot.async_check("Home", "test")
        assert len(saves) == 1 and saves[0]["Home"]
        await robot.async_undo("Home")
        assert len(saves) == 2 and saves[1]["Home"] == {}
    asyncio.run(main())


def test_an_unload_mid_save_keeps_the_books_straight(tmp_path, monkeypatch):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        gate, saving = asyncio.Event(), asyncio.Event()
        real = robot._persist

        async def slow(*a):
            saving.set()
            await gate.wait()
            await real(*a)
        robot._persist = slow
        task = asyncio.ensure_future(robot.async_check("Home", "test"))
        await saving.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The undo and the outcome are there for the corrections being written...
        assert robot.data["previous"]["Home"]["kind"] == "robot"
        assert robot.data["last"]["Home"]["decision"] == "applied"
        # ...and the write itself goes through.
        gate.set()
        for _ in range(50):
            await asyncio.sleep(0)
        assert bps.get_bps_data(hass)["floor"][0]["calibration"]["source"] == "robot"
        assert hass._store_backing["bps_robot_calibration"]["previous"]["Home"]["kind"] == "robot"
    asyncio.run(main())


def test_stale_and_misread_readings_carry_nothing():
    row = {"label": "p0-0", "t0": 100.0, "t1": 200.0, "tracker": TRACKER}
    sensors = (
        [{"receiver": "rx_a", "t": t, "value": 2.0, "updated": t - 1} for t in (140, 150, 160, 170)]
        # stuck on a tag it lost: last changed long before the stop
        + [{"receiver": "rx_b", "t": t, "value": 3.0, "updated": 10.0} for t in (140, 150, 160, 170)]
        # before the settle time, or another tracker's
        + [{"receiver": "rx_c", "t": t, "value": 4.0, "updated": t} for t in (101, 110, 120)]
        + [{"receiver": "rx_d", "ent": "other", "t": t, "value": 4.0} for t in (140, 150, 160)]
        # a version-1 file: nothing known stale
        + [{"receiver": "rx_e", "t": t, "value": 5.0} for t in (140, 150, 160)])
    assert rc.fresh_readings(row, sensors, 30) == {"rx_a": 2.0, "rx_e": 5.0}
    assert rc.fresh_readings(row, sensors, 0) == {"rx_a": 2.0, "rx_b": 3.0, "rx_e": 5.0}
    # A receiver the run's link check named carries nothing, from the scores or the readings.
    header = {"layout": {"floors": {"Home": {"scale": SCALE, "receivers": {
        rid: {"x": x * SCALE, "y": y * SCALE} for rid, (x, y) in RX_M.items()}}}},
        "unlinked": [{"receiver": "rx_n", "kind": "wrong_scanner", "live": True},
                     {"receiver": "rx_s", "kind": "missing"}]}
    stop = {"label": "s1", "valid": True, "truth_px": [100, 100], "floor": "Home", "t0": 100.0,
            "t1": 200.0, "tracker": TRACKER}
    scores = {"stops": [{"label": "s1", "receivers": {rid: {"reading_m": 3.0} for rid in RX_M}}]}
    rec, = rc.evidence_from_run("r1", header, [stop], scores)
    assert set(rec["rx"]) == set(RX_M) - {"rx_n", "rx_s"}
    fresh = [{"receiver": rid, "t": t, "value": 2.5, "updated": t} for rid in RX_M for t in (140, 150, 160)]
    stale = [{"receiver": "rx_e", "t": t, "value": 9.0, "updated": 0.0} for t in (140, 150, 160)]
    rec, = rc.evidence_from_run("r1", header, [stop], scores,
                                [r for r in fresh if r["receiver"] != "rx_e"] + stale, 30)
    assert set(rec["rx"]) == set(RX_M) - {"rx_n", "rx_s", "rx_e"}
    assert all(v[0] == 2.5 for v in rec["rx"].values())


def test_more_runs_dont_dilute_the_robots_say():
    layout = make_layout(auto=True)
    info = core.layout_snapshot(layout)["floors"]["Home"]
    usable = rc.usable_stops(make_evidence(), "Home", info)
    rows = rc.fit_rows(usable, info, rc.place_ids(usable, SCALE))
    snap = probe_snap(layout)
    once, t_once, _ = rc.solve_joint(snap, "Home", rows)
    four, t_four, _ = rc.solve_joint(snap, "Home", rows * 4)
    for rid in once:
        assert 30 * math.log10(four[rid] / once[rid]) == pytest.approx(0.0, abs=0.05), rid
    assert t_four[TRACKER] == pytest.approx(t_once[TRACKER], abs=0.05)


def test_a_receiver_no_held_out_place_tried_keeps_whats_in_use():
    places = [0, 0, 1, 2, 3]
    stops = [{"rx_now": {"a": 1, "b": 1}}, {"rx_now": {"a": 1}}, {"rx_now": {"a": 1, "c": 1}},
             {"rx_now": {"a": 1, "c": 1}}, {"rx_now": {"a": 1}}]
    assert rc.checked_receivers(stops, places, rc.folds_for(places)) == {"a", "c"}
    # rx_e heard at one place only: the check changes every other receiver, not it.
    evidence = make_evidence()
    for s in evidence:
        if not s["label"].startswith("p0-"):
            del s["rx"]["rx_e"]
    report = _check(evidence, make_layout())
    assert report["decision"] == "apply" and "rx_e" not in report["corrections"]
    assert len(report["corrections"]) == len(RX_M) - 1
    assert not any(r[0] == "rx_e" for r in rc.joint_rows(evidence, "Home", make_layout()))


def test_the_card_says_joint_only_while_auto_calibration_is_on(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout(trims={TRACKER: 4.25}))
        await robot.async_ensure_loaded()
        robot.data["joint"]["Home"] = {"runs": ["r1"], "trim": True}
        robot.data["last"]["Home"] = {"decision": "applied", "trims_db": {TRACKER: 3.0}}
        view = robot.view("Home")
        assert view["joint"] is False and view["trims_now"] == {TRACKER: 4.25}
        await bps.save_bps_data(hass, make_layout(auto=True))
        view = robot.view("Home")
        assert view["joint"] is True and view["trims_now"] == {TRACKER: 0.0}
    asyncio.run(main())


def test_the_runs_made_before_are_checked_once_kept(tmp_path, monkeypatch):
    from bps import survey

    async def main():
        env = _survey_env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        run_id = body["run"]["id"]
        await env.mgr.task
        robot = rc.get_robot_calibration(env.hass)
        await asyncio.gather(*robot.tasks)
        robot.data = rc._empty_state()
        monkeypatch.setattr(rc, "evidence_from_payload",
                            lambda payload, max_age=None: make_evidence(places=PLACES_M[:2], visits=1,
                                                                       run=run_id))
        await survey.async_setup_survey(env.hass)
        await asyncio.gather(*robot.tasks)
        assert robot.data["last"]["Home"]["reason"] == "the runs made before this version"
        await survey.async_shutdown_survey(env.hass)
    asyncio.run(main())


def test_a_trim_changed_during_the_check_postpones_it(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout(trims={TRACKER: 2.0}))
        await robot.async_ensure_loaded()
        checked = make_layout(trims={TRACKER: 1.0})       # what the check saw
        report = await robot._apply("Home", _trim_report(), checked)
        assert report["decision"] == "postponed"
        assert bps.get_bps_data(hass)["tracker_ref_offsets"] == {TRACKER: 2.0}
    asyncio.run(main())


def test_a_run_ending_as_home_assistant_stops_is_kept_but_not_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "evidence_from_run",
                        lambda run_id, *a, **k: make_evidence(places=PLACES_M[:2], visits=1, run=run_id))

    async def main():
        env = _survey_env(tmp_path, monkeypatch)
        await env.setup()
        robot = rc.get_robot_calibration(env.hass)
        await robot.async_ensure_loaded()
        spawned = []
        monkeypatch.setattr(robot, "spawn_check", lambda *a: spawned.append(a))
        run = {"id": "20261223-100000", "header": {}, "stop_rows": [], "floor": "Home"}
        env.mgr._ha_stopping = True
        await env.mgr._feed_calibration(run, {"stops": []})
        assert len(robot.data["evidence"]) == 2 and spawned == []
        env.mgr._ha_stopping = False
        await env.mgr._feed_calibration({**run, "id": "20261223-110000"}, {"stops": []})
        assert spawned == [("Home", "after run 20261223-110000")]
    asyncio.run(main())


def test_a_run_cancelled_while_saving_calibrates_nothing(tmp_path, monkeypatch):
    from bps import survey
    monkeypatch.setattr(rc, "evidence_from_run",
                        lambda run_id, *a, **k: make_evidence(places=PLACES_M[:2], visits=1, run=run_id))

    def cancelled(self, run_id, payload):
        raise asyncio.CancelledError()
    monkeypatch.setattr(survey.SurveyManager, "_write_raw", cancelled)

    async def main():
        env = _survey_env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        with pytest.raises(asyncio.CancelledError):
            await env.mgr.task
        robot = rc.get_robot_calibration(env.hass)
        assert robot.data is None or robot.data["evidence"] == []     # never fed
    asyncio.run(main())


def test_the_joint_scales_corrections_over_the_probes_alone():
    layout = make_layout(auto=True)
    info = core.layout_snapshot(layout)["floors"]["Home"]
    usable = rc.usable_stops(make_evidence(), "Home", info)
    rows = rc.fit_rows(usable, info, rc.place_ids(usable, SCALE))
    # A receiver only the tag hears (no probe of its own), reading 6 dB long.
    rows += [("rx_tag_only", TRACKER, r[2] + 0.2, r[3]) for r in rows if r[0] == "rx_n"]
    corrections, _trims, stats = rc.solve_joint(probe_snap(layout), "Home", rows)
    assert "rx_tag_only" not in stats["participants"]
    mean = sum(math.log10(corrections[p]) for p in stats["participants"]) / len(stats["participants"])
    assert mean == pytest.approx(0.0, abs=1e-3)
    assert 30 * math.log10(corrections["rx_n"] / corrections["rx_tag_only"]) == pytest.approx(6.0, abs=0.5)


def test_a_robot_change_takes_the_robot_out_of_auto_calibrations_solve(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())       # auto calibration off
        await robot.async_add(make_evidence(), "r1")
        robot.data["joint"]["Home"] = {"runs": ["r1"], "trim": True}
        assert (await robot.async_check("Home", "test"))["chosen"] == "robot"
        assert "Home" not in robot.data["joint"]
    asyncio.run(main())


def test_a_deleted_run_stays_out_even_when_its_id_was_forgotten(tmp_path, monkeypatch):
    hass, robot = _robot(tmp_path)
    monkeypatch.setattr(rc, "evidence_from_payload",
                        lambda payload, max_age=None: make_evidence(places=PLACES_M[:2], visits=1, run="r1"))

    async def main():
        await robot.async_add(make_evidence(places=PLACES_M[:2], visits=1, run="r1"), "r1")
        robot.data["seen_runs"] = []                # dropped off the end of the list
        await robot.async_forget_run("r1")
        assert robot.data["seen_runs"] == ["r1"] and robot.data["evidence"] == []
        robot.data["backfilled"] = False
        assert await robot.async_backfill({"r1": lambda: {}}) == 0
        assert robot.data["evidence"] == []
    asyncio.run(main())


def test_the_delete_confirm_says_the_stops_stop_counting():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "bps" / "frontend"
           / "script.js").read_text(encoding="utf-8")
    start = src.index('surveyDeleteBtn.addEventListener("click"')
    assert "and its stops no longer calibrate BPS." in src[start:start + 800]



def _spelled_layout(name="home "):
    layout = make_layout()
    layout["floor"][0]["name"] = name
    return layout


def test_a_floor_spelled_another_way_keeps_its_stops_and_its_undo(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        assert (await robot.async_check("Home", "test"))["decision"] == "applied"
        robot.data["trim_owner"][TRACKER] = "Home"
        robot.data["previous"]["Home"]["trim_owner"] = {"device_tracker.phone": "Home"}   # a 2nd apply's
        spelled = copy.deepcopy(bps.get_bps_data(hass))
        spelled["floor"][0]["name"] = "home "
        await bps.save_bps_data(hass, spelled)
        await robot.async_match_floor_names(bps.get_bps_data(hass))
        assert {s["floor"] for s in robot.data["evidence"]} == {"home "}
        assert set(robot.data["last"]) == set(robot.data["previous"]) == {"home "}
        assert robot.data["trim_owner"] == {TRACKER: "home "}
        assert robot.data["previous"]["home "]["trim_owner"] == {"device_tracker.phone": "home "}
        assert robot.view("home ")["can_undo"] is True and robot.view("Home")["stops"] == 48
        await robot.async_undo("Home")                      # the old spelling still works
        assert robot.data["last"]["home "]["decision"] == "undone"
        assert hass._store_backing["bps_robot_calibration"]["evidence"][0]["floor"] == "home "
        saves = len(hass._store_saves)
        await robot.async_match_floor_names(bps.get_bps_data(hass))
        assert len(hass._store_saves) == saves              # nothing to move: no write
    asyncio.run(main())


def test_a_floor_renamed_keeps_nothing_until_its_name_comes_back(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        assert (await robot.async_check("Home", "test"))["decision"] == "applied"
        applied = copy.deepcopy(bps.get_bps_data(hass))
        house = copy.deepcopy(applied)
        house["floor"][0]["name"] = "House"
        twin = copy.deepcopy(house["floor"][0])
        twin["name"] = "Twin"
        house["floor"].append(twin)
        await bps.save_bps_data(hass, house)
        await robot.async_match_floor_names(house)
        # Another name, even with every one of its receivers: nothing moves.
        assert {s["floor"] for s in robot.data["evidence"]} == {"Home"}
        assert robot.view("House")["stops"] == 0 and robot.view("House")["can_undo"] is False
        assert (await robot.async_check("House", "test"))["decision"] == "not_enough"
        assert set(robot.data["last"]) == {"Home", "House"}
        # Its name back: all of it is there again.
        await bps.save_bps_data(hass, applied)
        assert robot.view("Home")["stops"] == 48 and robot.view("Home")["can_undo"] is True
    asyncio.run(main())


def test_a_hand_swap_of_two_names_applies_nothing_to_the_wrong_floor(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        layout = make_layout()
        up = {"name": "Up", "scale": SCALE, "zones": copy.deepcopy(layout["floor"][0]["zones"]),
              "receivers": [{"entity_id": f"up_{i}", "cords": {"x": (1 + 3 * i) * SCALE, "y": SCALE},
                             "height": RX_H} for i in range(4)]}
        layout["floor"].append(up)
        await bps.save_bps_data(hass, layout)
        await robot.async_add(make_evidence(), "r1")
        assert (await robot.async_check("Home", "test"))["decision"] == "applied"
        swapped = copy.deepcopy(bps.get_bps_data(hass))
        swapped["floor"][0]["name"], swapped["floor"][1]["name"] = "Up", "Home"
        await bps.save_bps_data(hass, swapped)
        before = copy.deepcopy(swapped["floor"][1]["receivers"])
        report = await robot.async_check("Home", "test")       # the stops' receivers aren't on it
        assert report["decision"] == "not_enough"
        assert bps.get_bps_data(hass)["floor"][1]["receivers"] == before
        assert robot.view("Home")["can_undo"] is False
    asyncio.run(main())


def test_a_respelled_floor_with_nothing_kept_gets_its_first_run(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_ensure_loaded()
        await robot.async_match_floor_names(bps.get_bps_data(hass))      # the panel looks, at the start
        await bps.save_bps_data(hass, _spelled_layout())                 # respelled mid-run
        await robot.async_match_floor_names(bps.get_bps_data(hass))      # and looks again
        await robot.async_add(make_evidence(), "r1")                     # the run ends: its stops say "Home"
        task = robot.spawn_check("Home", "after run r1")
        assert robot.is_checking("home ") and robot.is_checking("Home")      # one floor
        await task
        assert set(robot.data["last"]) == {"home "}
        assert robot.data["last"]["home "]["reason"] == "after run r1"
        assert robot.data["last"]["home "]["decision"] == "applied"
        assert {s["floor"] for s in robot.data["evidence"]} == {"home "}
    asyncio.run(main())


def test_a_check_asked_for_by_another_spelling_counts_as_the_layouts(tmp_path, monkeypatch):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, _spelled_layout())
        await robot.async_add(make_evidence(), "r1")
        seen = []
        real = robot._check_locked

        async def spy(floor_name, reason, apply):
            seen.append((floor_name, robot.is_checking("home "), robot.is_checking("Home")))
            return await real(floor_name, reason, apply)
        monkeypatch.setattr(robot, "_check_locked", spy)
        report = await robot.async_check("Home", "test")
        assert seen == [("Home", True, True)] and not robot.is_checking()     # resolved inside
        assert report["floor"] == "home " and report["decision"] == "applied"
    asyncio.run(main())


def test_two_spellings_kept_merge_and_the_newer_report_stays(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await robot.async_ensure_loaded()
        robot.data["evidence"] = make_evidence(places=PLACES_M[:2], visits=1)
        robot.data["last"] = {"Home": {"checked_at": 5.0, "reason": "older"},
                              "HOME": {"checked_at": 9.0, "reason": "newer"},
                              "home ": {"checked_at": 7.0, "reason": "kept as spelled"}}
        robot.data["previous"] = {"Home": {"at": 3.0, "kind": "robot"}}
        await robot.async_match_floor_names(_spelled_layout())
        assert set(robot.data["last"]) == {"home "} and robot.data["last"]["home "]["reason"] == "newer"
        assert robot.data["previous"]["home "]["kind"] == "robot"
        assert {s["floor"] for s in robot.data["evidence"]} == {"home "}
        # Two floors it could be (hand-made): neither.
        robot.data["evidence"][0]["floor"] = "Home"
        both = _spelled_layout("home ")
        both["floor"].append(dict(copy.deepcopy(both["floor"][0]), name="HOME"))
        await robot.async_match_floor_names(both)
        assert robot.data["evidence"][0]["floor"] == "Home" and robot.resolve_floor("Home", both) == "Home"
    asyncio.run(main())


def test_the_card_finds_a_respelled_floor(tmp_path, monkeypatch):
    async def main():
        env = _survey_env(tmp_path, monkeypatch)
        await env.setup()
        await bps.save_bps_data(env.hass, _spelled_layout())       # the robot's stops say "Home"
        robot = rc.get_robot_calibration(env.hass)
        await robot.async_ensure_loaded()
        robot.data["evidence"] = make_evidence(places=PLACES_M[:2], visits=1)
        status, _st = await env.get()
        assert status == 200
        assert {s["floor"] for s in robot.data["evidence"]} == {"home "}
    asyncio.run(main())


def test_auto_calibration_matches_floor_names_before_its_solve(tmp_path, monkeypatch):
    hass, robot = _robot(tmp_path)

    async def main():
        layout = make_layout(auto=True)
        await bps.save_bps_data(hass, layout)
        await robot.async_ensure_loaded()
        order = []
        real = robot.async_match_floor_names

        async def match(coords):
            order.append("match")
            await real(coords)
        monkeypatch.setattr(robot, "async_match_floor_names", match)
        monkeypatch.setattr(robot, "joint_active", lambda floor: order.append(("joint", floor)) or False)
        cal = cal_mod.get_calibration_state(hass)
        cal.update(mode="auto", started_at=time.time() - cal_mod.AUTO_MIN_WINDOW - 1,
                   receivers=cal_mod._build_receiver_map(layout))
        await cal_mod._auto_solve_and_apply_locked(hass, cal)
        assert order[:2] == ["match", ("joint", "Home")], order
    asyncio.run(main())


def test_everything_kept_under_a_spelling_follows_it(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await robot.async_ensure_loaded()
        # Kept nowhere but as these: a joint entry, the tag's trim owner, an
        # undo's trim owner.
        robot.data["joint"] = {"Up": {"runs": ["r1"], "trim": True}}
        robot.data["trim_owner"] = {TRACKER: "Attic"}
        robot.data["previous"] = {"Home": {"at": 1.0, "trim_owner": {"device_tracker.phone": "Cellar"}}}
        layout = make_layout()
        for name in ("up", "attic", "cellar"):
            layout["floor"].append({"name": name, "scale": SCALE, "zones": [], "receivers": []})
        await robot.async_match_floor_names(layout)
        assert robot.data["joint"] == {"up": {"runs": ["r1"], "trim": True}}
        assert robot.data["trim_owner"] == {TRACKER: "attic"}
        assert robot.data["previous"]["Home"]["trim_owner"] == {"device_tracker.phone": "cellar"}
        saved = hass._store_backing["bps_robot_calibration"]          # saved, with nothing else saving
        assert saved["joint"] == {"up": {"runs": ["r1"], "trim": True}} and saved["trim_owner"] == {TRACKER: "attic"}
        # Two undo records: the newer stays.
        robot.data["previous"] = {"Home": {"at": 9.0, "kind": "newer"}, "home ": {"at": 2.0, "kind": "older"}}
        await robot.async_match_floor_names(_spelled_layout())
        assert robot.data["previous"] == {"home ": {"at": 9.0, "kind": "newer"}}
    asyncio.run(main())


def test_an_undo_right_after_a_respelling_finds_its_record(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        assert (await robot.async_check("Home", "test"))["decision"] == "applied"
        spelled = copy.deepcopy(bps.get_bps_data(hass))
        spelled["floor"][0]["name"] = "home "
        await bps.save_bps_data(hass, spelled)                # nothing has looked since
        await robot.async_undo("home ")
        assert robot.data["last"]["home "]["decision"] == "undone"
        assert all("correction" not in r for r in bps.get_bps_data(hass)["floor"][0]["receivers"])
    asyncio.run(main())


def test_a_respelling_while_a_check_waits_its_turn_is_caught(tmp_path):
    hass, robot = _robot(tmp_path)

    async def main():
        await bps.save_bps_data(hass, make_layout())
        await robot.async_add(make_evidence(), "r1")
        await robot._check_lock.acquire()                     # another check is running
        task = asyncio.ensure_future(robot.async_check("Home", "test"))
        await asyncio.sleep(0)
        await bps.save_bps_data(hass, _spelled_layout())
        await robot.async_match_floor_names(bps.get_bps_data(hass))     # the panel looks
        assert robot.view("home ")["checking"] is True and robot.is_checking("HOME")
        robot._check_lock.release()
        report = await task
        assert report["floor"] == "home " and report["decision"] == "applied"
        assert set(robot.data["last"]) == {"home "}
        assert not robot.is_checking() and robot._pending == {}
    asyncio.run(main())
