"""Unit tests for the positioning eval harness scorer (tools/bps_eval.py).

The scorer is pure Python (stdlib only) and is what every later
precision/jumpiness change will be judged against, so its metrics must be
correct on known synthetic input. The HTTP `record` path is not exercised here
(it needs a live HA); these cover the scoring maths.
"""
import json
import math
import sys
from pathlib import Path

# tools/ is not a package; put it on the path so `import bps_eval` resolves.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import bps_eval as ev  # noqa: E402


SCALE = 40.0  # px per metre, matches the positioning tests' convention


def _write(tmp_path, samples, scales=None):
    p = tmp_path / "rec.jsonl"
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "header", "started": 0.0,
                             "scales": scales if scales is not None else {"F": SCALE}}) + "\n")
        for s in samples:
            fh.write(json.dumps(s) + "\n")
    return str(p)


def _sample(t, x, y, raw=None, floor="F", zone="living"):
    return {"ent": "beacon", "updated": float(t), "cords": [x, y],
            "raw": list(raw) if raw else [x, y], "floor": floor, "zone": zone,
            "rms_m": 0.5, "conf": 0.8}


# --- percentile ------------------------------------------------------------
def test_percentile_interpolates():
    assert ev.percentile([0, 10], 50) == 5.0
    assert ev.percentile([0, 10, 20, 30, 40], 95) == 38.0
    assert ev.percentile([7], 95) == 7
    assert math.isnan(ev.percentile([], 50))


# --- stationary scatter (CEP) ----------------------------------------------
def test_stationary_cep_in_metres():
    # Four points 40 px (= 1 m) from a centroid at (100, 100): CEP is 1 m.
    pts = [(140, 100), (60, 100), (100, 140), (100, 60)]
    samples = [_sample(i, x, y) for i, (x, y) in enumerate(pts)]
    m = ev.score_entity(samples, {"F": SCALE})
    assert m["published"]["units"] == "m"
    assert abs(m["published"]["cep50"] - 1.0) < 1e-6
    assert abs(m["published"]["cep95"] - 1.0) < 1e-6


def test_bias_uses_truth_and_scale():
    # Centroid sits 80 px (= 2 m) from the declared truth.
    pts = [(180, 100), (180, 100)]
    samples = [_sample(i, x, y) for i, (x, y) in enumerate(pts)]
    m = ev.score_entity(samples, {"F": SCALE}, truth=(100.0, 100.0))
    assert abs(m["published"]["bias"] - 2.0) < 1e-6


def test_pixel_units_when_scale_unknown():
    # No scale for the sampled floor -> report in pixels, never divide by a guess.
    samples = [_sample(0, 100, 100), _sample(1, 140, 100)]
    m = ev.score_entity(samples, {})   # empty scale map
    assert m["published"]["units"] == "px"
    assert abs(m["published"]["step_median"] - 40.0) < 1e-6  # raw pixels, not /40


# --- jumpiness (step length) -----------------------------------------------
def test_step_length_and_cross_floor_skip():
    # Steps of 1 m, 1 m, then a floor change (must NOT count as a planar step).
    samples = [
        _sample(0, 100, 100),
        _sample(1, 140, 100),            # +1 m
        _sample(2, 180, 100),            # +1 m
        _sample(3, 500, 500, floor="G"),  # floor change: skipped
    ]
    m = ev.score_entity(samples, {"F": SCALE, "G": SCALE})
    assert abs(m["published"]["step_median"] - 1.0) < 1e-6
    assert abs(m["published"]["step_max"] - 1.0) < 1e-6   # the huge jump was skipped
    assert m["floor_flaps"] == 1


def test_raw_vs_published_are_scored_separately():
    # Published is pinned (filter did its job); raw is noisy. Both reported.
    samples = [
        _sample(0, 100, 100, raw=(100, 100)),
        _sample(1, 100, 100, raw=(140, 100)),
        _sample(2, 100, 100, raw=(60, 100)),
    ]
    m = ev.score_entity(samples, {"F": SCALE})
    assert m["published"]["step_p95"] == 0.0        # published never moved
    assert m["raw"]["step_p95"] > 0.0               # raw jumped around


# --- flap counts -----------------------------------------------------------
def test_zone_flap_count():
    samples = [
        _sample(0, 100, 100, zone="a"),
        _sample(1, 100, 100, zone="a"),
        _sample(2, 100, 100, zone="b"),   # flap
        _sample(3, 100, 100, zone="a"),   # flap
    ]
    m = ev.score_entity(samples, {"F": SCALE})
    assert m["zone_flaps"] == 2
    assert m["floor_flaps"] == 0


# --- walk cross-track ------------------------------------------------------
def test_crosstrack_against_polyline():
    # A straight path along y=100; samples sit 40 px (= 1 m) off it.
    waypoints = [(0.0, 100.0), (400.0, 100.0)]
    samples = [_sample(0, 100, 140), _sample(1, 200, 60)]  # ±1 m off the line
    m = ev.score_entity(samples, {"F": SCALE}, waypoints=waypoints)
    assert abs(m["published"]["crosstrack_rms"] - 1.0) < 1e-6
    assert abs(m["published"]["crosstrack_p95"] - 1.0) < 1e-2


