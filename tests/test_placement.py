"""Receiver placement advice (placement.py, issue #81) and its API view.

The model is upstream Hogster/BPS's (a Cramer-Rao error grid with a ranging
noise fitted on the calibration pairs, and a greedy "best extra receiver"); the
tests pin what the fork adds: slant-range heights, per-tracker heights, time
weighting from the metre-based position history, identity matching of the
calibration's receiver names, and that the view is admin-only and read-only.
"""
import asyncio
import copy
import json
import math
import types

import numpy as np
import pytest

import bps
from bps import history, placement as P
from conftest import ADMIN, NON_ADMIN, make_hass

SCALE = 50.0   # px per metre in the synthetic floors below


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _rx(slug, x_m, y_m, height=None, **extra):
    r = {"entity_id": slug, "cords": {"x": x_m * SCALE, "y": y_m * SCALE}}
    if height is not None:
        r["height"] = height
    r.update(extra)
    return r


def _zone(name, x0, y0, x1, y1, **extra):
    z = {"entity_id": name, "poly": True, "cords": [
        {"x": x0 * SCALE, "y": y0 * SCALE}, {"x": x1 * SCALE, "y": y0 * SCALE},
        {"x": x1 * SCALE, "y": y1 * SCALE}, {"x": x0 * SCALE, "y": y1 * SCALE}]}
    z.update(extra)
    return z


def _house(receivers=None, zones=None, **top):
    """Two rooms side by side, 8 x 5 m each; receivers only in the left one."""
    floor = {
        "name": "Home", "scale": SCALE,
        "receivers": receivers if receivers is not None else [
            _rx("rx_a", 1, 1), _rx("rx_b", 7, 1), _rx("rx_c", 1, 4), _rx("rx_d", 7, 4)],
        "zones": zones if zones is not None else [
            _zone("Left", 0, 0, 8, 5), _zone("Right", 8, 0, 16, 5)],
    }
    layout = {"floor": [floor]}
    layout.update(top)
    return layout


def _track(points, floors=("Home",), zones=("",)):
    """A snapshot_tracks()-shaped track from (t, x_m, y_m, gap, zone) points."""
    zones = list(zones)
    z_of = []
    for p in points:
        z = p[4] if len(p) > 4 else ""
        if z not in zones:
            zones.append(z)
        z_of.append(zones.index(z))
    return {"t": [p[0] for p in points], "x": [p[1] for p in points],
            "y": [p[2] for p in points], "gap": [p[3] if len(p) > 3 else 0 for p in points],
            "f": [0] * len(points), "z": z_of, "floors": list(floors), "zones": zones}