# --- end to end via a file -------------------------------------------------
def test_load_and_score_roundtrip(tmp_path):
    path = _write(tmp_path, [_sample(0, 100, 100), _sample(1, 140, 100)])
    result = ev.score_recording(path)
    assert set(result) == {"beacon"}
    assert result["beacon"]["n"] == 2
    assert result["beacon"]["scale_px_per_m"] == SCALE


def test_samples_are_sorted_by_updated(tmp_path):
    # Out-of-order arrival must not inflate step length.
    path = _write(tmp_path, [_sample(2, 180, 100), _sample(0, 100, 100), _sample(1, 140, 100)])
    m = ev.score_recording(path)["beacon"]
    assert abs(m["published"]["step_max"] - 1.0) < 1e-6  # 1 m steps, not the 2 m out-of-order gap


# --- resilience to non-pristine recordings ---------------------------------
def test_truncated_final_line_is_skipped(tmp_path):
    # A recording killed mid-flush (the recorder appends line by line) leaves a
    # partial trailing line; it must be skipped, not abort the whole score.
    path = tmp_path / "rec.jsonl"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "header", "scales": {"F": SCALE}}) + "\n")
        fh.write(json.dumps(_sample(0, 100, 100)) + "\n")
        fh.write('{"ent":"beacon","updated":1.0,"cords":[140,10')  # truncated
    result = ev.score_recording(str(path))
    assert result["beacon"]["n"] == 1  # the good sample survives


def test_row_missing_ent_is_skipped(tmp_path):
    path = tmp_path / "rec.jsonl"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "header", "scales": {"F": SCALE}}) + "\n")
        fh.write(json.dumps({"updated": 0.0, "cords": [1, 2]}) + "\n")  # no 'ent'
        fh.write(json.dumps(_sample(1, 100, 100)) + "\n")
    result = ev.score_recording(str(path))
    assert set(result) == {"beacon"} and result["beacon"]["n"] == 1


def test_null_updated_does_not_crash_sort(tmp_path):
    # Mixed present/null `updated` must sort deterministically, not raise
    # TypeError comparing None to float.
    s_null = _sample(0, 100, 100)
    s_null["updated"] = None
    path = _write(tmp_path, [s_null, _sample(1, 140, 100)])
    m = ev.score_recording(path)["beacon"]
    assert m["n"] == 2
    assert isinstance(m["duration_s"], (int, float))


# --- selftest stats --------------------------------------------------------
def test_selftest_stats_basic():
    data = {
        "counts": {"placed": 3, "solved": 2, "unsolved": 1},
        "receivers": [
            {"entity": "a", "floor": "F", "error_m": 1.0},
            {"entity": "b", "floor": "F", "error_m": 3.0},
        ],
        "unsolved": [{"entity": "c", "floor": "F"}],
    }
    s = ev.selftest_stats(data)
    assert s["placed"] == 3 and s["solved"] == 2 and s["unsolved"] == 1
    assert abs(s["cep50"] - 2.0) < 1e-9      # median of [1, 3]
    assert abs(s["mean"] - 2.0) < 1e-9 and abs(s["max"] - 3.0) < 1e-9
    assert s["worst"]["entity"] == "b"
    assert s["per_floor"]["F"]["solved"] == 2


def test_selftest_stats_empty_has_no_cep():
    s = ev.selftest_stats({"counts": {"placed": 5, "solved": 0, "unsolved": 5},
                          "receivers": [], "unsolved": []})
    assert s["solved"] == 0 and "cep50" not in s


# =========================================================================== #
# Robot-vacuum ground truth (register / mark / score --stops)
# =========================================================================== #
import cmath  # noqa: E402
import types  # noqa: E402

import pytest  # noqa: E402

FLOOR_SCALE = 80.0  # px per metre on the fake floor


def _true_reg(rot_deg=30.0, px_per_m=FLOOR_SCALE, shift=(400.0, 900.0), flip=True):
    a = (px_per_m / 1000.0) * cmath.exp(1j * math.radians(rot_deg))
    return {"a": [a.real, a.imag], "b": list(shift), "flip": flip}


def _rooms_and_zones(reg, names=("Kitchen", "Salon", "Bedroom", "Bathroom", "Hallway")):
    """Robot room boxes (mm) and the BPS zones they map onto through `reg`
    (square rooms, so box centre = centroid on both sides)."""
    rooms, zones = {}, []
    centres = [(20000, 21000), (26000, 21500), (23000, 25500), (28500, 26000), (20500, 26500)]
    for i, (name, (cx, cy)) in enumerate(zip(names, centres)):
        rooms[str(i + 1)] = {"x0": cx - 1500, "y0": cy - 1200, "x1": cx + 1500, "y1": cy + 1200,
                             "number": i + 1, "name": name}
        corners = [(cx - 1500, cy - 1200), (cx + 1500, cy - 1200), (cx + 1500, cy + 1200), (cx - 1500, cy + 1200)]
        pts = [ev.apply_registration(reg, c) for c in corners]
        zones.append({"name": name, "cords": pts, "poly": True, "no_go": False})
    return rooms, zones


# --- registration ------------------------------------------------------------
def test_similarity_fit_recovers_a_known_registration():
    reg = _true_reg(rot_deg=-2.0)
    rooms, zones = _rooms_and_zones(reg)
    pairs, unmatched, unmatched_zones = ev.match_rooms(rooms, zones, zone_point="centroid")
    assert len(pairs) == 5 and not unmatched and not unmatched_zones
    rep = ev.registration_report(pairs, FLOOR_SCALE)
    assert rep["rms_m"] < 1e-6
    assert abs(rep["rotation_deg"] - (-2.0)) < 1e-6
    assert abs(rep["px_per_m"] - FLOOR_SCALE) < 1e-6
    assert ev.registration_problems(rep, ev.registration_report(pairs, FLOOR_SCALE, flip=False)) == []
    # And it maps an arbitrary robot point where the true registration does.
    got = ev.apply_registration(rep, (24321.0, 22222.0))
    want = ev.apply_registration(reg, (24321.0, 22222.0))
    assert math.hypot(got[0] - want[0], got[1] - want[1]) < 1e-6


def test_a_swapped_room_name_is_caught_by_leave_one_out():
    reg = _true_reg()
    rooms, zones = _rooms_and_zones(reg)
    rooms["1"]["name"], rooms["2"]["name"] = rooms["2"]["name"], rooms["1"]["name"]
    pairs, _, _ = ev.match_rooms(rooms, zones)
    rep = ev.registration_report(pairs, FLOOR_SCALE)
    problems = ev.registration_problems(rep)
    assert any("wrong room match" in p for p in problems), problems


def test_a_mirrored_floor_plan_is_flagged():
    # The floor plan was drawn mirrored: the true map has no y-flip.
    reg = _true_reg(flip=False)
    rooms, zones = _rooms_and_zones(reg)
    pairs, _, _ = ev.match_rooms(rooms, zones)
    rep = ev.registration_report(pairs, FLOOR_SCALE, flip=True)
    mirrored = ev.registration_report(pairs, FLOOR_SCALE, flip=False)
    assert any("MIRRORED" in p for p in ev.registration_problems(rep, mirrored))


def test_a_wrong_floor_scale_is_flagged_and_can_be_held():
    reg = _true_reg(px_per_m=FLOOR_SCALE * 1.25)   # the floor's scale is 25% off
    rooms, zones = _rooms_and_zones(reg)
    pairs, _, _ = ev.match_rooms(rooms, zones)
    rep = ev.registration_report(pairs, FLOOR_SCALE)
    assert any("scale" in p for p in ev.registration_problems(rep))
    held = ev.registration_report(pairs, FLOOR_SCALE, scale=FLOOR_SCALE / 1000.0)
    assert abs(held["px_per_m"] - FLOOR_SCALE) < 1e-9
    assert not any("scale" in p for p in ev.registration_problems(held, fixed_scale=True))


def test_too_few_rooms_cannot_be_checked():
    reg = _true_reg()
    rooms, zones = _rooms_and_zones(reg, names=("Kitchen", "Salon"))
    pairs, _, _ = ev.match_rooms(rooms, zones)
    assert any("3 or more" in p for p in ev.registration_problems(ev.registration_report(pairs, FLOOR_SCALE)))
    assert ev.registration_problems(None)  # nothing to fit at all


def test_room_matching_ignores_case_and_punctuation_and_takes_aliases():
    reg = _true_reg()
    rooms, zones = _rooms_and_zones(reg)
    rooms["1"]["name"] = "KITCHEN!"
    rooms["2"]["name"] = "Living room"          # the BPS zone is "Salon"
    zones.append({"name": "Pit", "cords": zones[0]["cords"], "poly": True, "no_go": True})
    rooms["9"] = {"x0": 0, "y0": 0, "x1": 1, "y1": 1, "name": "Pit"}
    pairs, unmatched, unmatched_zones = ev.match_rooms(rooms, zones, aliases={"Living room": "Salon"})
    assert {p["name"] for p in pairs} == {"Kitchen", "Salon", "Bedroom", "Bathroom", "Hallway"}
    assert unmatched == ["Pit"], "a no-go zone is never a match"
    assert unmatched_zones == []


def test_rooms_attribute_shapes():
    assert ev.robot_rooms({"16": {"x0": 1, "y0": 2, "x1": 3, "y1": 4, "name": "A"}}) == \
        [{"name": "A", "box": (1.0, 2.0, 3.0, 4.0)}]
    assert ev.robot_rooms([{"x0": 1, "y0": 2, "x1": 3, "y1": 4, "name": "A"},
                           {"x0": 1, "y0": 2, "x1": 3, "y1": 4},            # unnamed
                           {"x0": "?", "y0": 2, "x1": 3, "y1": 4, "name": "B"}]) == \
        [{"name": "A", "box": (1.0, 2.0, 3.0, 4.0)}]


# --- zones: the room BPS would report ------------------------------------------
def _square(name, x0, y0, x1, y1, **kw):
    return {"name": name, "cords": [(x0, y0), (x1, y0), (x1, y1), (x0, y1)], "poly": True, **kw}