def _stay(x, y, t0, seconds, step=30.0, zone=""):
    return [(t0 + i * step, x, y, 0, zone) for i in range(int(seconds // step))]


def _floor_report(layout, tracks=None, now=None, exclude=None, cal=None, **kw):
    rep = P.analyze(layout, cal or {}, tracks or {}, now or 2_000_000.0, exclude=exclude, **kw)
    json.dumps(rep)   # must be plain JSON (no numpy scalars) for json_response
    return rep, rep["floors"][0]


# --------------------------------------------------------------------------- #
# Noise model
# --------------------------------------------------------------------------- #
def _pairs(n, err_frac=0.3, clip=False):
    out = []
    for i in range(n):
        true = 1.0 + i
        meas = true * math.exp(err_frac)
        out.append({"tx": f"t{i}", "rx": f"r{i}", "true_m": true,
                    "measured_m": 40.0 if clip else meas, "corrected_m": meas})
    return out


def test_noise_model_falls_back_to_the_default_without_enough_pairs():
    a, b, factor, n = P.fit_noise_model(_pairs(P.MIN_PAIRS_FOR_FIT - 1), {})
    assert (a, b, factor, n) == (P.DEFAULT_A, P.DEFAULT_B, {}, P.MIN_PAIRS_FOR_FIT - 1)


def test_noise_model_fits_the_pairs_error_as_a_fraction():
    a, b, factor, n = P.fit_noise_model(_pairs(12, 0.25), {})
    assert n == 12
    # |bias| 0.25 and the default 0.3 jitter: hypot = 0.39, flat in distance.
    assert a == pytest.approx(math.hypot(0.25, 0.3), abs=1e-6)
    assert b == pytest.approx(0.0, abs=1e-9)
    assert all(v == pytest.approx(1.0) for v in factor.values())


def test_noise_model_uses_the_pair_samples_for_jitter():
    pairs = _pairs(10, 0.0)
    samples = {f"t{i}|r{i}": [2.0, 2.0, 2.0, 2.0, 2.0, 2.0] for i in range(10)}
    a, _, _, _ = P.fit_noise_model(pairs, samples)
    assert a == pytest.approx(0.1)   # zero bias, zero jitter: floored at 0.1


def test_noise_model_skips_clipped_and_garbage_pairs():
    bad = _pairs(20, clip=True) + [
        {"tx": "x", "rx": "y", "true_m": float("nan"), "measured_m": 2, "corrected_m": 2},
        {"tx": "x", "rx": "y", "true_m": 0, "measured_m": 2, "corrected_m": 2},
        {"tx": "x", "rx": "y", "true_m": True, "measured_m": 2, "corrected_m": 2},
        {"tx": 3, "rx": "y", "true_m": 2, "measured_m": 2, "corrected_m": 2},
        "junk", None,
    ]
    assert P.fit_noise_model(bad, {"x|y": ["a", None, float("inf")]})[3] == 0


def test_a_noisy_receiver_gets_a_larger_factor():
    pairs = []
    for i in range(12):
        err = 0.9 if i < 4 else 0.2
        pairs.append({"tx": "loud" if i < 4 else f"t{i}", "rx": f"r{i}", "true_m": 3.0,
                      "measured_m": 3.0 * math.exp(err), "corrected_m": 3.0 * math.exp(err)})
    _, _, factor, _ = P.fit_noise_model(pairs, {})
    assert factor["loud"] > 1.0 > factor["t5"]


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #
def test_factors_match_by_name_first_then_by_unique_hardware_token():
    rec = [{"entity_id": "kitchen_probe_f17464", "scanner_uid": None},
           {"entity_id": "renamed", "scanner_uid": "aa11bb"},
           {"entity_id": "exact", "scanner_uid": None}]
    factor = {"old_kitchen_f17464": 1.5, "hall_aa11bb": 0.7, "exact": 1.2}
    assert P.resolve_factors(rec, factor) == {
        "kitchen_probe_f17464": 1.5, "renamed": 0.7, "exact": 1.2}


def test_an_ambiguous_or_placed_token_is_not_borrowed():
    rec = [{"entity_id": "a_f17464", "scanner_uid": None},
           {"entity_id": "b_00aa11", "scanner_uid": None},
           {"entity_id": "c_00aa11x", "scanner_uid": None}]
    factor = {"x_f17464": 1.5, "y_f17464": 0.7,   # two keys share the token
              "b_00aa11": 1.1}                     # b's own name: exact match
    rec.append({"entity_id": "z_00aa11", "scanner_uid": None})
    out = P.resolve_factors(rec, factor)
    assert "a_f17464" not in out                    # ambiguous token
    assert out["b_00aa11"] == 1.1
    assert "z_00aa11" not in out                    # the only key is a placed receiver's


def test_one_scanner_placed_twice_counts_once():
    layout = _house(receivers=[_rx("rx_a", 1, 1), _rx("rx_a", 7, 4), _rx("rx_b", 7, 1),
                               _rx("rx_c", 1, 4)])
    _, fl = _floor_report(layout)
    assert [r["name"] for r in fl["receivers"]] == ["rx_a", "rx_b", "rx_c"]


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #
def _err_at(x, y, receivers, tracker_h=1.0, a=0.6):
    return float(P.error_field(np.array([x]), np.array([y]), receivers, a, 0.0, tracker_h)[0])


def _ring_of(angles_deg, r=3.0, cx=5.0, cy=5.0):
    return [(cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a)), 1, None)
            for a in angles_deg]


def test_surrounded_beats_one_sided_at_the_same_distances():
    around = _ring_of([0, 90, 180, 270])
    one_side = _ring_of([150, 170, 190, 210])
    assert _err_at(5, 5, around) < 0.75 * _err_at(5, 5, one_side)


def test_collinear_receivers_cannot_fix_the_cross_axis():
    line = [(0, 0, 1, None), (5, 0, 1, None), (10, 0, 1, None)]
    assert _err_at(5, 0.0001, line) == pytest.approx(P.ERR_CAP_M, rel=0.2) or \
        _err_at(5, 0.0001, line) > 3 * _err_at(5, 3, line)


def test_out_of_range_or_single_receiver_is_capped():
    assert _err_at(0, 0, [(1, 0, 1, None)]) == P.ERR_CAP_M
    far = [(100, 0, 1, None), (0, 100, 1, None), (100, 100, 1, None)]
    assert _err_at(0, 0, far) == P.ERR_CAP_M


def test_a_receiver_high_above_says_little_about_the_map_position():
    level = _ring_of([0, 90, 180]) + [(5, 5.8, 1, 1.0)]
    high = _ring_of([0, 90, 180]) + [(5, 5.8, 1, 3.5)]
    # Close to the high one, its slant range barely moves with the position:
    # the near receiver that made the fix sharp is almost worthless up there.
    assert _err_at(5, 5, high) > 1.5 * _err_at(5, 5, level)
    assert _err_at(5, 5, high) == pytest.approx(_err_at(5, 5, _ring_of([0, 90, 180])), rel=0.1)


def test_no_height_means_at_tracker_height():
    a = [(0, 0, 1, None), (4, 0, 1, None), (2, 3, 1, None)]
    b = [(0, 0, 1, 0.1), (4, 0, 1, 0.1), (2, 3, 1, 0.1)]
    assert _err_at(2, 1, a, tracker_h=0.1) == pytest.approx(_err_at(2, 1, b, tracker_h=0.1))
    assert _err_at(2, 1, b, tracker_h=0.1) < _err_at(2, 1, b, tracker_h=2.5)


def test_tracker_height_matches_the_solver():
    layouts = [
        {}, {"tracker_height": 0.4}, {"tracker_height": True}, {"tracker_height": 9},
        {"tracker_heights": {"tag": 0.1}, "tracker_height": 0.7},
        {"tracker_heights": {"tag": float("nan")}}, {"tracker_heights": "junk"},
        {"tracker_heights": {"tag": False}, "tracker_height": 0.3}, None,
    ]
    for lay in layouts:
        for ent in ("tag", "other", None):
            assert P.tracker_height(lay, ent) == bps._tracker_height(lay, ent), (lay, ent)


# --------------------------------------------------------------------------- #
# Time spent
# --------------------------------------------------------------------------- #
def test_point_dwell_caps_silences():
    hb = 30.0
    dropout = max(hb * history.DROPOUT_GAP_FACTOR, history.DROPOUT_GAP_MIN)
    t = [0, 10, 40, 1000, 1030, 5000]
    gap = [1, 0, 0, 0, history.GAP_DROPOUT, history.GAP_DROPOUT]
    sec = P.point_dwell(t, gap, now_ts=5010, heartbeat=hb)
    assert list(sec) == [10, 30, dropout, hb, hb, 10]
    assert list(P.point_dwell([100], [0], now_ts=50, heartbeat=hb)) == [0]   # clock behind
    # As history.record writes it: only the first point after a silence is
    # flagged. The point BEFORE the silence is the one capped, and the last
    # point stands for one heartbeat however long ago it was.
    real = [0, 30, 60, 1000, 1030]
    flags = [0, 0, 0, history.GAP_DROPOUT, 0]
    assert list(P.point_dwell(real, flags, now_ts=1060, heartbeat=hb)) == [30, 30, hb, 30, 30]
    assert P.point_dwell(real, flags, now_ts=1030 + 3600, heartbeat=hb)[-1] == hb
    assert len(P.point_dwell([], [], 0, hb)) == 0


def test_zone_visits_count_short_visits_and_bounces():
    pts = (_stay(1, 1, 0, 600, zone="A") + _stay(9, 1, 600, 30, zone="B")
           + _stay(1, 1, 630, 600, zone="A") + _stay(9, 1, 1230, 600, zone="B"))
    dwell, visits, flaps, bounces = P.zone_visits({"t": _track(pts)}, "Home", 1830, 30.0)
    assert visits == {"A": 2, "B": 2}
    assert flaps == {"B": 1}
    assert bounces == {("A", "B"): 1}
    assert dwell["A"] == pytest.approx(1200) and dwell["B"] == pytest.approx(630)


def test_a_dropout_is_not_a_jump():
    # Silence after A, heard again in B for 20 s (only that first point is
    # flagged, as history.record does), then back in A.
    pts = (_stay(1, 1, 0, 600, zone="A") + [(700, 9, 1, history.GAP_DROPOUT, "B")]
           + [(720, 1, 1, 0, "A")] + _stay(1, 1, 750, 300, zone="A"))
    _, _, flaps, bounces = P.zone_visits({"t": _track(pts)}, "Home", 1100, 30.0)
    assert not flaps and not bounces


def test_other_floors_points_do_not_count():
    tr = _track(_stay(9, 1, 0, 3600, zone="Right"), floors=("Home", "Up"))
    tr["f"] = [1] * len(tr["t"])
    dwell, visits, _, _ = P.zone_visits({"t": tr}, "Home", 3600, 30.0)
    assert not dwell and not visits
    layout = _house()
    rep, fl = _floor_report(layout, {"t": tr}, now=3600)
    assert fl["tracked_h"] == 0


def test_snapshot_is_a_copy():
    hist = history.PositionHistory(history.history_config({}))
    hist.record("tag", 1000.0, 1.0, 2.0, "Home", SCALE, "Left")
    snap = P.snapshot_tracks(hist)
    hist.record("tag", 1100.0, 5.0, 2.0, "Home", SCALE, "Left")
    assert list(snap["tag"]["t"]) == [1000.0]
    assert snap["tag"]["floors"] == ["Home"] and snap["tag"]["zones"] == ["", "Left"]


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #
def test_the_room_without_receivers_is_worst_and_gets_the_pick():
    _, fl = _floor_report(_house())
    assert fl["ok"]
    assert [z["zone"] for z in fl["zones"]][0] == "Right"
    assert fl["picks"] and fl["picks"][0]["zone"] == "Right"
    for p in fl["picks"]:
        before, after = p["weighted_err_before_m"], p["weighted_err_after_m"]
        assert 5 < p["gain_pct"] <= 100
        assert p["gain_pct"] == pytest.approx(100 * (before - after) / before, abs=0.5)
        assert p["zone_err_after_m"] < p["zone_err_before_m"]
    assert fl["picks"][1]["weighted_err_before_m"] == fl["picks"][0]["weighted_err_after_m"]
    g = fl["grid"]
    assert len(g["err"]) == len(g["in_zone"]) == g["nx"] * g["ny"]


def test_picks_keep_their_distance():
    _, fl = _floor_report(_house())
    pts = [(r["x"], r["y"]) for r in fl["receivers"]]
    for p in fl["picks"]:
        for x, y in pts:
            assert math.hypot(p["x"] - x, p["y"] - y) / SCALE >= P.MIN_SPACING_M - 1e-9
        pts.append((p["x"], p["y"]))


def test_time_spent_pulls_the_pick_to_where_people_are():
    zones = [_zone("Left", 0, 0, 8, 5), _zone("Right", 8, 0, 16, 5), _zone("Far", 16, 0, 24, 5)]
    recs = [_rx("rx_a", 1, 1), _rx("rx_b", 7, 1), _rx("rx_c", 1, 4), _rx("rx_d", 7, 4),
            _rx("rx_e", 12, 2.5)]
    layout = _house(receivers=recs, zones=zones)
    _, empty = _floor_report(layout)
    # Nobody home: every zone weighs the same, so the worst room gets it.
    assert empty["picks"][0]["zone"] == "Far" and empty["tracked_h"] == 0
    # Six hours at a desk in Left, the room that is already covered: even
    # there, more is to gain where someone actually sits.
    lived = {"me": _track(_stay(4, 2.5, 0, 6 * 3600, zone="Left"))}
    _, busy = _floor_report(layout, lived, now=6 * 3600)
    assert busy["tracked_h"] == pytest.approx(6.0, abs=0.1)
    assert busy["picks"][0]["zone"] == "Left"
    left_now = next(z for z in busy["zones"] if z["zone"] == "Left")
    assert left_now["dwell_h"] == pytest.approx(6.0, abs=0.1)


def test_each_point_counts_the_time_until_the_next():
    # A 20-minute walk recorded every 2 s is 20 minutes, not 600 heartbeats.
    walk = {"me": _track(_stay(12, 2.5, 0, 1200, step=2.0, zone="Right"))}
    _, fl = _floor_report(_house(), walk, now=1200)
    assert fl["tracked_s"] == 1200


def test_a_few_minutes_of_history_are_reported():
    # Under 0.1 h rounds tracked_h to 0, but the time still weighs; the panel
    # reads tracked_s so it does not claim there is no history.
    short = {"me": _track(_stay(12, 2.5, 0, 150, step=10.0, zone="Right"))}
    _, fl = _floor_report(_house(), short, now=150)
    assert fl["tracked_h"] == 0 and fl["tracked_s"] == 150


def test_excluded_trackers_do_not_weigh():
    layout = _house()
    tracks = {"robot": _track(_stay(2, 2, 0, 6 * 3600, zone="Left"))}
    rep, counted = _floor_report(layout, tracks, now=6 * 3600, exclude=[])
    rep2, left_out = _floor_report(layout, tracks, now=6 * 3600, exclude=["robot"])
    assert counted["tracked_h"] > 5 and left_out["tracked_h"] == 0
    assert [t["used"] for t in rep2["trackers"]] == [False]
    left = lambda f: next(z for z in f["zones"] if z["zone"] == "Left")
    assert left(counted)["dwell_h"] == pytest.approx(6.0, abs=0.1) and left(counted)["visits"] == 1
    assert left(left_out)["dwell_h"] == 0 and left(left_out)["visits"] == 0


def test_unfiltered_twins_are_left_out_by_default():
    tr = _track(_stay(2, 2, 0, 3600, zone="Left"))
    tracks = {"tag": tr, "tag_unfiltered": copy.deepcopy(tr), "lone_unfiltered": copy.deepcopy(tr)}
    rep, fl = _floor_report(_house(), tracks, now=3600)
    used = {t["entity"]: t["used"] for t in rep["trackers"]}
    assert used == {"tag": True, "tag_unfiltered": False, "lone_unfiltered": True}
    assert {t["entity"]: t["twin_of"] for t in rep["trackers"]}["tag_unfiltered"] == "tag"
    assert fl["tracked_h"] == pytest.approx(2.0, abs=0.05)
    # A list of trackers to leave out does not bring the twins back (one that
    # shows up after the user made their choice stays out); only include does.
    rep, _ = _floor_report(_house(), tracks, now=3600, exclude=["lone_unfiltered"])
    assert {t["entity"]: t["used"] for t in rep["trackers"]}["tag_unfiltered"] is False
    rep, fl = _floor_report(_house(), tracks, now=3600, include=["tag_unfiltered"])
    assert {t["entity"]: t["used"] for t in rep["trackers"]}["tag_unfiltered"] is True
    assert fl["tracked_h"] == pytest.approx(3.0, abs=0.05)


def test_a_robots_tag_is_left_out_unless_ticked():
    tr = _track(_stay(2, 2, 0, 3600, zone="Left"))
    tracks = {"phone": tr, "ro_tag": copy.deepcopy(tr), "ro_tag_unfiltered": copy.deepcopy(tr)}
    rep, fl = _floor_report(_house(), tracks, now=3600, robots={"ro_tag"})
    rows = {t["entity"]: t for t in rep["trackers"]}
    assert {e: r["used"] for e, r in rows.items()} == {
        "phone": True, "ro_tag": False, "ro_tag_unfiltered": False}
    # The twin is the same tag read without smoothing: a robot's too.
    assert {e: r["robot"] for e, r in rows.items()} == {
        "phone": False, "ro_tag": True, "ro_tag_unfiltered": True}
    assert fl["tracked_h"] == pytest.approx(1.0, abs=0.05)
    # The survey set to the twin itself: the tag it shadows is the robot's too.
    rep, fl = _floor_report(_house(), tracks, now=3600, robots={"ro_tag_unfiltered"})
    assert {t["entity"]: (t["used"], t["robot"]) for t in rep["trackers"]} == {
        "phone": (True, False), "ro_tag": (False, True), "ro_tag_unfiltered": (False, True)}
    assert fl["tracked_h"] == pytest.approx(1.0, abs=0.05)
    # Only one of the two in the history (the other sensors were switched
    # off since): still the robot's, whichever name the survey has.
    for history_has, survey_names in (("ro_tag_unfiltered", "ro_tag"), ("ro_tag", "ro_tag_unfiltered")):
        lone = {"phone": tr, history_has: copy.deepcopy(tr)}
        rep, _ = _floor_report(_house(), lone, now=3600, robots={survey_names})
        assert {t["entity"]: (t["used"], t["robot"]) for t in rep["trackers"]} == {
            "phone": (True, False), history_has: (False, True)}, (history_has, survey_names)
    # Another tag that merely starts with the robot's name is not the robot's.
    rep, _ = _floor_report(_house(), {"ro_tag2": tr}, now=3600, robots={"ro_tag", ""})
    assert [(t["used"], t["robot"]) for t in rep["trackers"]] == [(True, False)]
    # Ticked (include), it counts; a list to leave out doesn't bring it back.
    rep, fl = _floor_report(_house(), tracks, now=3600, robots={"ro_tag"}, include=["ro_tag"])
    assert {t["entity"]: t["used"] for t in rep["trackers"]}["ro_tag"] is True
    assert fl["tracked_h"] == pytest.approx(2.0, abs=0.05)
    rep, _ = _floor_report(_house(), tracks, now=3600, robots={"ro_tag"}, exclude=["phone"])
    assert {t["entity"]: t["used"] for t in rep["trackers"]} == {
        "phone": False, "ro_tag": False, "ro_tag_unfiltered": False}
    # Without a robot survey nothing changes.
    rep, _ = _floor_report(_house(), tracks, now=3600)
    assert {t["entity"]: t["used"] for t in rep["trackers"]}["ro_tag"] is True
    assert not any(t["robot"] for t in rep["trackers"])


def test_each_tracker_is_weighed_at_its_own_height():
    recs = [_rx("rx_a", 1, 1, 2.5), _rx("rx_b", 7, 1, 2.5), _rx("rx_c", 1, 4, 2.5),
            _rx("rx_d", 7, 4, 2.5)]
    layout = _house(receivers=recs, tracker_heights={"ankle": 0.1, "phone": 1.2})
    tracks = {"ankle": _track(_stay(4, 2, 0, 3600, zone="Left")),
              "phone": _track(_stay(4, 2, 0, 3 * 3600, zone="Left"))}
    _, fl = _floor_report(layout, tracks, now=3 * 3600)
    hs = {h["h"]: h for h in fl["heights"]}
    assert set(hs) == {0.1, 1.2}
    assert hs[1.2]["share"] > hs[0.1]["share"]
    assert hs[0.1]["trackers"] == ["ankle"]
    # Under receivers at 2.5 m an ankle tag (dz 2.4) is worse off than a phone.
    _, ankle_only = _floor_report(layout, tracks, now=3 * 3600, exclude=["phone"])
    _, phone_only = _floor_report(layout, tracks, now=3 * 3600, exclude=["ankle"])
    left = lambda f: next(z for z in f["zones"] if z["zone"] == "Left")["err_m"]
    assert left(ankle_only) > left(phone_only)
    # The map shows both, by their share of the time (the phone's, mostly).
    assert left(phone_only) < left(fl) < left(ankle_only)
    assert left(fl) - left(phone_only) < left(ankle_only) - left(fl)


def test_at_most_a_few_heights_are_searched_apart():
    hs = {"t1": 0.1, "t2": 0.2, "t3": 1.0, "t4": 1.1, "t5": 1.8, "t6": 2.0}
    layout = _house(tracker_heights=hs)
    tracks = {e: _track(_stay(4, 2, 0, 3600, zone="Left")) for e in hs}
    _, fl = _floor_report(layout, tracks, now=3600)
    assert len(fl["heights"]) == P.MAX_HEIGHT_GROUPS
    assert [g["h"] for g in fl["heights"]] == pytest.approx([0.15, 1.05, 1.9])
    assert sorted(t for g in fl["heights"] for t in g["trackers"]) == sorted(hs)
    assert sum(g["share"] for g in fl["heights"]) == pytest.approx(1.0, abs=0.01)


def test_a_new_receiver_is_assumed_at_the_floors_usual_height():
    recs = [_rx("rx_a", 1, 1, 0.1), _rx("rx_b", 7, 1, 0.1), _rx("rx_c", 1, 4, 2.0),
            _rx("rx_d", 7, 4, 0.1)]
    _, fl = _floor_report(_house(receivers=recs))
    assert fl["picks"][0]["height_m"] == 0.1
    _, fl = _floor_report(_house())
    assert fl["picks"][0]["height_m"] is None


@pytest.mark.parametrize("factor", [None, 1.8])
def test_a_receiver_placed_at_the_suggestion_delivers_what_it_promised(factor, monkeypatch):
    # High mounts and an ankle tag: the new receiver's 2.6 m height matters.
    # With every receiver calibrated as noisier than the fit, a new one is
    # assumed as noisy as the usual one.
    if factor is not None:
        monkeypatch.setattr(P, "resolve_factors",
                            lambda receivers, _f: {r["entity_id"]: factor for r in receivers})
    recs = [_rx(n, x, y, 2.6) for n, x, y in
            (("rx_a", 1, 1), ("rx_b", 7, 1), ("rx_c", 1, 4), ("rx_d", 7, 4))]
    layout = _house(receivers=recs, tracker_height=0.1)
    _, fl = _floor_report(layout)
    p1 = fl["picks"][0]
    assert p1["height_m"] == 2.6
    placed = copy.deepcopy(layout)
    placed["floor"][0]["receivers"].append(
        {"entity_id": "new", "cords": {"x": p1["x"], "y": p1["y"]}, "height": 2.6})
    _, after = _floor_report(placed)
    assert after["weighted_err_m"] == pytest.approx(p1["weighted_err_after_m"], abs=0.011)


def test_no_go_zones_take_no_weight_and_no_pick():
    zones = [_zone("Left", 0, 0, 8, 5), _zone("Right", 8, 0, 16, 5),
             _zone("Void", 8, 0, 16, 5, no_go=True)]
    _, fl = _floor_report(_house(zones=zones))
    assert all(p["zone"] != "Right" for p in fl["picks"])
    g = fl["grid"]
    xs = [g["x0"] + (i % g["nx"] + 0.5) * g["step"] for i in range(len(g["in_zone"]))]
    assert not any(g["in_zone"][i] and xs[i] > 8.2 * SCALE for i in range(len(xs)))


def test_offline_receivers_are_marked_but_still_count():
    _, on = _floor_report(_house())
    _, off = _floor_report(_house(), offline=["rx_a"])
    assert [r["offline"] for r in off["receivers"]] == [True, False, False, False]
    assert off["grid"]["err"] == on["grid"]["err"]


def test_calibration_factors_reach_the_receivers():
    matrix = []
    for i in range(10):
        noisy = i < 4
        matrix.append({"tx": "rx_a" if noisy else "rx_b", "rx": "rx_c" if i % 2 else "rx_d",
                       "true_m": 3.0, "measured_m": 3.0 * math.exp(0.9 if noisy else 0.2),
                       "corrected_m": 3.0 * math.exp(0.9 if noisy else 0.2)})
    cal = {"results": {"Home": {"matrix": matrix}}, "samples": {}}
    rep, fl = _floor_report(_house(), cal=cal)
    assert rep["model"]["calibrated"] and rep["model"]["pairs"] == 10
    f = {r["name"]: r for r in fl["receivers"]}
    assert f["rx_a"]["factor"] > f["rx_b"]["factor"] and f["rx_a"]["calibrated"]


@pytest.mark.parametrize("floor", [
    {"name": "F", "scale": 0, "receivers": [_rx("a", 1, 1)], "zones": [_zone("Z", 0, 0, 2, 2)]},
    {"name": "F", "scale": SCALE, "receivers": [], "zones": [_zone("Z", 0, 0, 2, 2)]},
    {"name": "F", "scale": SCALE, "receivers": [_rx("a", 1, 1)], "zones": []},
    {"name": "F", "scale": float("nan"), "receivers": [_rx("a", 1, 1)], "zones": [_zone("Z", 0, 0, 2, 2)]},
])
def test_a_floor_without_the_basics_says_why(floor):
    rep, fl = _floor_report({"floor": [floor]})
    assert fl["ok"] is False and fl["reason"]


def test_garbage_in_the_layout_is_skipped():
    layout = _house()
    fl = layout["floor"][0]
    fl["receivers"] += [{"entity_id": "nan", "cords": {"x": float("nan"), "y": 1}},
                        {"entity_id": None, "cords": {"x": 1, "y": 1}},
                        {"entity_id": "nocords"}, "junk",
                        _rx("tall", 3, 3, height=float("inf"))]
    fl["zones"] += [{"entity_id": "bad", "cords": [{"x": "a"}]}, "junk",
                    {"entity_id": "bow", "poly": True, "cords": [
                        {"x": 0, "y": 0}, {"x": 100, "y": 100}, {"x": 100, "y": 0}, {"x": 0, "y": 100}]}]
    layout["floor"] += ["junk", {"name": "Empty"}]
    rep = P.analyze(layout, {"results": "junk", "samples": None}, {}, 1.0)
    json.dumps(rep)
    names = [r["name"] for r in rep["floors"][0]["receivers"]]
    assert names == ["rx_a", "rx_b", "rx_c", "rx_d", "tall"]
    assert rep["floors"][0]["receivers"][-1]["height"] is None
    assert rep["floors"][1]["ok"] is False
    assert P.analyze(None, None, None, 1.0)["floors"] == []


def test_a_huge_floor_gets_coarser_cells():
    zones = [_zone("Hall", 0, 0, 200, 200)]
    recs = [_rx("a", 10, 10), _rx("b", 190, 10), _rx("c", 100, 190)]
    _, fl = _floor_report(_house(receivers=recs, zones=zones))
    g = fl["grid"]
    assert g["nx"] * g["ny"] <= P.MAX_CELLS * 1.05
    assert g["step"] > P.GRID_M * SCALE


# --------------------------------------------------------------------------- #
# The API view
# --------------------------------------------------------------------------- #
class _Req:
    def __init__(self, hass, user=ADMIN, query=None):
        self.app = {"hass": hass}
        self.query = query or {}
        self._user = user

    def get(self, key, default=None):
        return self._user if key == "hass_user" else default


def _api_hass(tmp_path, layout=None):
    hass = make_hass(tmp_path)
    run(bps.save_bps_data(hass, layout or _house()))
    return hass


def test_the_view_refuses_non_admins(tmp_path):
    hass = _api_hass(tmp_path)
    resp = run(bps.BPSPlacementAPI().get(_Req(hass, user=NON_ADMIN)))
    assert resp.status == 403


def _cal_matrix():
    matrix = []
    for i in range(10):
        noisy = i < 4
        matrix.append({"tx": "rx_a" if noisy else "rx_b", "rx": "rx_c" if i % 2 else "rx_d",
                       "true_m": 3.0, "measured_m": 3.0 * math.exp(0.9 if noisy else 0.2),
                       "corrected_m": 3.0 * math.exp(0.9 if noisy else 0.2)})
    return matrix


def test_the_view_reports_and_changes_nothing(tmp_path):
    hass = _api_hass(tmp_path, _house(history_heartbeat=120))
    hist = bps.get_position_history(hass)
    for i in range(120):
        hist.record("tag", 1_000_000.0 + 30 * i, 12.0 + 0.5 * (i % 2), 2.5, "Home", SCALE, "Right")
    hass.data["bps"]["rl_offline"] = ["rx_b"]
    bps.get_calibration_state(hass)["results"]["Home"] = {"matrix": _cal_matrix()}
    before = copy.deepcopy(bps.get_bps_data(hass))
    hass._store_saves.clear()
    resp = run(bps.BPSPlacementAPI().get(_Req(hass)))
    assert resp.status == 200
    rep = resp.json_body
    json.dumps(rep)
    fl = rep["floors"][0]
    assert fl["ok"] and fl["tracked_h"] > 0
    # 119 steps of 30 s, then the last point stands for the layout's 120 s
    # heartbeat (the clock is long past it).
    assert fl["tracked_s"] == 119 * 30 + 120
    assert [r["offline"] for r in fl["receivers"]] == [False, True, False, False]
    assert rep["model"]["calibrated"] and rep["model"]["pairs"] == 10
    assert rep["history"]["enabled"] is True
    assert hass._store_saves == [] and bps.get_bps_data(hass) == before


def test_the_view_reads_exclusions_from_the_query(tmp_path):
    hass = _api_hass(tmp_path)
    hist = bps.get_position_history(hass)
    for ent in ("tag", "tag_unfiltered", "robot"):
        for i in range(10):
            hist.record(ent, 1_000_000.0 + 30 * i, 12.0, 2.5, "Home", SCALE, "Right")
    used = lambda q: {t["entity"]: t["used"]
                      for t in run(bps.BPSPlacementAPI().get(_Req(hass, query=q))).json_body["trackers"]}
    assert used({}) == {"robot": True, "tag": True, "tag_unfiltered": False}
    assert used({"exclude": ""}) == {"robot": True, "tag": True, "tag_unfiltered": False}
    assert used({"exclude": "robot, ,,"}) == {"robot": False, "tag": True, "tag_unfiltered": False}
    assert used({"include": "tag_unfiltered"}) == {
        "robot": True, "tag": True, "tag_unfiltered": True}
    # Leaving a tracker out wins over counting it.
    assert used({"exclude": "tag_unfiltered", "include": "tag_unfiltered"})["tag_unfiltered"] is False


def test_the_view_leaves_the_robot_surveys_tags_out(tmp_path):
    hass = _api_hass(tmp_path)
    hist = bps.get_position_history(hass)
    for ent in ("phone", "ro_tag", "old_tag"):
        for i in range(10):
            hist.record(ent, 1_000_000.0 + 30 * i, 12.0, 2.5, "Home", SCALE, "Right")
    used = lambda q: {t["entity"]: t["used"]
                      for t in run(bps.BPSPlacementAPI().get(_Req(hass, query=q))).json_body["trackers"]}
    assert used({}) == {"old_tag": True, "phone": True, "ro_tag": True}     # no survey yet
    # The survey's tag starts out unticked; a tag an older run used doesn't
    # (it may be back on someone's keys).
    hass.data["bps"]["survey"] = types.SimpleNamespace(data={
        "settings": {"tracker": "ro_tag"},
        "runs": [{"tracker": "old_tag"}, {"tracker": None}, "junk"]})
    assert used({}) == {"old_tag": True, "phone": True, "ro_tag": False}
    assert used({"include": "ro_tag"}) == {"old_tag": True, "phone": True, "ro_tag": True}
    hass.data["bps"]["survey"] = types.SimpleNamespace(data={"settings": {"tracker": ""}})
    assert used({}) == {"old_tag": True, "phone": True, "ro_tag": True}
    hass.data["bps"]["survey"] = types.SimpleNamespace(data={"settings": None, "runs": None})
    assert used({}) == {"old_tag": True, "phone": True, "ro_tag": True}
    hass.data["bps"]["survey"] = object()                                    # no data at all
    assert used({}) == {"old_tag": True, "phone": True, "ro_tag": True}


def test_exclusion_parsing_is_bounded():
    assert bps._placement_exclude(None) == []
    assert bps._placement_exclude("") == []
    many = ",".join(f"t{i}" for i in range(500)) + "," + "x" * 300
    out = bps._placement_exclude(many)
    assert len(out) == bps.PLACEMENT_MAX_EXCLUDE and all(len(n) <= 255 for n in out)


def test_history_off_means_no_time_weighting(tmp_path):
    hass = _api_hass(tmp_path, _house(history_enabled=False))
    hist = bps.get_position_history(hass)
    hist.tracks["tag"] = history._Track()
    hist.tracks["tag"].append(1_000_000.0, 12.0, 2.5, 0, 1)
    hist.tracks["tag"].floors.append("Home")
    resp = run(bps.BPSPlacementAPI().get(_Req(hass)))
    rep = resp.json_body
    assert rep["trackers"] == [] and rep["history"]["enabled"] is False


def test_a_request_that_went_away_still_holds_off_the_next_one(tmp_path):
    """The executor cannot stop a job: a cancelled request's job runs on, and
    the next request waits for it instead of running a second one beside it."""
    import threading
    import time as _time

    hass = _api_hass(tmp_path)
    state = {"running": 0, "peak": 0, "calls": 0}
    guard = threading.Lock()

    def slow(func, *args):
        with guard:
            state["running"] += 1
            state["calls"] += 1
            state["peak"] = max(state["peak"], state["running"])
        _time.sleep(0.3)
        try:
            return func(*args)
        finally:
            with guard:
                state["running"] -= 1

    def executor(func, *args):   # HA's shape: a plain call returning a future
        return asyncio.get_running_loop().run_in_executor(None, slow, func, *args)

    hass.async_add_executor_job = executor

    async def scenario():
        first = asyncio.ensure_future(bps.BPSPlacementAPI().get(_Req(hass)))
        await asyncio.sleep(0.1)
        first.cancel()                 # the admin closed the page
        await asyncio.sleep(0.01)
        second = await bps.BPSPlacementAPI().get(_Req(hass))
        return first, second

    first, second = run(scenario())
    assert first.cancelled() and second.status == 200
    assert state["calls"] == 2 and state["peak"] == 1


def test_a_failing_analysis_is_a_500_not_a_crash(tmp_path, monkeypatch):
    hass = _api_hass(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(P, "analyze", boom)
    resp = run(bps.BPSPlacementAPI().get(_Req(hass)))
    assert resp.status == 500


# --------------------------------------------------------------------------- #
# Pinned by mutation testing
# --------------------------------------------------------------------------- #
def test_a_receiver_out_of_range_adds_nothing():
    near = _ring_of([0, 120, 240])
    far = near + [(5 + P.MAX_RANGE_M + 1, 5, 1, None)]
    assert _err_at(5, 5, far) == _err_at(5, 5, near)
    just_in = near + [(5 + P.MAX_RANGE_M - 1, 5, 1, None)]
    assert _err_at(5, 5, just_in) < _err_at(5, 5, near)


def test_a_weak_fix_is_capped_not_reported_as_tens_of_metres():
    far = _ring_of([0, 120, 240], r=14.0)
    assert _err_at(5, 5, far) == P.ERR_CAP_M
    assert _err_at(5, 5, _ring_of([0, 120, 240], r=3.0)) < P.ERR_CAP_M


def test_the_last_point_stands_for_one_heartbeat_at_most():
    sec = P.point_dwell([0, 10], [1, 0], now_ts=10_000, heartbeat=30.0)
    assert list(sec) == [10, 30]


def test_time_spent_is_spread_over_a_metre_and_kept_whole():
    step = P.GRID_M
    nx = ny = 12
    tr = {"one": _track(_stay(0.01, 0.01, 0, 3000))}   # an hour in the corner cell
    w = P._cell_dwell(tr, "Home", ["one"], 0.0, 0.0, step, nx, ny, now_ts=3000, heartbeat=30.0)
    assert w.sum() == pytest.approx(3000.0)          # the blur loses nothing off the edge
    grid = w.reshape(ny, nx)
    assert grid[0, 0] < 0.5 * w.sum()                # spread, not piled on one cell
    assert grid[0, 2] > 0 and grid[2, 0] > 0         # a metre away still gets some
    assert grid[11, 11] == pytest.approx(0.0, abs=1e-6)


def _one_room(receivers, tracks=None, now=None, **top):
    layout = {"floor": [{"name": "Home", "scale": SCALE, "receivers": receivers,
                         "zones": [_zone("Hall", 0, 0, 20, 6)]}]}
    layout.update(top)
    return _floor_report(layout, tracks, now=now, exclude=[])[1]


def test_each_pick_is_scored_with_every_receiver_before_it():
    recs = [_rx("a", 1, 1), _rx("b", 1, 5), _rx("c", 6, 3)]
    fl = _one_room(recs)
    assert len(fl["picks"]) == 2
    g = fl["grid"]
    xs = np.array([(g["x0"] + (i % g["nx"] + 0.5) * g["step"]) / SCALE for i in range(len(g["err"]))])
    ys = np.array([(g["y0"] + (i // g["nx"] + 0.5) * g["step"]) / SCALE for i in range(len(g["err"]))])
    inside = np.array(g["in_zone"], dtype=bool)
    rx = [(r["x"] / SCALE, r["y"] / SCALE, 1.0, None) for r in fl["receivers"]]
    for n, p in enumerate(fl["picks"], start=1):
        with_picks = rx + [(q["x"] / SCALE, q["y"] / SCALE, 1.0, None) for q in fl["picks"][:n]]
        err = P.error_field(xs, ys, with_picks, P.DEFAULT_A, P.DEFAULT_B, P.TRACKER_HEIGHT_M)
        assert p["zone_err_after_m"] == pytest.approx(float(err[inside].mean()), abs=0.011)


def test_picks_stay_apart_even_where_all_the_time_is_spent():
    recs = [_rx("a", 1, 1), _rx("b", 1, 5), _rx("c", 19, 3)]
    desk = {"me": _track(_stay(19, 0.5, 0, 12 * 3600, zone="Hall"))}   # a corner desk
    fl = _one_room(recs, desk, now=12 * 3600)
    p1, p2 = fl["picks"]
    # Both by the desk, but the second not piled onto the first (without the
    # spacing it lands 1.1 m away).
    assert math.hypot(p1["x"] - 19 * SCALE, p1["y"] - 0.5 * SCALE) / SCALE < 2.0
    assert math.hypot(p1["x"] - p2["x"], p1["y"] - p2["y"]) / SCALE >= P.MIN_SPACING_M
    # ...and never right on top of a receiver that is already there.
    recs.append(_rx("desk", 19, 0.5))
    fl = _one_room(recs, desk, now=12 * 3600)
    for p in fl["picks"]:
        assert math.hypot(p["x"] - 19 * SCALE, p["y"] - 0.5 * SCALE) / SCALE >= P.MIN_SPACING_M


def test_an_unvisited_zone_keeps_its_floor_weight():
    layout = _house()
    # Ten minutes in the well-covered room must not outweigh the uncovered one.
    tracks = {"me": _track(_stay(4, 2.5, 0, 600, zone="Left"))}
    _, fl = _floor_report(layout, tracks, now=600, exclude=[])
    assert fl["picks"][0]["zone"] == "Right"


def test_every_height_counts_toward_a_pick():
    zones = [_zone("Left", 0, 0, 8, 5), _zone("Mid", 8, 0, 16, 5), _zone("Right", 16, 0, 24, 5)]
    recs = [_rx("a", 1, 1), _rx("b", 7, 4), _rx("c", 12, 2.5), _rx("d", 23, 1), _rx("e", 17, 4)]
    layout = _house(receivers=recs, zones=zones, tracker_heights={"ankle": 0.1, "phone": 1.5})
    tracks = {"ankle": _track(_stay(20, 2.5, 0, 20 * 3600, zone="Right")),
              "phone": _track(_stay(4, 2.5, 0, 3600, zone="Left"))}
    _, fl = _floor_report(layout, tracks, now=20 * 3600, exclude=[])
    assert {h["h"] for h in fl["heights"]} == {0.1, 1.5}
    assert fl["picks"][0]["zone"] == "Right"   # where the (lower) ankle tag lives


def _visits(seq, now_pad=30.0):
    """zone_visits over one tracker visiting (zone, seconds, gap) in turn."""
    pts, t = [], 0.0
    for zone, secs, gap in seq:
        for i in range(max(1, int(secs // 30))):
            pts.append((t, 1.0, 1.0, gap if i == 0 else 0, zone))
            t += 30.0
    return P.zone_visits({"t": _track(pts)}, "Home", pts[-1][0] + now_pad, 30.0)


def test_a_short_visit_needs_a_zone_on_both_sides():
    dwell, visits, flaps, bounces = _visits([
        ("B", 30, 0),     # first: nothing before it, so not a short visit
        ("A", 600, 0),
        ("B", 30, 0),     # A -> B -> A: short visit and a bounce
        ("A", 600, 0),
        ("C", 30, 0),     # A -> C -> B: short visit, not a bounce
        ("B", 600, 0),
        ("C", 30, 0),     # last: nothing after it
    ])
    assert visits == {"A": 2, "B": 3, "C": 2}
    assert flaps == {"B": 1, "C": 1}
    assert bounces == {("A", "B"): 1}


@pytest.mark.parametrize("seq", [
    [("A", 600, 0), ("B", 30, history.GAP_DROPOUT), ("A", 600, 0)],   # silence before
    [("A", 600, 0), ("B", 30, 0), ("A", 600, history.GAP_DROPOUT)],   # silence after
    [("A", 600, 0), ("", 30, 0), ("B", 30, 0), ("A", 600, 0)],         # unknown before
    [("A", 600, 0), ("B", 30, 0), ("", 30, 0), ("A", 600, 0)],         # unknown after
], ids=["dropout-before", "dropout-after", "unknown-before", "unknown-after"])
def test_a_silence_or_an_unknown_zone_is_not_a_jump(seq):
    dwell, visits, flaps, bounces = _visits(seq)
    assert not flaps and not bounces
    assert "" not in visits and "" not in dwell


def test_zone_visits_only_count_the_chosen_trackers():
    tracks = {"me": _track(_stay(1, 1, 0, 600, zone="A")),
              "robot": _track(_stay(1, 1, 0, 600, zone="B"))}
    dwell, visits, _, _ = P.zone_visits(tracks, "Home", 600, 30.0, entities={"me"})
    assert visits == {"A": 1} and set(dwell) == {"A"}


def _cells(layout):
    fl = layout["floor"][0]
    recs = P._floor_receivers(fl)
    zones, no_go = P._floor_zones(fl)
    x0, y0, step, xs, ys = P._grid(zones, recs, SCALE)
    gx, gy = [a.ravel() for a in np.meshgrid(xs, ys)]
    zone_of = np.full(gx.shape, -1)
    for zi, z in enumerate(zones):
        inside = P.shapely.contains_xy(z["poly"], gx * SCALE, gy * SCALE)
        zone_of[(zone_of < 0) & inside] = zi
    for poly in no_go:
        zone_of[P.shapely.contains_xy(poly, gx * SCALE, gy * SCALE)] = -1

    def dwell(tracks, now):
        return P._cell_dwell(tracks, "Home", list(tracks), x0, y0, step, len(xs), len(ys),
                             now, 30.0, zone_of >= 0)
    return gx, gy, zone_of, dwell


def test_time_by_the_edge_of_the_map_keeps_its_weight():
    # Three rooms in a row, receivers in the middle one; a bed against the
    # outer wall of each end room. Left starts at the map's edge (no margin).
    recs = [_rx("a", 9, 1), _rx("b", 15, 1), _rx("c", 9, 4), _rx("d", 15, 4)]
    zones = [_zone("Left", 0, 0, 8, 5), _zone("Mid", 8, 0, 16, 5), _zone("Right", 16, 0, 24, 5)]
    layout = _house(receivers=recs, zones=zones)
    gx, gy, _, dwell = _cells(layout)

    def beds(a, b):
        return {"A": _track(_stay(0.3, 2.5, 0, a, zone="Left")),
                "B": _track(_stay(23.7, 2.5, 0, b, zone="Right"))}

    w = dwell(beds(3600, 3600), 10_000)
    assert w[gx < 8].sum() == pytest.approx(3600) and w[gx > 16].sum() == pytest.approx(3600)
    corner = dwell({"A": _track(_stay(0.1, 0.1, 0, 3600, zone="Left"))}, 10_000)
    assert corner.sum() == pytest.approx(3600)
    # So the room with more time wins, even with its bed by the map's edge.
    _, fl = _floor_report(layout, beds(int(1.3 * 3600), 3600), now=10_000)
    assert fl["picks"][0]["zone"] == "Left"


def test_time_beside_a_no_go_area_stays_out_of_it():
    layout = _house(zones=[_zone("Left", 0, 0, 8, 5), _zone("Pit", 5, 0, 8, 5, no_go=True)])
    gx, _, zone_of, dwell = _cells(layout)
    w = dwell({"me": _track(_stay(4.7, 2.5, 0, 3600, zone="Left"))}, 3600)
    assert w.sum() == pytest.approx(3600)
    assert w[zone_of < 0].sum() == 0 and w[gx > 5].sum() == 0


def test_time_far_from_every_zone_is_left_out():
    # A receiver out in the garden stretches the grid; time spent out there,
    # 3 m from the nearest zone, is not about any room.
    layout = _house(receivers=[_rx("rx_a", 1, 1), _rx("rx_b", 7, 1), _rx("rx_c", 1, 4),
                               _rx("shed", 24, 2.5)])
    gx, _, _, dwell = _cells(layout)
    assert dwell({"me": _track(_stay(19, 2.5, 0, 3600))}, 3600).sum() == 0
    # Just outside a wall still counts, for the room it is next to.
    w = dwell({"me": _track(_stay(16.4, 2.5, 0, 3600))}, 3600)
    assert w.sum() == pytest.approx(3600) and w[gx > 16].sum() == 0