def test_zone_lookup_follows_bps_rules():
    # The no-go zone is listed FIRST, so skipping it is what makes "A" win.
    zones = [_square("Hole", 40, 40, 60, 60, no_go=True),
             _square("A", 0, 0, 100, 100), _square("B", 110, 0, 210, 100)]
    assert ev.zone_for_point(zones, (50, 20)) == "A"
    assert ev.zone_for_point(zones, (100, 50)) == "A", "the boundary counts"
    assert ev.zone_for_point(zones, (107, 50)) == "B", "in both 5% buffers: nearest edge wins"
    assert ev.zone_for_point(zones, (500, 500)) == "unknown"
    assert ev.zone_for_point(zones, (50, 50)) == "A", "no-go zones are never reported"


def test_legacy_rectangles_are_reordered_like_bps():
    # Four corners in scan order (a bow-tie if joined as listed); BPS sorts
    # them around the centre, so the point must still be inside.
    legacy = {"name": "Old", "cords": [(0, 0), (100, 0), (0, 100), (100, 100)], "poly": False}
    assert ev.zone_for_point([legacy], (50, 80)) == "Old"
    assert ev.polygon_centroid(ev.zone_points(legacy)) == pytest.approx((50.0, 50.0))


# --- stops ---------------------------------------------------------------------
def test_a_robot_that_moved_is_not_a_stop():
    truth, moved, ok = ev.stop_from_reads((1000, 1000), (1000, 1100))
    assert ok and abs(moved - 0.1) < 1e-9 and truth == (1000.0, 1050.0)
    assert not ev.stop_from_reads((1000, 1000), (1000, 1200))[2]


def test_clock_offset_from_the_date_header():
    # Server says 12:00:10 (true time somewhere in .0-.999, so .5 is the centre);
    # the request went out at local 12:00:00 and came back 1 s later.
    import email.utils as eu
    sent = 1_700_000_000.0
    date = eu.formatdate(sent + 10.0, usegmt=True)
    assert ev.clock_offset_from_date(date, sent, sent + 1.0) == pytest.approx(10.0)


def _floor_info():
    return {"scale": FLOOR_SCALE,
            "zones": [_square("Kitchen", 0, 0, 400, 400), _square("Salon", 400, 0, 800, 400)],
            "receivers": {"probe_a": {"x": 0.0, "y": 0.0, "height": 2.1, "correction": 1.25},
                          "probe_b": {"x": 800.0, "y": 0.0, "height": None, "correction": 1.0}}}


def _stop(label="1", t0=1000.0, t1=1120.0, truth=(240.0, 320.0), tracker="tag", floor="F", **kw):
    return {"type": "stop", "label": label, "tracker": tracker, "floor": floor,
            "truth_px": list(truth), "height_m": 0.1, "t0": t0, "t1": t1, "valid": True, **kw}


def _fix(t, x, y, floor="F", zone="Kitchen", raw=None):
    return {"ent": "tag", "updated": float(t), "cords": [x, y], "raw": list(raw or (x, y)),
            "floor": floor, "zone": zone}


def test_a_stop_scores_only_after_the_settle_time():
    # Before the settle the tracker is still arriving (far away); after it,
    # it sits 1 m (80 px) from the truth.
    fixes = [_fix(1000 + i, 1000, 1000, zone="Salon") for i in range(0, 30)] + \
            [_fix(1030 + i, 320, 320) for i in range(0, 90)]
    res = ev.score_stop(_stop(), fixes, [], _floor_info(), settle_s=30.0)
    assert res["n"] == 90
    assert res["error"] == pytest.approx(1.0)
    assert res["zone_truth"] == "Kitchen" and res["zone_ok"] is True


def test_fixes_on_another_floor_are_counted_not_scored():
    fixes = [_fix(1040 + i, 240, 320) for i in range(10)] + \
            [_fix(1060 + i, 240, 320, floor="Upstairs") for i in range(5)]
    res = ev.score_stop(_stop(), fixes, [], _floor_info())
    assert res["n"] == 10 and res["wrong_floor"] == 5 and res["error"] == pytest.approx(0.0)


def test_receiver_readings_are_compared_with_the_true_distance():
    stop = _stop(truth=(240.0, 320.0))           # 3 m, 4 m from probe_a -> 5 m flat
    rows = [{"ent": "tag", "receiver": "probe_a", "t": 1040.0 + i, "value": 10.0} for i in range(5)]
    rows += [{"ent": "tag", "receiver": "probe_b", "t": 1040.0 + i, "value": 8.0} for i in range(5)]
    rows += [{"ent": "tag", "receiver": "probe_a", "t": 1010.0, "value": 99.0}]   # before settle
    res = ev.score_stop(stop, [_fix(1050, 240, 320)], rows, _floor_info(), tracker_factor=0.9)
    a = res["receivers"]["probe_a"]
    assert a["height_known"] and a["true_m"] == pytest.approx(math.hypot(5.0, 2.0))
    assert a["ratio"] == pytest.approx(10.0 / math.hypot(5.0, 2.0))
    # What BPS solves with: the reading x the receiver's correction x the tracker's trim.
    assert a["applied_ratio"] == pytest.approx(10.0 * 1.25 * 0.9 / math.hypot(5.0, 2.0))
    b = res["receivers"]["probe_b"]
    assert not b["height_known"], "no mount height: the truth is only horizontal"
    assert b["true_m"] == pytest.approx(math.hypot(7.0, 4.0))


def test_stop_summary_and_skips():
    stops = [_stop("1"), _stop("2", t0=2000, t1=2100, truth=(600, 200)),
             _stop("3", valid=False, reason="robot moved"), _stop("4", t0=5000, t1=5100)]
    fixes = {"tag": [_fix(1050 + i, 320, 320) for i in range(10)] +
                    [_fix(2050 + i, 200, 200, zone="Kitchen") for i in range(10)]}
    rows = {"tag": [{"ent": "tag", "receiver": "probe_a", "t": 1050.0 + i, "value": 6.0} for i in range(4)]}
    header = {"layout": {"floors": {"F": _floor_info()}}}
    out = ev.score_stops(stops, header, fixes, rows)
    assert [s["label"] for s in out["stops"]] == ["1", "2"]
    assert dict(out["skipped"]) == {"3": "robot moved", "4": "no fixes after the settle time"}
    unknown = ev.score_stops([_stop("9", tracker="typo")], header, fixes, rows)
    assert "has no fixes in this recording" in unknown["skipped"][0][1]
    s = out["summary"]["tag"]
    assert s["stops"] == 2 and s["zone_ok"] == 1 and s["zone_n"] == 2
    assert s["ratios"]["probe_a"]["stops"] == 1
    assert s["ratios"]["probe_a"]["db"] == pytest.approx(30 * math.log10(s["ratios"]["probe_a"]["ratio"]))


def test_paired_comparison_is_by_label_and_deterministic():
    def run(errors, zone):
        return {"stops": [{"label": str(i), "tracker": "tag", "error": e, "zone_ok": z,
                           "floor_ok": True, "truth_px": [0, 0], "scale": 80.0}
                          for i, (e, z) in enumerate(zip(errors, zone))]}
    after = run([1.0, 1.2, 0.8, 1.1, 0.9, 1.0], [True, True, True, False, True, True])
    before = run([2.0, 2.1, 1.9, 2.2, 1.8, 2.0], [False, True, True, True, True, True])
    cmp = ev.paired_compare(after, before)
    assert cmp["pairs"] == 6 and cmp["median_change"] == pytest.approx(-1.0)
    assert cmp["ci95"][1] < 0, "every stop improved: the interval is all below 0"
    assert cmp["zone_better"] == 1 and cmp["zone_worse"] == 1
    assert ev.paired_compare(after, before) == cmp


# --- recordings: new row types must not disturb the old scorer -------------------
def test_sensor_and_footer_rows_are_not_fixes(tmp_path):
    p = tmp_path / "rec.jsonl"
    rows = [{"type": "header", "scales": {"F": SCALE}},
            _sample(1, 100, 100), _sample(2, 100, 100),
            {"type": "sensor", "ent": "beacon", "receiver": "r", "t": 1.5, "value": 3.0},
            {"type": "footer", "corrections_hash": "x"}]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    header, by_ent = ev.load_recording(str(p))
    assert len(by_ent["beacon"]) == 2
    _h, fixes, sensors, footer = ev.load_recording_full(str(p))
    assert len(sensors["beacon"]) == 1 and footer["corrections_hash"] == "x"


def test_layout_snapshot_and_corrections_hash():
    layout = {"floor": [{"name": "F", "scale": 80, "zones": [{"entity_id": "Z", "cords": [
                  {"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}], "poly": True}],
              "receivers": [{"entity_id": "r1", "cords": {"x": 1, "y": 2}, "correction": 1.2},
                            {"entity_id": "bad"}]}],
              "auto_calibration": True, "tracker_heights": {"tag": 0.1}}
    snap = ev.layout_snapshot(layout)
    assert snap["floors"]["F"]["receivers"] == {"r1": {"x": 1.0, "y": 2.0, "height": None, "correction": 1.2}}
    assert snap["auto_calibration"] is True
    h = ev.corrections_hash(snap)
    layout["floor"][0]["zones"][0]["entity_id"] = "Renamed"
    assert ev.corrections_hash(ev.layout_snapshot(layout)) == h, "zones are not calibration"
    layout["floor"][0]["receivers"][0]["correction"] = 1.3
    assert ev.corrections_hash(ev.layout_snapshot(layout)) != h


def test_parse_layout_accepts_every_source():
    inner = {"floor": [{"name": "F"}]}
    assert ev.parse_layout({"coordinates": json.dumps(inner)}) == inner      # read_text
    assert ev.parse_layout({"coordinates": ""}) == {}                         # fresh install
    assert ev.parse_layout({"version": 1, "data": inner}) == inner            # .storage/bps


def test_distance_sensor_discovery():
    states = [{"entity_id": "sensor.tag_distance_to_probe_a"},
              {"entity_id": "sensor.phone_distance_to_probe_a"},
              {"entity_id": "sensor.tag_battery"}, {"entity_id": "light.x"}]
    assert ev._distance_sensor_ids(states, {"tag"}) == {"sensor.tag_distance_to_probe_a": ("tag", "probe_a")}


# --- end to end with fakes -------------------------------------------------------
def test_robot_position_reads_the_service_response(monkeypatch):
    calls = []

    def fake_request(method, url, token, body=None, timeout=10):
        calls.append((method, url, body))
        return {"changed_states": [], "service_response": {"vacuum.q": {"x": 25605, "y": 26027}}}, {}
    monkeypatch.setattr(ev, "_request", fake_request)
    assert ev._robot_position("http://ha", "t", "vacuum.q") == (25605.0, 26027.0)
    assert calls == [("POST", "http://ha/api/services/roborock/get_vacuum_current_position"
                              "?return_response", {"entity_id": "vacuum.q"})]
    monkeypatch.setattr(ev, "_request", lambda *a, **k: ({"service_response": {}}, {}))
    with pytest.raises(RuntimeError):
        ev._robot_position("http://ha", "t", "vacuum.q")


def _mark(answers, reads, opts=None, floor_info=None):
    reg = {"a": [FLOOR_SCALE / 1000.0, 0.0], "b": [0.0, 0.0], "flip": False}
    script = iter(answers)
    positions = iter(reads or [])
    clock = iter(range(1000, 100000, 60))
    out = []

    def read_robot():
        p = next(positions)
        if isinstance(p, Exception):
            raise p
        return p
    o = types.SimpleNamespace(tracker="tag", height=None, then=None, then_height=1.0, settle=30.0)
    for k, v in (opts or {}).items():
        setattr(o, k, v)
    ev.mark_session(o, "F", floor_info or _floor_info(), reg,
                    read_robot if reads is not None else None,
                    lambda: float(next(clock)), lambda _p: next(script), out.append, say=lambda *_: None)
    return out


def test_mark_keeps_a_parked_stop_and_drops_a_moved_one():
    out = _mark(["", "", "", "", "q"], [(1000, 2000), (1000, 2050), (1000, 2000), (1000, 2500)])
    assert [s["valid"] for s in out] == [True, False]
    assert out[0]["truth_px"] == pytest.approx([80.0, 162.0]) and out[0]["height_m"] == 0.1
    assert out[0]["t1"] > out[0]["t0"] and "moved" in out[1]["reason"]


def test_mark_survives_a_failed_read():
    out = _mark(["", "", "q"], [(1000, 2000), RuntimeError("cloud down")])
    assert len(out) == 1 and out[0]["valid"] is False


def test_mark_then_a_phone_over_the_robot():
    out = _mark(["kitchen", "", "", "", "q"], [(1000, 2000), (1000, 2000), (1000, 2000)],
                opts={"then": "phone"})
    assert [(s["tracker"], s["source"], s["height_m"]) for s in out] == \
        [("tag", "robot", 0.1), ("phone", "over-robot", 1.0)]
    assert out[1]["truth_px"] == out[0]["truth_px"] and out[1]["label"] == "kitchen"


def test_mark_by_hand_under_a_receiver():
    out = _mark(["", "probe_a", "", "", "q"], None)
    assert out[0]["truth_px"] == [0.0, 0.0] and out[0]["source"] == "receiver"
    assert out[0]["height_m"] == 1.0


def test_score_refuses_runs_under_different_corrections(tmp_path, capsys):
    def write(name, h):
        info = _floor_info()
        info["receivers"]["probe_a"]["correction"] = 1.0 if h == "aaa" else 1.4
        rec = tmp_path / f"{name}.jsonl"
        rec.write_text("\n".join(json.dumps(r) for r in [
            {"type": "header", "layout": {"floors": {"F": info}}, "corrections_hash": h},
            _fix(1050, 240, 320)]) + "\n", encoding="utf-8")
        stops = tmp_path / f"{name}.stops.jsonl"
        stops.write_text(json.dumps(_stop()) + "\n", encoding="utf-8")
        return str(rec), str(stops)
    a, a_stops = write("a", "aaa")
    b, b_stops = write("b", "bbb")
    argv = ["score", a, "--stops", a_stops, "--baseline", b, "--baseline-stops", b_stops]
    assert ev.main(argv) == 2
    assert "probe_a" in capsys.readouterr().err, "the refusal names what differs"
    assert ev.main(argv + ["--ab"]) == 0
    assert "against" in capsys.readouterr().out


def test_record_writes_layout_sensors_and_footer(tmp_path, monkeypatch):
    layout = {"floor": [{"name": "F", "scale": 80, "zones": [],
                         "receivers": [{"entity_id": "probe_a", "cords": {"x": 1, "y": 1}, "correction": 1.1}]}]}

    def fake_get(url, token, timeout=10):
        if url.endswith("/api/bps/read_text"):
            return {"coordinates": json.dumps(layout)}
        if url.endswith("/api/bps/cords"):
            return [{"ent": "tag", "updated": 5.0, "cords": [1, 2], "raw": [1, 2], "floor": "F"}]
        if url.endswith("/api/states"):
            return [{"entity_id": "sensor.tag_distance_to_probe_a"}]
        if url.endswith("/api/states/sensor.tag_distance_to_probe_a"):
            return {"state": "10", "attributes": {"unit_of_measurement": "ft"}}
        raise AssertionError(url)
    monkeypatch.setattr(ev, "_get", fake_get)
    monkeypatch.setattr(ev, "_ha_clock_offset", lambda base, token: 0.0)
    out = tmp_path / "rec.jsonl"
    assert ev.main(["record", "--url", "http://ha", "--token", "t", "--out", str(out),
                    "--duration", "0.05", "--interval", "0.01", "--sensors", "tag"]) == 0
    header, fixes, sensors, footer = ev.load_recording_full(str(out))
    assert header["layout"]["floors"]["F"]["receivers"]["probe_a"]["correction"] == 1.1
    assert header["sensors"] == ["sensor.tag_distance_to_probe_a"]
    assert sensors["tag"][0]["receiver"] == "probe_a"
    assert sensors["tag"][0]["value"] == pytest.approx(3.048), "feet are logged as metres"
    assert len(fixes["tag"]) == 1, "the same fix polled twice is one fix"
    assert footer["corrections_hash"] == header["corrections_hash"]


def test_register_end_to_end_from_files(tmp_path):
    reg = _true_reg(rot_deg=-2.0)
    rooms, zones = _rooms_and_zones(reg)
    layout = {"floor": [{"name": "Home", "scale": FLOOR_SCALE, "receivers": [], "zones": [
        {"entity_id": z["name"], "poly": True, "cords": [{"x": x, "y": y} for x, y in z["cords"]]}
        for z in zones]}]}
    (tmp_path / "layout.json").write_text(json.dumps({"data": layout}), encoding="utf-8")
    (tmp_path / "rooms.json").write_text(json.dumps({"attributes": {"rooms": rooms}}), encoding="utf-8")
    out = tmp_path / "reg.json"
    assert ev.main(["register", "--layout-file", str(tmp_path / "layout.json"),
                    "--rooms-file", str(tmp_path / "rooms.json"), "--out", str(out)]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["floor"] == "Home" and written["problems"] == []
    # A bad match writes nothing unless forced.
    rooms["1"]["name"], rooms["2"]["name"] = rooms["2"]["name"], rooms["1"]["name"]
    (tmp_path / "rooms.json").write_text(json.dumps(rooms), encoding="utf-8")
    out2 = tmp_path / "reg2.json"
    args = ["register", "--layout-file", str(tmp_path / "layout.json"),
            "--rooms-file", str(tmp_path / "rooms.json"), "--out", str(out2)]
    assert ev.main(args) == 1 and not out2.exists()
    assert ev.main(args + ["--force"]) == 0 and out2.exists()


# --- review regressions ------------------------------------------------------------
def test_a_stop_on_the_wrong_floor_is_a_failure_not_a_skip():
    # Stop 2: every fix after the settle is on the wrong floor; stop 3: all
    # but one. Both are failures, and neither may simply disappear.
    stops = [_stop("1"), _stop("2", t0=2000, t1=2100), _stop("3", t0=3000, t1=3100)]
    fixes = {"tag": [_fix(1050 + i, 240, 320) for i in range(10)] +
                    [_fix(2050 + i, 240, 320, floor="Up") for i in range(10)] +
                    [_fix(3050 + i, 240, 320, floor="Up") for i in range(9)] +
                    [_fix(3060, 241, 320)]}
    out = ev.score_stops(stops, {"layout": {"floors": {"F": _floor_info()}}}, fixes, {})
    assert [s["label"] for s in out["stops"]] == ["1", "2", "3"], "nothing skipped"
    for bad in out["stops"][1:]:
        assert bad["floor_ok"] is False and bad["zone_ok"] is False
    s = out["summary"]["tag"]
    assert s["wrong_floor_stops"] == 2 and s["zone_ok"] == 1 and s["zone_n"] == 3
    assert s["error_median"] == pytest.approx(0.0), "the wrong-floor stop is not averaged in"


def test_a_floor_gone_wrong_counts_against_the_change():
    def run(floor_ok):
        return {"stops": [{"label": "1", "tracker": "tag", "error": 0.1 if floor_ok else None,
                           "zone_ok": floor_ok, "floor_ok": floor_ok,
                           "truth_px": [0, 0], "scale": 80.0}]}
    cmp = ev.paired_compare(run(False), run(True))
    assert cmp["floor_worse"] == 1 and cmp["pairs"] == 0


def test_room_accuracy_skips_truths_it_cannot_judge():
    info = _floor_info()
    outside = ev.score_stop(_stop(truth=(900.0, 900.0)), [_fix(1050, 900, 900)], [], info)
    assert outside["zone_truth"] == "unknown" and outside["zone_ok"] is None
    # 0.25 m (20 px) inside the Kitchen/Salon wall: within the line-up's error.
    edge = ev.score_stop(_stop(truth=(380.0, 200.0)), [_fix(1050, 380, 200)], [], info)
    assert edge["zone_ok"] is None and "edge" in edge["zone_note"]


def test_a_tie_between_rooms_is_not_a_pass():
    fixes = [_fix(1050, 240, 320, zone="Kitchen"), _fix(1051, 240, 320, zone="Salon")]
    assert ev.score_stop(_stop(), fixes, [], _floor_info())["zone_ok"] is False


def test_receivers_near_the_truth_are_not_scored():
    # 0.5 m from probe_b (no mount height, so the truth is flat): the map
    # line-up's own ~0.5 m error would be the whole distance.
    rows = [{"ent": "tag", "receiver": "probe_b", "t": 1050.0 + i, "value": 1.0} for i in range(4)]
    res = ev.score_stop(_stop(truth=(760.0, 0.0)), [_fix(1050, 760, 0)], rows, _floor_info())
    assert res["receivers"]["probe_b"]["ratio"] is None


def test_median_interval_needs_six_pairs():
    assert ev.median_interval([-1.0] * 5) is None
    assert ev.median_interval([-3, -2, -1, -1, -2, -4]) == (-4, -1)
    assert ev.median_interval([-1, 2]) is None, "two stops never give a verdict"


def test_pairs_at_different_spots_are_not_compared():
    a = {"stops": [{"label": "1", "tracker": "tag", "error": 0.5, "zone_ok": True,
                    "floor_ok": True, "truth_px": [0, 0], "scale": 80.0}]}
    b = {"stops": [{"label": "1", "tracker": "tag", "error": 2.5, "zone_ok": True,
                    "floor_ok": True, "truth_px": [400, 0], "scale": 80.0}]}
    cmp = ev.paired_compare(a, b)
    assert cmp["mismatched"] == ["1"] and cmp["pairs"] == 0


def test_a_re_marked_stop_replaces_the_earlier_one():
    stops = [_stop("1", t0=1), _stop("2"), _stop("1", t0=3), _stop("1", valid=False)]
    kept, repeated = ev.dedupe_stops(stops)
    assert [(s["label"], s["t0"]) for s in kept if s["valid"]] == [("2", 1000.0), ("1", 3)]
    assert repeated == [("1", "tag")]


def test_numbering_carries_on_and_a_redo_keeps_its_label():
    assert ev.next_stop_number([{"label": "3"}, {"label": "kitchen"}, {"label": "12"}]) == 13
    assert ev.next_stop_number([]) == 1
    # Stop 5 is thrown out (moved), so the next prompt offers 5 again.
    out = _mark(["", "", "", "", "q"], [(1000, 2000), (1000, 2500), (1000, 2000), (1000, 2000)])
    assert [(s["label"], s["valid"]) for s in out] == [("1", False), ("1", True)]


def test_a_tracker_height_bps_doesnt_know_is_flagged():
    assert ev._height_note("tag", 0.1, {"tag": 0.1}) is None
    assert "0.1 m" in ev._height_note("tag", 0.1, {})
    assert ev._height_note("phone", 1.0, {}) is None


def test_sensor_units_follow_bps():
    assert ev.sensor_metres({"state": "3", "attributes": {"unit_of_measurement": "m"}}) == 3.0
    assert ev.sensor_metres({"state": "10", "attributes": {"unit_of_measurement": "ft"}}) == pytest.approx(3.048)
    assert ev.sensor_metres({"state": "250", "attributes": {"unit_of_measurement": "cm"}}) == pytest.approx(2.5)
    assert ev.sensor_metres({"state": "unavailable"}) is None
    assert ev.sensor_metres(None) is None


def test_ha_error_messages_are_kept(monkeypatch):
    import io
    import urllib.error

    def fail(*a, **k):
        raise urllib.error.HTTPError("http://ha", 400, "Bad Request", {},
                                     io.BytesIO(b'{"message": "Service does not support responses"}'))
    monkeypatch.setattr(ev.urllib.request, "urlopen", fail)
    with pytest.raises(RuntimeError, match="does not support responses"):
        ev._request("POST", "http://ha/api/services/x/y?return_response", "t", {})


def test_calibration_differences_only_for_the_trackers_scored():
    a = {"floors": {"F": {"receivers": {"r": {"correction": 1.0}}}}, "tracker_ref_offsets": {"other": 3}}
    b = {"floors": {"F": {"receivers": {"r": {"correction": 1.0}}}}, "tracker_ref_offsets": {}}
    assert ev.calibration_differences(a, b, {"tag"}) == [], "another tracker's trim is irrelevant"
    assert ev.calibration_differences(a, b, {"other"})
    b["floors"]["F"]["receivers"]["r"]["correction"] = 2.0
    assert "1 receiver correction" in ev.calibration_differences(a, b, {"tag"})[0]


def test_a_failed_end_read_is_not_a_calibration_change(tmp_path):
    rec = tmp_path / "r.jsonl"
    rec.write_text("\n".join(json.dumps(r) for r in [
        {"type": "header", "layout": {"floors": {"F": _floor_info()}}, "corrections_hash": "abc"},
        _fix(1050, 240, 320), {"type": "footer", "corrections_hash": None}]) + "\n", encoding="utf-8")
    stops = tmp_path / "s.jsonl"
    stops.write_text(json.dumps(_stop()) + "\n", encoding="utf-8")
    assert ev._score_stop_file(str(rec), str(stops), 30.0)["changed_mid_run"] is False
