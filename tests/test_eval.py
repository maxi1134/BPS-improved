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
import asyncio  # noqa: E402
import cmath  # noqa: E402
import types  # noqa: E402

import pytest  # noqa: E402

FLOOR_SCALE = 80.0  # px per metre on the fake floor


def _true_reg(rot_deg=30.0, px_per_m=FLOOR_SCALE, shift=(400.0, 900.0), flip=True):
    a = (px_per_m / 1000.0) * cmath.exp(1j * math.radians(rot_deg))
    return {"a": [a.real, a.imag], "b": list(shift), "flip": flip}


ROOM_CENTRES = [(20000, 21000), (26000, 21500), (23000, 25500), (28500, 26000), (20500, 26500)]


def _rooms_and_zones(reg, names=("Kitchen", "Salon", "Bedroom", "Bathroom", "Hallway"),
                     centres=ROOM_CENTRES):
    """Robot room boxes (mm) and the BPS zones they map onto through `reg`
    (square rooms, so box centre = centroid on both sides)."""
    rooms, zones = {}, []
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


# --- holding the rotation and/or the scale ----------------------------------
def _noisy_pairs(reg=None):
    """Five weighted pairs that no similarity fits exactly."""
    reg = reg or _true_reg(rot_deg=-2.0)
    noise = [(6.0, -4.0), (-3.0, 7.0), (5.0, 2.0), (-8.0, -3.0), (1.0, -5.0)]
    weights = [1.0, 1.0, 2.0, 1.0, 4.0]
    out = []
    for i, ((cx, cy), (dx, dy), w) in enumerate(zip(ROOM_CENTRES, noise, weights)):
        x, y = ev.apply_registration(reg, (cx, cy))
        out.append({"name": f"p{i}", "mm": (float(cx), float(cy)), "px": (x + dx, y + dy), "weight": w})
    return out


def _weighted_means(pairs):
    ws = [p["weight"] for p in pairs]
    zm = sum(w * ev._robot_complex(p["mm"], True) for w, p in zip(ws, pairs)) / sum(ws)
    pm = sum(w * complex(*p["px"]) for w, p in zip(ws, pairs)) / sum(ws)
    return zm, pm


def _cost(pairs, a, b):
    return sum(p["weight"] * abs(complex(*p["px"]) - a * ev._robot_complex(p["mm"], True) - b) ** 2
               for p in pairs)


def _floor(reg, centres=ROOM_CENTRES):
    rooms, zones = _rooms_and_zones(reg, centres=centres)
    return {"scale": FLOOR_SCALE, "zones": zones}, rooms


@pytest.mark.parametrize("held_deg", [-1.6, 8.0])
def test_a_held_rotation_is_exact_and_the_rest_is_the_least_squares_fit(held_deg):
    pairs = _noisy_pairs()
    theta = math.radians(held_deg)
    reg = ev.fit_similarity(pairs, rotation=theta)
    a, b = complex(*reg["a"]), complex(*reg["b"])
    assert cmath.phase(a) == pytest.approx(theta, abs=1e-12)
    best = _cost(pairs, a, b)
    # The shift is the weighted least-squares one: weighted residuals sum to nothing.
    resid = sum(p["weight"] * (complex(*p["px"]) - a * ev._robot_complex(p["mm"], True) - b)
                for p in pairs)
    assert abs(resid) < 1e-6
    for db in (0.5, -0.5, 0.5j, -0.5j):
        assert _cost(pairs, a, b + db) > best
    # So is the scale along the held angle: the cost, a parabola in the
    # scale (the shift following it), has its vertex right there.
    zm, pm = _weighted_means(pairs)
    s, turn, h = abs(a), a / abs(a), abs(a) * 0.01

    def cost_at(scale):
        return _cost(pairs, scale * turn, pm - scale * turn * zm)
    lo, mid, hi = cost_at(s - h), cost_at(s), cost_at(s + h)
    vertex = s - h * (hi - lo) / (2.0 * (hi - 2.0 * mid + lo))
    assert vertex == pytest.approx(s, rel=1e-9)
    assert lo > mid < hi
    # Held at the free fit's own angle, it is the free fit.
    free = ev.fit_similarity(pairs)
    assert _cost(pairs, complex(*free["a"]), complex(*free["b"])) < best
    same = ev.fit_similarity(pairs, rotation=cmath.phase(complex(*free["a"])))
    assert same["a"] == pytest.approx(free["a"], rel=1e-12) and same["b"] == pytest.approx(free["b"])


def test_a_held_scale_is_kept_and_not_judged_against_the_floors():
    info, rooms = _floor(_true_reg(rot_deg=-2.0, px_per_m=FLOOR_SCALE * 1.25))
    free = ev.register_floor(info, rooms, floor_name="F", map_entity=None)
    assert any("px/m" in p for p in free["problems"]), "the floor's scale looks 25% off"
    held = ev.register_floor(info, rooms, scale_ratio=1.25, floor_name="F", map_entity=None)
    assert held["scale_ratio"] == pytest.approx(1.25, rel=1e-12)
    assert held["px_per_m"] == pytest.approx(FLOOR_SCALE * 1.25)
    assert held["rotation_deg"] == pytest.approx(-2.0) and held["rms_m"] < 1e-6
    assert held["problems"] == [], "a scale the user holds is not a problem with the floor's"
    assert (held["scale_set"], held["fixed_scale"], held["rotation_set"]) == (True, True, False)
    # A held scale that is wrong still fails the fit's own checks.
    wrong = ev.register_floor(info, rooms, scale_ratio=1.0, floor_name="F", map_entity=None)
    assert any("RMS" in p for p in wrong["problems"]), wrong["problems"]
    # fix_scale is a held 1.0, and a ratio given wins over it.
    fixed = ev.register_floor(info, rooms, fix_scale=True, floor_name="F", map_entity=None)
    assert fixed["a"] == pytest.approx(wrong["a"]) and fixed["scale_set"] is True
    both = ev.register_floor(info, rooms, fix_scale=True, scale_ratio=1.25, floor_name="F",
                             map_entity=None)
    assert both["a"] == pytest.approx(held["a"])


def test_rotation_and_scale_both_held_fit_the_shift_alone():
    pairs = _noisy_pairs()
    theta, scale = math.radians(3.0), 0.085
    reg = ev.fit_similarity(pairs, scale=scale, rotation=theta)
    a, b = complex(*reg["a"]), complex(*reg["b"])
    assert reg["a"] == pytest.approx([scale * math.cos(theta), scale * math.sin(theta)], abs=1e-15)
    zm, pm = _weighted_means(pairs)
    assert abs(b - (pm - a * zm)) < 1e-9
    # Held at the truth, it is the truth.
    true = _true_reg(rot_deg=-2.0)
    info, rooms = _floor(true)
    reg = ev.register_floor(info, rooms, rotation_deg=-2.0, scale_ratio=1.0, floor_name="F",
                            map_entity=None)
    assert reg["a"] == pytest.approx(true["a"], abs=1e-15) and reg["b"] == pytest.approx(true["b"])
    assert reg["rms_m"] < 1e-6 and reg["problems"] == []
    assert (reg["rotation_set"], reg["scale_set"]) == (True, True)


def test_leave_one_out_refits_hold_what_the_fit_holds():
    pairs = _noisy_pairs()
    free = ev.registration_report(pairs, FLOOR_SCALE)
    for hold in ({"rotation": math.radians(-1.6)}, {"scale": 0.083},
                 {"rotation": math.radians(-1.6), "scale": 0.083}):
        rep = ev.registration_report(pairs, FLOOR_SCALE, **hold)
        for i, row in enumerate(rep["pairs"]):
            sub = ev.fit_similarity(pairs[:i] + pairs[i + 1:], **hold)
            q = ev.apply_registration(sub, pairs[i]["mm"])
            want = math.hypot(q[0] - pairs[i]["px"][0], q[1] - pairs[i]["px"][1]) / FLOOR_SCALE
            assert row["loo_m"] == pytest.approx(want, rel=1e-12), (hold, i)
        assert [r["loo_m"] for r in rep["pairs"]] != pytest.approx([r["loo_m"] for r in free["pairs"]])


def test_a_rotation_held_the_wrong_way_round_is_refused_with_the_rooms_angle():
    info, rooms = _floor(_true_reg(rot_deg=-2.0))
    with pytest.raises(ValueError) as err:
        ev.register_floor(info, rooms, rotation_deg=178.0, floor_name="F", map_entity=None)
    assert not isinstance(err.value, ev.RegistrationError), "there is a fit, just not at that angle"
    assert str(err.value) == ("the rotation you set turns the map the wrong way round: "
                              "the rooms say about -2.0 deg")
    pairs, _, _ = ev.match_rooms(rooms, info["zones"])
    assert ev.fit_similarity(pairs, rotation=math.radians(178.0)) is None
    # The scale held too, there is a transform (a bad one): judged, not refused.
    both = ev.register_floor(info, rooms, rotation_deg=178.0, scale_ratio=1.0, floor_name="F",
                             map_entity=None)
    assert any("RMS" in p for p in both["problems"])
    # Too little to fit is still that, angle held or not.
    with pytest.raises(ev.RegistrationError):
        ev.register_floor(info, {"1": rooms["1"]}, rotation_deg=178.0, floor_name="F", map_entity=None)
    # Rooms a hair below square read "about 0.0 deg", not "-0.0".
    info, rooms = _floor(_true_reg(rot_deg=-0.03))
    with pytest.raises(ValueError, match=r"the rooms say about 0\.0 deg$"):
        ev.register_floor(info, rooms, rotation_deg=180.0, floor_name="F", map_entity=None)


def test_holds_are_checked_and_the_rotation_normalised():
    for value, want in ((0, 0.0), (-1.6, -1.6), (180, 180.0), (-180, 180.0), (190, -170.0),
                        (-190, 170.0), (363, 3.0), (-540, 180.0)):
        assert ev.held_rotation_deg(value) == pytest.approx(want), value
    assert ev.held_rotation_deg(None) is None and ev.held_scale_ratio(None) is None
    assert math.copysign(1.0, ev.held_rotation_deg(-0.0)) == 1.0, "no -0 on show"
    for bad in (float("nan"), float("inf"), -float("inf"), 10 ** 400):
        with pytest.raises(ValueError, match="finite"):
            ev.held_rotation_deg(bad)
    for bad in (True, "5", [5]):
        with pytest.raises(ValueError, match="must be a number"):
            ev.held_rotation_deg(bad)
    assert ev.held_scale_ratio(0.5) == 0.5 and ev.held_scale_ratio(2) == 2.0
    for bad in (0.49, 2.01, 0, -1, float("nan"), float("inf"), 10 ** 400):
        with pytest.raises(ValueError, match="between 0.5 and 2"):
            ev.held_scale_ratio(bad)
    for bad in (True, "1"):
        with pytest.raises(ValueError, match="must be a number"):
            ev.held_scale_ratio(bad)
    info, rooms = _floor(_true_reg(rot_deg=-2.0))
    for hold in ({"rotation_deg": float("nan")}, {"scale_ratio": 3.0}, {"scale_ratio": True}):
        with pytest.raises(ValueError) as err:
            ev.register_floor(info, rooms, floor_name="F", map_entity=None, **hold)
        assert not isinstance(err.value, ev.RegistrationError)
    # 358 degrees is -2: the same fit.
    a = ev.register_floor(info, rooms, rotation_deg=358.0, floor_name="F", map_entity=None)
    b = ev.register_floor(info, rooms, rotation_deg=-2.0, floor_name="F", map_entity=None)
    assert a["a"] == pytest.approx(b["a"]) and a["rotation_deg"] == pytest.approx(-2.0)


# Rooms nearly in a row: mirrored, they fit nearly as well as they really do.
ROW_CENTRES = [(20000, 21000), (23500, 21400), (27000, 21000), (30500, 21400), (34000, 21000)]


def test_a_held_rotation_cannot_fake_a_mirrored_floor_plan():
    info, rooms = _floor(_true_reg(rot_deg=-2.0), centres=ROW_CENTRES)
    for hold in ({"rotation_deg": 15.0}, {"rotation_deg": 15.0, "scale_ratio": 1.0},
                 {"rotation_deg": 178.0, "scale_ratio": 1.0}):
        reg = ev.register_floor(info, rooms, floor_name="F", map_entity=None, **hold)
        pairs, _, _ = ev.match_rooms(rooms, info["zones"], zone_point=reg["zone_point"])
        scale = FLOOR_SCALE * hold["scale_ratio"] / 1000.0 if "scale_ratio" in hold else None
        mirrored = ev.registration_report(pairs, FLOOR_SCALE, flip=False, scale=scale)
        assert mirrored["rms_m"] < 0.5 * reg["rms_m"], "next to the held fit, mirrored looks better"
        assert any("RMS" in p for p in reg["problems"]), "the held angle is bad, and that blocks"
        assert not any("MIRRORED" in p for p in reg["problems"]), (hold, reg["problems"])
    # A floor plan that really is mirrored is still caught, angle held or not.
    info, rooms = _floor(_true_reg(rot_deg=-2.0, flip=False), centres=ROW_CENTRES)
    for hold in ({}, {"rotation_deg": -2.0}, {"rotation_deg": 10.0},
                 {"rotation_deg": -2.0, "scale_ratio": 1.0}):
        reg = ev.register_floor(info, rooms, floor_name="F", map_entity=None, **hold)
        assert any("MIRRORED" in p for p in reg["problems"]), hold


def test_a_held_scale_cannot_fake_a_mirrored_floor_plan():
    # The flip check fits normal and mirrored with nothing held: next to the
    # held fit a wrong scale made bad, the mirrored one would look better.
    for true_ratio, held in ((1.25, 1.0), (0.8, 1.0), (1.0, 1.3)):
        info, rooms = _floor(_true_reg(rot_deg=-2.0, px_per_m=FLOOR_SCALE * true_ratio),
                             centres=ROW_CENTRES)
        reg = ev.register_floor(info, rooms, scale_ratio=held, floor_name="F", map_entity=None)
        pairs, _, _ = ev.match_rooms(rooms, info["zones"], zone_point=reg["zone_point"])
        free_mirror = ev.registration_report(pairs, FLOOR_SCALE, flip=False)
        assert free_mirror["rms_m"] < 0.5 * reg["rms_m"], "mirrored with its own scale looks better"
        assert any("RMS" in p for p in reg["problems"]), "the held scale is bad, and that blocks"
        assert not any("MIRRORED" in p for p in reg["problems"]), (true_ratio, held, reg["problems"])
    # A floor plan that really is mirrored is still caught with the scale held.
    info, rooms = _floor(_true_reg(rot_deg=-2.0, flip=False), centres=ROW_CENTRES)
    reg = ev.register_floor(info, rooms, scale_ratio=1.0, floor_name="F", map_entity=None)
    assert any("MIRRORED" in p for p in reg["problems"])


def test_a_held_scale_cannot_hide_a_mirrored_floor_plan():
    # Three rooms nearly in a row on a floor plan drawn mirrored. Both sides
    # of the flip check holding a scale a few percent off, the true
    # (mirrored) fit picked up the scale error and no longer beat the normal
    # one by half: the only problem went, and Plan/Start with it.
    centres = [(20000, 21000), (26000, 21600), (31000, 21500)]
    info, rooms = _floor(_true_reg(rot_deg=-2.0, flip=False), centres=centres)
    free = ev.register_floor(info, rooms, floor_name="F", map_entity=None)
    assert any("MIRRORED" in p for p in free["problems"]), free["problems"]
    for hold in ({"scale_ratio": 0.95}, {"scale_ratio": 1.05}, {"scale_ratio": 1.0},
                 {"rotation_deg": -2.0}, {"rotation_deg": -2.0, "scale_ratio": 0.95},
                 {"rotation_deg": 3.0, "scale_ratio": 1.05}):
        reg = ev.register_floor(info, rooms, floor_name="F", map_entity=None, **hold)
        assert any("MIRRORED" in p for p in reg["problems"]), (hold, reg["problems"])
    # The verdict is the rooms' own, whatever is held: next to the held fit's
    # own scale the mirrored fit is no better by half, and it is flagged anyway.
    reg = ev.register_floor(info, rooms, scale_ratio=0.95, floor_name="F", map_entity=None)
    pairs, _, _ = ev.match_rooms(rooms, info["zones"], zone_point=reg["zone_point"])
    held_mirror = ev.registration_report(pairs, FLOOR_SCALE, flip=False,
                                         scale=FLOOR_SCALE * 0.95 / 1000.0)
    assert held_mirror["rms_m"] >= 0.5 * reg["rms_m"]


def test_fit_free_is_the_fit_with_nothing_held():
    info, rooms = _floor(_true_reg(rot_deg=-2.0))
    free = ev.register_floor(info, rooms, floor_name="F", map_entity=None)
    assert free["fit_free"] == {"rotation_deg": free["rotation_deg"],
                                "scale_ratio": free["scale_ratio"], "rms_m": free["rms_m"]}
    assert (free["rotation_set"], free["scale_set"], free["fixed_scale"]) == (False, False, False)
    held = ev.register_floor(info, rooms, rotation_deg=-1.6, scale_ratio=1.02, floor_name="F",
                             map_entity=None)
    assert held["rotation_deg"] == pytest.approx(-1.6) and held["scale_ratio"] == pytest.approx(1.02)
    assert held["fit_free"]["rotation_deg"] == pytest.approx(-2.0)
    assert held["fit_free"]["scale_ratio"] == pytest.approx(1.0)
    assert held["fit_free"]["rms_m"] < 1e-6 < held["rms_m"]
    # Nothing free to fit (two pins on one floor spot): null, and the held fit still stands.
    pins = [{"mm": [20000, 21000], "px": [100, 100]}, {"mm": [25000, 21000], "px": [100, 100]}]
    both = ev.register_floor({"scale": FLOOR_SCALE, "zones": []}, {}, pins=pins, rotation_deg=0,
                             scale_ratio=1.0, floor_name="F", map_entity=None)
    assert both["fit_free"] is None and both["a"] == pytest.approx([0.08, 0.0])


# A long house like the owner's: ten rooms over 17 m x 3.6 m, each zone drawn
# 0.5 m off its room, the robot's map truly turned -1.6 deg; the rooms alone
# say about -2.14 deg.
HOUSE_X = [20000, 21900, 23800, 25700, 27600, 29400, 31300, 33200, 35100, 37000]
HOUSE_Y = [22100, 24600, 21000, 23900, 22300, 24200, 21400, 23500, 21900, 24400]
HOUSE_NOISE_DEG = [285, 20, 290, 50, 105, 250, 55, 260, 315, 150]


def _long_house(px_per_m):
    reg = _true_reg(rot_deg=-1.6, px_per_m=px_per_m, shift=(150.0, 420.0))
    rooms, zones = {}, []
    for i, (cx, cy, deg) in enumerate(zip(HOUSE_X, HOUSE_Y, HOUSE_NOISE_DEG)):
        name = f"Room {i + 1}"
        rooms[str(i + 1)] = {"x0": cx - 1500, "y0": cy - 1200, "x1": cx + 1500, "y1": cy + 1200,
                             "number": i + 1, "name": name}
        dx, dy = 500 * math.cos(math.radians(deg)), 500 * math.sin(math.radians(deg))
        corners = [(cx - 1500 + dx, cy - 1200 + dy), (cx + 1500 + dx, cy - 1200 + dy),
                   (cx + 1500 + dx, cy + 1200 + dy), (cx - 1500 + dx, cy + 1200 + dy)]
        zones.append({"name": name, "cords": [ev.apply_registration(reg, c) for c in corners],
                      "poly": True, "no_go": False})
    return {"scale": px_per_m, "zones": zones}, rooms


@pytest.mark.parametrize("px_per_m", [38.6, 47.3, FLOOR_SCALE])
def test_a_held_rotation_reads_back_exactly_on_a_long_noisy_house(px_per_m):
    info, rooms = _long_house(px_per_m)
    free = ev.register_floor(info, rooms, floor_name="F", map_entity=None)
    assert free["rotation_deg"] == pytest.approx(-2.14, abs=0.01) and free["problems"] == []
    held = ev.register_floor(info, rooms, rotation_deg=-1.6, floor_name="F", map_entity=None)
    # The number typed, not its round trip through radians and atan2, which
    # gives -1.6000000000000003 at some floor scales.
    assert held["rotation_deg"] == -1.6
    assert cmath.phase(complex(*held["a"])) == pytest.approx(math.radians(-1.6), abs=1e-12)
    assert (held["rotation_set"], held["scale_set"], held["problems"]) == (True, False, [])
    assert held["fit_free"]["rotation_deg"] == pytest.approx(free["rotation_deg"], abs=1e-9)
    assert held["fit_free"]["rms_m"] == pytest.approx(free["rms_m"], abs=1e-9)
    assert free["rms_m"] <= held["rms_m"] < free["rms_m"] + 0.02 < ev.REG_MAX_RMS_M
    assert held["loo_max_m"] < ev.REG_MAX_LOO_M
    # Any angle typed in the panel's 0.1 steps reads back as typed.
    for tenth in range(-50, 51):
        deg = tenth / 10
        reg = ev.register_floor(info, rooms, rotation_deg=deg, floor_name="F", map_entity=None)
        assert reg["rotation_deg"] == deg, (deg, reg["rotation_deg"])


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


def test_register_holds_rotation_and_scale_from_the_command_line(tmp_path, capsys):
    rooms, zones = _rooms_and_zones(_true_reg(rot_deg=-2.0))
    layout = {"floor": [{"name": "Home", "scale": FLOOR_SCALE, "receivers": [], "zones": [
        {"entity_id": z["name"], "poly": True, "cords": [{"x": x, "y": y} for x, y in z["cords"]]}
        for z in zones]}]}
    (tmp_path / "layout.json").write_text(json.dumps({"data": layout}), encoding="utf-8")
    (tmp_path / "rooms.json").write_text(json.dumps(rooms), encoding="utf-8")
    out = tmp_path / "reg.json"

    def register(*extra):
        if out.exists():
            out.unlink()
        code = ev.main(["register", "--layout-file", str(tmp_path / "layout.json"), "--rooms-file",
                        str(tmp_path / "rooms.json"), "--out", str(out), *extra])
        written = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
        return code, written, capsys.readouterr()

    code, written, cap = register("--rotation", "-1.6")
    assert code == 0, cap
    assert written["rotation_set"] is True and written["scale_set"] is False
    assert written["rotation_deg"] == pytest.approx(-1.6)
    assert written["fit_free"]["rotation_deg"] == pytest.approx(-2.0)
    assert "rotation -1.60 deg (held)" in cap.out
    assert "the rooms alone (nothing held): rotation -2.00 deg, scale x1.000" in cap.out
    code, written, cap = register("--scale", "1.02")
    assert code == 0 and written["scale_set"] is True and written["rotation_set"] is False
    assert written["scale_ratio"] == pytest.approx(1.02) and "x1.020 (held)" in cap.out
    code, written, _ = register("--fix-scale")
    assert code == 0 and written["scale_set"] is True and written["scale_ratio"] == pytest.approx(1.0)
    code, written, _ = register("--fix-scale", "--scale", "1.02")
    assert code == 0 and written["scale_ratio"] == pytest.approx(1.02)
    code, written, cap = register()
    assert code == 0 and "(held)" not in cap.out and "rooms alone" not in cap.out
    for extra, message in ((("--rotation", "178"), "wrong way round: the rooms say about -2.0 deg"),
                           (("--scale", "3"), "between 0.5 and 2"),
                           (("--rotation", "nan"), "finite")):
        code, written, cap = register(*extra)
        assert code == 2 and written is None and message in cap.err, (extra, cap)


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


# =========================================================================== #
# survey: the robot drives itself (plan + drive), against a simulated robot
# =========================================================================== #
def _survey_floor():
    # Two 6 m x 4 m rooms side by side at 80 px/m.
    return {"scale": FLOOR_SCALE,
            "zones": [_square("Kitchen", 0, 0, 480, 320), _square("Salon", 480, 0, 960, 320)],
            "receivers": {"probe_a": {"x": 0.0, "y": 0.0, "height": None, "correction": 1.0}}}


def _survey_reg():
    # px = 0.08 * (x, -y) + (-1000, 2000): robot mm (y-up) onto the floor plan.
    reg = {"a": [0.08, 0.0], "b": [-1000.0, 2000.0], "flip": True, "floor": "F"}
    boxes = {}
    for name, (x0, y0, x1, y1) in {"Kitchen": (0, 0, 480, 320), "Salon": (480, 0, 960, 320)}.items():
        a = ev.robot_mm_for_px(reg, (x0, y0))
        b = ev.robot_mm_for_px(reg, (x1, y1))
        boxes[name] = {"x0": min(a[0], b[0]), "y0": min(a[1], b[1]),
                       "x1": max(a[0], b[0]), "y1": max(a[1], b[1]), "name": name}
    reg["pairs"] = [{"name": n, "room": n, "mm": [(b["x0"] + b["x1"]) / 2, (b["y0"] + b["y1"]) / 2],
                     "px": [0, 0]} for n, b in boxes.items()]
    return reg, boxes


def test_robot_mm_for_px_undoes_the_registration():
    reg = _true_reg(rot_deg=37.0)
    for mm in [(25000.0, 26000.0), (10.0, -5.0)]:
        back = ev.robot_mm_for_px(reg, ev.apply_registration(reg, mm))
        assert back == pytest.approx(mm)


def test_plan_puts_spots_deep_in_each_room_and_apart():
    reg, rooms = _survey_reg()
    info = _survey_floor()
    targets, skipped = ev.plan_targets(reg, info, rooms, spacing_m=1.5, per_room=2, edge_margin_m=0.75)
    assert not skipped
    assert sorted({t["zone"] for t in targets}) == ["Kitchen", "Salon"]
    for t in targets:
        assert ev.zone_for_point(info["zones"], t["px"]) == t["zone"]
        assert t["edge_m"] >= 0.75
        assert ev.apply_registration(reg, t["mm"]) == pytest.approx(t["px"], abs=0.1)
    for zone in ("Kitchen", "Salon"):
        a, b = [t for t in targets if t["zone"] == zone]
        assert math.hypot(a["px"][0] - b["px"][0], a["px"][1] - b["px"][1]) / FLOOR_SCALE >= 1.5
    assert [t["label"] for t in targets if t["zone"] == "Kitchen"] == ["kitchen-1", "kitchen-2"]


def test_plan_skips_a_room_too_narrow_for_the_margin():
    reg, rooms = _survey_reg()
    info = _survey_floor()
    targets, skipped = ev.plan_targets(reg, info, rooms, edge_margin_m=2.5)
    assert targets == [] and {z for z, _ in skipped} == {"Kitchen", "Salon"}


def _old_plan_targets(reg, floor_info, rooms, spacing_m, per_room, edge_margin_m,
                      box_margin_mm=ev.SURVEY_BOX_MARGIN_MM, step_m=0.25):
    """plan_targets as 2.6.1 had it (8d2e08c), kept here to prove that a plan
    with no earlier stops still picks exactly those spots."""
    scale = floor_info["scale"]
    zones = {z["name"]: z for z in floor_info.get("zones") or [] if not z.get("no_go")}
    boxes = {r["name"]: r["box"] for r in ev.robot_rooms(rooms)}
    targets = []
    for pair in reg.get("pairs", []):
        if "room" not in pair:
            continue
        name = pair["name"]
        zone, box = zones.get(name), boxes.get(pair["room"])
        if zone is None or box is None:
            continue
        poly = ev.zone_points(zone)
        xs, ys = [p[0] for p in poly], [p[1] for p in poly]
        step, m, cands = step_m * scale, box_margin_mm, []
        x = min(xs) + step / 2
        while x < max(xs):
            y = min(ys) + step / 2
            while y < max(ys):
                pt = (x, y)
                if ev._point_in_polygon(pt, poly):
                    edge = ev._poly_edge_distance(pt, poly) / scale
                    if edge >= edge_margin_m:
                        mm = ev.robot_mm_for_px(reg, pt)
                        if box[0] + m <= mm[0] <= box[2] - m and box[1] + m <= mm[1] <= box[3] - m:
                            cands.append((edge, pt, mm))
                y += step
            x += step
        if not cands:
            continue
        cands.sort(key=lambda c: (-c[0], c[1]))
        chosen = [cands[0]]
        while len(chosen) < per_room:
            best = max(cands, key=lambda c: min(math.hypot(c[1][0] - k[1][0], c[1][1] - k[1][1])
                                                for k in chosen))
            far = min(math.hypot(best[1][0] - k[1][0], best[1][1] - k[1][1]) for k in chosen) / scale
            if far < spacing_m:
                break
            chosen.append(best)
        for i, (edge, pt, mm) in enumerate(chosen, 1):
            targets.append({"label": f"{ev._slug(name)}-{i}", "zone": name, "room": pair["room"],
                            "px": [round(pt[0], 1), round(pt[1], 1)],
                            "mm": [int(round(mm[0])), int(round(mm[1]))],
                            "edge_m": round(edge, 2)})
    return targets


def _l_floor():
    # Kitchen as before, Salon an L (6 x 4 m with a 3 x 2 m bite out of a corner).
    floor = _survey_floor()
    floor["zones"][1] = {"name": "Salon", "poly": True,
                         "cords": [(480, 0), (960, 0), (960, 160), (720, 160), (720, 320), (480, 320)]}
    return floor


@pytest.mark.parametrize("spacing,per_room,margin", [
    (1.5, 2, 0.75), (1.0, 5, 0.5), (0.5, 20, 0.25), (3.0, 4, 0.75), (1.5, 1, 1.0), (2.0, 6, 0.0)])
@pytest.mark.parametrize("floor", ["rooms", "l_shape"])
def test_a_plan_with_no_earlier_stops_picks_the_spots_it_always_did(spacing, per_room, margin, floor):
    reg, rooms = _survey_reg()
    info = _survey_floor() if floor == "rooms" else _l_floor()
    old = _old_plan_targets(reg, info, rooms, spacing, per_room, margin)
    assert old, "the case must plan something"
    for visited in ((), []):
        new, _skipped = ev.plan_targets(reg, info, rooms, spacing_m=spacing, per_room=per_room,
                                        edge_margin_m=margin, visited_px=visited)
        assert [{k: v for k, v in t.items() if k not in ("near_m", "new", "cut")} for t in new] == old
        assert all(t["near_m"] is None and t["new"] is True for t in new)


def _rect_rooms(rects, scale):
    """Rectangular rooms (px) on a floor at scale px/m, each with a robot room
    box of its own: (reg, rooms, floor_info)."""
    reg = {"a": [scale / 1000.0, 0.0], "b": [-1000.0, 2000.0], "flip": True, "floor": "F"}
    boxes = {}
    for name, (x0, y0, x1, y1) in rects.items():
        a = ev.robot_mm_for_px(reg, (x0, y0))
        b = ev.robot_mm_for_px(reg, (x1, y1))
        boxes[name] = {"x0": min(a[0], b[0]), "y0": min(a[1], b[1]),
                       "x1": max(a[0], b[0]), "y1": max(a[1], b[1]), "name": name}
    reg["pairs"] = [{"name": n, "room": n, "mm": [(b["x0"] + b["x1"]) / 2, (b["y0"] + b["y1"]) / 2],
                     "px": [0, 0]} for n, b in boxes.items()]
    info = {"scale": scale, "receivers": {},
            "zones": [{"name": n, "poly": True, "cords": [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]}
                      for n, (x0, y0, x1, y1) in rects.items()]}
    return reg, boxes, info


@pytest.mark.parametrize("scale,rect,spacing,per_room,margin", [
    # A one-row room whose two ends are exactly the spacing apart: metres and
    # pixels round differently there, and 2.6.1 compared metres.
    (130.78, (66.69053153340366, 923.5108056376985, 491.7255315334037, 1152.3758056376985), 1.5, 2, 0.75),
    (37.795, (492.389, 132.591, 492.389 + 3.0 * 37.795, 132.591 + 3.5 * 37.795), 1.25, 20, 0.75),
    (106.93, (13.0, 7.0, 13.0 + 3.1 * 106.93, 7.0 + 4.4 * 106.93), 1.0, 8, 0.5),
    # per_room below 1 still gave a room its deepest spot.
    (80.0, (0.0, 0.0, 480.0, 320.0), 1.5, 0, 0.75),
    (80.0, (0.0, 0.0, 480.0, 320.0), 1.5, -1, 0.75),
])
def test_no_earlier_stops_picks_the_same_spots_at_any_scale(scale, rect, spacing, per_room, margin):
    reg, rooms, info = _rect_rooms({"Den": rect}, scale)
    old = _old_plan_targets(reg, info, rooms, spacing, per_room, margin)
    assert old, "the case must plan something"
    new, _ = ev.plan_targets(reg, info, rooms, spacing_m=spacing, per_room=per_room,
                             edge_margin_m=margin)
    assert [{k: v for k, v in t.items() if k not in ("near_m", "new", "cut")} for t in new] == old


def test_earlier_stops_never_cost_a_small_room_a_spot():
    # A 3.5 m x 2 m bathroom fits two spots 1.5 m apart only near its ends:
    # starting from its middle (the deepest new spot, or the one farthest from
    # the earlier stops) would leave room for one.
    rects = {"Bathroom": (480, 0, 760, 160), "Salon": (0, 0, 480, 320)}
    reg, rooms, info = _rect_rooms(rects, FLOOR_SCALE)
    kw = dict(spacing_m=1.5, per_room=2, edge_margin_m=0.75)
    first, _ = ev.plan_targets(reg, info, rooms, **kw)
    bath = [t["px"] for t in first if t["zone"] == "Bathroom"]
    assert len(bath) == 2
    for earlier in ([bath[0]], [bath[1]], bath, [t["px"] for t in first],
                    [[p[0] + 13, p[1] - 9] for p in bath]):
        visited = list(earlier)
        for _run in range(4):
            plan, skipped = ev.plan_targets(reg, info, rooms, visited_px=visited, **kw)
            spots = [t for t in plan if t["zone"] == "Bathroom"]
            assert len(spots) == 2 and not skipped, (earlier, _run, spots)
            assert _gap_m(spots[0], [spots[1]["px"]]) >= 1.5
            assert len([t for t in plan if t["zone"] == "Salon"]) == 2
            visited += [t["px"] for t in plan]


def test_a_room_tries_every_start_for_its_new_spots():
    # 4.73 m x 4.18 m, five spots 1.5 m apart, the last run on its five
    # standard spots: spreading from its deepest new spot fits only four, and
    # four new of five is the most any five spots 1.5 m apart can have here.
    scale = 78.7079926853119
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 371.91990603941696, 328.7545687876881)}, scale)
    kw = dict(spacing_m=1.5, per_room=5, edge_margin_m=0.75)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[t["px"] for t in standard], **kw)
    assert len(plan) == len(standard) == 5
    assert sum(t["new"] for t in plan) == 4
    for i, a in enumerate(plan):
        assert all(math.hypot(a["px"][0] - b["px"][0], a["px"][1] - b["px"][1]) / scale >= 1.5 - 1e-3
                   for b in plan[i + 1:])


def test_the_first_pick_search_alone_finds_them_too(monkeypatch):
    # The same room with the search over sets out of the way (a big room runs
    # out of budget for it): trying every first pick still finds four new.
    monkeypatch.setattr(sys.modules["bps_survey_core"], "_more_new_spots", lambda *a, **k: (None, True))
    scale = 78.7079926853119
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 371.91990603941696, 328.7545687876881)}, scale)
    kw = dict(spacing_m=1.5, per_room=5, edge_margin_m=0.75)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[t["px"] for t in standard], **kw)
    assert len(plan) == 5 and sum(t["new"] for t in plan) == 4


def test_a_full_room_still_looks_for_more_new_spots():
    # 3 m x 4 m, two spots: after a first run that only drove spot 1 (the
    # README's one-spot first run), spreading from the deepest new spot would
    # put the second within a metre of it; another start makes both new.
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 240, 320)}, FLOOR_SCALE)
    kw = dict(spacing_m=1.5, per_room=2, edge_margin_m=0.75)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[standard[0]["px"]], **kw)
    assert len(plan) == 2 and all(t["new"] for t in plan)
    assert _gap_m(plan[0], [plan[1]["px"]]) >= 1.5


def test_a_room_the_places_narrow_never_gets_fewer_spots_for_earlier_stops():
    # A cross 0.66 m from its plain spread's one spot narrows it, and it fits
    # 2 spots then. Earlier stops on exactly those 2 left one new spot to
    # find: never 1 new over 2 old.
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 270.7, 267.9)}, FLOOR_SCALE)
    kw = dict(spacing_m=2.0, per_room=3, edge_margin_m=0.75)
    avoid = [[118.0, 60.2]]
    plain, _ = ev.plan_targets(reg, info, rooms, **kw)
    alone, _ = ev.plan_targets(reg, info, rooms, avoid_px=avoid, **kw)
    assert len(plain) == 1 and _gap_m(plain[0], avoid) < 1.0 and len(alone) == 2
    after, _ = ev.plan_targets(reg, info, rooms, avoid_px=avoid, visited_px=[t["px"] for t in alone], **kw)
    assert len(after) >= 2 and not any(t["off_near"] for t in after)
    assert all(_gap_m(t, avoid) >= 1.0 for t in after)


def test_a_cross_clear_of_a_rooms_spots_leaves_them_as_they_are():
    # Crosses 1.56 m from the room's one spot: the room plans as without
    # them (no search for more), so a before-and-after keeps its spots.
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 266.7, 278.8)}, FLOOR_SCALE)
    kw = dict(spacing_m=2.0, per_room=3, edge_margin_m=0.75)
    plain, _ = ev.plan_targets(reg, info, rooms, **kw)
    avoid = [[149.5, 252.9], [244.8, 76.7]]
    plan, _ = ev.plan_targets(reg, info, rooms, avoid_px=avoid, **kw)
    assert [t["px"] for t in plan] == [t["px"] for t in plain]
    assert all(_gap_m(t, avoid) >= 1.0 and t["off_near"] is False for t in plan)
    # Nowhere a metre clear: its plain spread, left out, not a search for
    # more spots that would all start off (here 2 fit where the spread has 1).
    everywhere = [[x, y] for x in range(0, 281, 40) for y in range(0, 281, 40)]
    plan, _ = ev.plan_targets(reg, info, rooms, avoid_px=everywhere, **kw)
    assert [t["px"] for t in plan] == [t["px"] for t in plain] and plan[0]["off_near"] is True
    import random
    rng = random.Random(4)
    for _ in range(60):
        w, h = rng.uniform(150, 420), rng.uniform(150, 420)
        reg, rooms, info = _rect_rooms({"Den": (0, 0, w, h)}, FLOOR_SCALE)
        kw = dict(spacing_m=rng.choice([1.0, 1.5, 2.0]), per_room=rng.choice([1, 2, 3, 4]), edge_margin_m=0.75)
        plain, _ = ev.plan_targets(reg, info, rooms, **kw)
        avoid = [[rng.uniform(-50, w + 50), rng.uniform(-50, h + 50)] for _ in range(rng.randint(1, 3))]
        plan, _ = ev.plan_targets(reg, info, rooms, avoid_px=avoid, **kw)
        if all(_gap_m(t, avoid) >= 1.0 for t in plain):
            assert [t["px"] for t in plan] == [t["px"] for t in plain], (w, h, kw, avoid)


def test_rooms_the_places_narrow_keep_their_count_whatever_the_earlier_stops():
    import random
    rng = random.Random(11)
    for _ in range(40):
        w, h = rng.uniform(150, 420), rng.uniform(150, 420)
        reg, rooms, info = _rect_rooms({"Den": (0, 0, w, h)}, FLOOR_SCALE)
        kw = dict(spacing_m=rng.choice([1.0, 1.5, 2.0]), per_room=rng.choice([2, 3, 4]), edge_margin_m=0.75)
        avoid = [[rng.uniform(0, w), rng.uniform(0, h)] for _ in range(rng.randint(1, 3))]
        alone, _ = ev.plan_targets(reg, info, rooms, avoid_px=avoid, **kw)
        visited = [t["px"] for t in alone] + [[rng.uniform(0, w), rng.uniform(0, h)] for _ in range(rng.randint(0, 3))]
        after, _ = ev.plan_targets(reg, info, rooms, avoid_px=avoid, visited_px=visited, **kw)
        assert len(after) >= len(alone), (w, h, kw, avoid, visited)


def test_a_place_exactly_a_metre_off_is_clear_of_it():
    # One candidate only (the middle, 0.875 m from the walls): a place a metre
    # off leaves it on, one short of the metre leaves it out.
    reg, rooms, info = _rect_rooms({"Box": (0, 0, 140, 140)}, FLOOR_SCALE)
    kw = dict(spacing_m=1.5, per_room=1, edge_margin_m=0.75)
    alone, _ = ev.plan_targets(reg, info, rooms, **kw)
    assert [t["px"] for t in alone] == [[70.0, 70.0]]
    plan, _ = ev.plan_targets(reg, info, rooms, avoid_px=[[70.0 + FLOOR_SCALE, 70.0]], **kw)
    assert plan[0]["off_near"] is False and plan[0]["new"] is True
    plan, _ = ev.plan_targets(reg, info, rooms, avoid_px=[[70.0 + FLOOR_SCALE - 0.5, 70.0]], **kw)
    assert plan[0]["px"] == [70.0, 70.0] and plan[0]["off_near"] is True and plan[0]["new"] is False


def test_a_room_plans_a_metre_clear_of_the_places_switched_off():
    # The room above with its first standard spot switched off: its two
    # spots go elsewhere, a metre clear of it, both on.
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 240, 320)}, FLOOR_SCALE)
    kw = dict(spacing_m=1.5, per_room=2, edge_margin_m=0.75)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    off = standard[0]["px"]
    plan, _ = ev.plan_targets(reg, info, rooms, avoid_px=[off], **kw)
    assert len(plan) == 2 and not any(t["off_near"] for t in plan)
    assert all(t["new"] and t["near_m"] is None for t in plan)
    assert all(_gap_m(t, [off]) >= 1.0 for t in plan)
    # A room with nowhere a metre clear plans as ever, its spots left out.
    everywhere = [[x, y] for x in range(0, 241, 40) for y in range(0, 321, 40)]
    plan, _ = ev.plan_targets(reg, info, rooms, avoid_px=everywhere, **kw)
    assert [t["px"] for t in plan] == [t["px"] for t in standard]
    assert all(t["off_near"] and not t["new"] for t in plan)


@pytest.mark.parametrize("per_room,spots", [(2, 2), (3, 3), (5, 4)])
def test_a_room_short_of_spots_fills_up_with_new_ones(per_room, spots):
    # 3.8 m square: from its deepest spot nothing is 1.5 m away, so it plans
    # one spot without earlier stops. With earlier stops elsewhere every
    # candidate is new, and other starts fit more of them.
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 304, 304)}, FLOOR_SCALE)
    kw = dict(spacing_m=1.5, per_room=per_room, edge_margin_m=0.75)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    assert len(standard) == 1
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[(5000, 5000)], **kw)
    assert len(plan) == spots and all(t["new"] for t in plan)
    for i, a in enumerate(plan):
        assert all(_gap_m(a, [b["px"]]) >= 1.5 for b in plan[i + 1:])
    # Earlier stops every metre over it leave no candidate new, and it still
    # fits as many.
    grid = [(x, y) for x in range(0, 320, 80) for y in range(0, 320, 80)]
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=grid, **kw)
    assert len(plan) == spots and not any(t["new"] for t in plan)


def test_a_room_with_nothing_new_still_fits_all_the_spots_it_can():
    # 2 m x 5 m at 1 m spacing, earlier stops every metre over it: no spot can
    # be new, its standard plan has three, and four 1 m apart fit (which only
    # a search over sets of spots finds).
    reg, rooms, info = _rect_rooms({"Hall": (0, 0, 160, 400)}, FLOOR_SCALE)
    kw = dict(spacing_m=1.0, per_room=5, edge_margin_m=0.75)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    grid = [(x, y) for x in range(0, 240, 80) for y in range(0, 480, 80)]
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=grid, **kw)
    assert len(standard) == 3 and len(plan) == 4 and not any(t["new"] for t in plan)
    for i, a in enumerate(plan):
        assert all(_gap_m(a, [b["px"]]) >= 1.0 for b in plan[i + 1:])


@pytest.mark.parametrize("rect,scale,earlier,new", [
    # 4.05 m x 4.6 m, the last run on its five standard spots (None): no
    # spread from a new spot fits five, and three new is the most any five
    # spots 1.5 m apart have here.
    ((0, 0, 324, 368), FLOOR_SCALE, None, 3),
    # 4.6 m x 4.09 m at 60 px/m, the last run a few centimetres off its five.
    ((0, 0, 275.94, 245.444), 60.0,
     [[128.1, 131.2], [218.0, 56.5], [220.1, 188.9], [52.1, 50.2], [55.4, 191.5]], 2),
])
def test_a_packed_room_gets_the_most_new_spots_any_five_can_have(rect, scale, earlier, new):
    reg, rooms, info = _rect_rooms({"Den": rect}, scale)
    kw = dict(spacing_m=1.5, per_room=5, edge_margin_m=0.75)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    earlier = earlier or [t["px"] for t in standard]
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=earlier, **kw)
    assert len(plan) == len(standard) == 5
    assert sum(t["new"] for t in plan) == new
    for i, a in enumerate(plan):
        assert all(math.hypot(a["px"][0] - b["px"][0], a["px"][1] - b["px"][1]) / scale >= 1.5 - 1e-3
                   for b in plan[i + 1:])
    assert min(t["near_m"] for t in plan) >= 0.35          # none left sitting on an earlier stop
    assert not any(t["cut"] for t in plan)                 # it weighed every set


def test_with_no_search_left_the_standard_spots_still_move_away(monkeypatch):
    # The search out of budget: the room still gets its five, each moved as
    # far from the earlier stops as the spacing lets.
    monkeypatch.setattr(sys.modules["bps_survey_core"], "SURVEY_PLAN_BUDGET", 1)
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 324, 368)}, FLOOR_SCALE)
    kw = dict(spacing_m=1.5, per_room=5, edge_margin_m=0.75)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    earlier = [t["px"] for t in standard]
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=earlier, **kw)
    assert len(plan) == 5
    assert all(t["cut"] for t in plan)          # and the plan says it couldn't look
    assert sum(t["near_m"] > 0 for t in plan) >= 4
    for i, a in enumerate(plan):
        assert all(_gap_m(a, [b["px"]]) >= 1.5 for b in plan[i + 1:])
        assert a["near_m"] == pytest.approx(math.floor(_gap_m(a, earlier) * 100) / 100)


def test_a_room_with_no_new_space_keeps_its_spots_off_the_earlier_ones():
    # 3.5 m x 2.8 m at the defaults, three runs in: no candidate is a metre
    # from every earlier stop, yet two spots 1.5 m apart can both stay 0.7 m
    # from them, instead of one going back onto run 2's stop.
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 280, 224)}, FLOOR_SCALE)
    kw = dict(spacing_m=1.5, per_room=2, edge_margin_m=0.75)
    earlier = []
    for _run in range(3):
        plan, _ = ev.plan_targets(reg, info, rooms, visited_px=earlier, **kw)
        if _run < 2:
            earlier += [t["px"] for t in plan]
    assert len(plan) == 2 and not any(t["new"] for t in plan)
    assert min(_gap_m(t, earlier) for t in plan) >= 0.7
    assert _gap_m(plan[0], [plan[1]["px"]]) >= 1.5


def test_the_search_over_sets_needs_no_recursion(monkeypatch):
    # The CLI takes any number of spots per room: a 4.25 m room at 0.25 m
    # spacing, with an earlier stop in it, runs the search over sets (its
    # first descent alone picks over 150 spots) with the interpreter allowed
    # only 150 frames.
    core = sys.modules["bps_survey_core"]
    found, real = [], core._more_new_spots

    def spy(*a):
        out = real(*a)
        found.append(out)
        return out
    monkeypatch.setattr(core, "_more_new_spots", spy)
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 340, 340)}, FLOOR_SCALE)
    kw = dict(spacing_m=0.25, per_room=300, edge_margin_m=0.0)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(150)
    try:
        plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[(170, 170)], **kw)
    finally:
        sys.setrecursionlimit(limit)
    assert len(found) == 1
    assert len(plan) >= len(standard) > 150


@pytest.mark.parametrize("seed", range(40))
def test_the_packing_bound_never_counts_too_few(seed):
    # _cells bounds how many of a set of points fit spacing apart; the search
    # cuts on it, so it must never count fewer than the best packing. Points
    # on a jittered grid with pairs set exactly the spacing apart on the
    # diagonal, the cases that sit on a cell's edge.
    import random
    core = sys.modules["bps_survey_core"]
    rng = random.Random(seed)
    scale = rng.choice([1.0, 37.795, 80.0, 1e4])
    spacing = rng.choice([0.25, 0.75, 1.0, 1.5, 2.0])
    pts = []
    while len(pts) < 11:
        x, y = rng.uniform(-3, 3) * scale, rng.uniform(-3, 3) * scale
        pts.append((x, y))
        if rng.random() < 0.5:
            d = spacing * scale / math.sqrt(2)
            pts.append((x + d, y + d))
    cands = [(0.0, p, None) for p in pts]

    def fits(chosen, k):
        if k == len(pts):
            return len(chosen)
        best = fits(chosen, k + 1)
        if all(math.hypot(pts[k][0] - pts[j][0], pts[k][1] - pts[j][1]) / scale >= spacing for j in chosen):
            best = max(best, fits(chosen + [k], k + 1))
        return best
    assert core._cells(cands, range(len(pts)), scale, spacing) >= fits([], 0)


def test_a_narrow_room_fits_its_spots_zigzag():
    # 2 m x 4.2 m, three spots 2 m apart: only a zigzag fits three, and the
    # packing bound must leave the search room to find it.
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 160, 336)}, FLOOR_SCALE)
    kw = dict(spacing_m=2.0, per_room=3, edge_margin_m=0.25)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[(5000, 5000)], **kw)
    assert len(standard) == 2 and len(plan) == 3
    for i, a in enumerate(plan):
        assert all(_gap_m(a, [b["px"]]) >= 2.0 for b in plan[i + 1:])


@pytest.mark.parametrize("spacing", [5e-324, 1e-310, float("nan")])
def test_a_spacing_too_small_or_nan_still_plans(spacing):
    # The CLI takes any float. Too small for a cell index, the packing bound
    # falls back to counting every point; NaN keeps every spot up to
    # per_room, as 2.6.1 did (it stopped on "closer than the spacing").
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 400, 320)}, FLOOR_SCALE)
    kw = dict(spacing_m=spacing, per_room=3, edge_margin_m=0.5)
    old = _old_plan_targets(reg, info, rooms, spacing, 3, 0.5)
    new, _ = ev.plan_targets(reg, info, rooms, **kw)
    assert [{k: v for k, v in t.items() if k not in ("near_m", "new", "cut")} for t in new] == old
    # Earlier stops every half metre leave nothing new, so the room searches.
    grid = [(x, y) for x in range(0, 440, 40) for y in range(0, 360, 40)]
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=grid, **kw)
    assert len(plan) == 3 and not any(t["new"] for t in plan)


def test_the_rooms_share_one_search_budget(monkeypatch):
    # Every room of a floor short of new spots searches, out of one budget
    # for the whole plan, split evenly over the rooms still to search: the
    # small room first leaves most of its share to the rest, and the big ones
    # spend it all. The work the searches really do (distances, and points
    # put in cells for the packing bound) stays within the budget, plus at
    # most a step past it a room and the room's own setup.
    core = sys.modules["bps_survey_core"]
    budget = 400_000
    monkeypatch.setattr(core, "SURVEY_PLAN_BUDGET", budget)

    class Counting:
        n = 0

        def __getattr__(self, name):
            return getattr(math, name)

        def hypot(self, *a):
            Counting.n += 1
            return math.hypot(*a)

        def floor(self, x):              # the packing bound: two a point
            Counting.n += 0.5
            return math.floor(x)
    real = {name: getattr(core, name) for name in ("_best_spots", "_spread_spots", "_more_new_spots")}

    def counted(name):
        def run(*a):
            plain = core.math
            monkeypatch.setattr(core, "math", Counting())
            try:
                return real[name](*a)
            finally:
                monkeypatch.setattr(core, "math", plain)
        return run
    rooms_seen = []

    def spy(*a, **kw):
        share, done = a[-1], Counting.n
        given = share[0]
        monkeypatch.setattr(core, "_spread_spots", counted("_spread_spots"))
        monkeypatch.setattr(core, "_more_new_spots", counted("_more_new_spots"))
        try:
            out = real["_best_spots"](*a, **kw)
        finally:
            monkeypatch.setattr(core, "_spread_spots", real["_spread_spots"])
            monkeypatch.setattr(core, "_more_new_spots", real["_more_new_spots"])
        rooms_seen.append((given, given - share[0], Counting.n - done, len(a[0])))
        return out
    monkeypatch.setattr(core, "_best_spots", spy)
    rects = {"Nook": (0, 400, 140, 540)}
    rects.update({f"R{k}": (k * 400, 0, k * 400 + 330, 290) for k in range(6)})
    reg, rooms, info = _rect_rooms(rects, FLOOR_SCALE)
    kw = dict(spacing_m=1.0, per_room=10, edge_margin_m=0.5)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[t["px"] for t in standard], **kw)
    assert len(rooms_seen) == 7
    left = budget
    for k, (given, spent, _work, _n) in enumerate(rooms_seen):
        assert given == max(left, 0) // (7 - k)          # an even split of what is left
        left -= spent
    nook_given, nook_spent = rooms_seen[0][:2]
    assert nook_spent < nook_given // 10 and rooms_seen[1][0] > 1.1 * (budget // 7)
    assert all(spent >= given for given, spent, _w, _n in rooms_seen[1:])
    cap = kw["per_room"]
    step = sum(n * cap + 8 * n + 2 for _g, _s, _w, n in rooms_seen)
    assert sum(spent for _g, spent, _w, _n in rooms_seen) <= budget + step
    assert sum(work for _g, _s, work, _n in rooms_seen) <= budget + step
    by_room = {z: sum(1 for t in plan if t["zone"] == z) for z in rects}
    assert all(by_room[z] >= sum(1 for t in standard if t["zone"] == z) for z in rects)


def test_rooms_the_places_narrow_count_their_least_out_of_one_budget(monkeypatch):
    # With earlier stops, what each narrowed room gets without them is
    # worked out first, as a plan without them would: one budget split
    # evenly over those rooms, then the search proper gets one of its own.
    core = sys.modules["bps_survey_core"]
    budget = 200_000
    monkeypatch.setattr(core, "SURVEY_PLAN_BUDGET", budget)
    real = core._best_spots
    calls = []

    def spy(*a, **kw):
        share = a[-1]
        given = share[0]
        out = real(*a, **kw)
        calls.append((all(math.isinf(x) for x in a[1]), given, given - share[0], len(a[0]), kw.get("least")))
        return out
    monkeypatch.setattr(core, "_best_spots", spy)
    rects = {f"R{k}": (k * 400, 0, k * 400 + 330, 290) for k in range(5)}
    reg, rooms, info = _rect_rooms(rects, FLOOR_SCALE)
    kw = dict(spacing_m=1.0, per_room=10, edge_margin_m=0.5)
    avoid = [[x0 + 165, 145] for (x0, _y0, _x1, _y1) in rects.values()]
    alone, _ = ev.plan_targets(reg, info, rooms, avoid_px=avoid, **kw)
    calls.clear()
    plan, _ = ev.plan_targets(reg, info, rooms, avoid_px=avoid, visited_px=[t["px"] for t in alone], **kw)
    first = [c for c in calls if c[0]]
    rest = [c for c in calls if not c[0]]
    assert len(first) == 5 and rest and all(c[4] is not None for c in rest)
    left = budget
    for k, (_inf, given, spent, _n, _least) in enumerate(first):
        assert given == max(left, 0) // (5 - k)
        left -= spent
    step = sum(n * kw["per_room"] + 8 * n + 2 for _i, _g, _s, n, _l in calls)
    assert sum(c[2] for c in calls) <= 2 * budget + step
    by_room = {z: sum(1 for t in plan if t["zone"] == z) for z in rects}
    assert all(by_room[z] >= sum(1 for t in alone if t["zone"] == z) for z in rects)


def test_a_search_out_of_budget_falls_back_on_what_the_room_gets_without_earlier_stops():
    # Three spots on a line, the deepest in the middle 0.8 m from the others:
    # its plain spread is the middle alone, while the two ends, 1.6 m apart,
    # are what the room gets without earlier stops. No budget to search: the
    # room keeps those two.
    core = sys.modules["bps_survey_core"]
    cands = [(2.0, (180.0, 100.0), (0, 0)), (1.0, (100.0, 100.0), (0, 0)), (1.0, (260.0, 100.0), (0, 0))]
    near, fresh = [40.0, 40.0, 40.0], [False, False, False]
    got, _cut = core._best_spots(cands, near, fresh, 100.0, 1.0, 3, [0, 1, 2], [0], [0], least=[1, 2])
    assert sorted(got) == [1, 2]
    got, _cut = core._best_spots(cands, near, fresh, 100.0, 1.0, 3, [0, 1, 2], [0], [0])
    assert got == [0]


def test_the_search_spends_nothing_on_sets_too_small_to_keep(monkeypatch):
    # 4.2 m x 4.9 m, eight spots 1.5 m apart, the last run on its standard
    # eight: five new is the best any eight have here (a full search proves
    # it). On a tight budget, cutting every branch the packing bound says
    # can't reach eight spots leaves enough of it to find four; spending it
    # on those branches too finds two.
    monkeypatch.setattr(sys.modules["bps_survey_core"], "SURVEY_PLAN_BUDGET", 200_000)
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 336, 392)}, FLOOR_SCALE)
    kw = dict(spacing_m=1.5, per_room=8, edge_margin_m=0.25)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[t["px"] for t in standard], **kw)
    assert len(plan) == len(standard) == 8
    assert sum(t["new"] for t in plan) >= 4 and all(t["cut"] for t in plan)


@pytest.mark.parametrize("rect,spacing,new,cut", [
    # 3.8 m x 5 m, eight spots 1.5 m apart: five new, found in budget only
    # because the bound counts what fits of the new candidates still left.
    ((0, 0, 304, 400), 1.5, 5, None),
    # 5.9 m x 2.6 m at 1.25 m: the same bound lets the search finish, so the
    # plan doesn't say it ran out.
    ((0, 0, 472, 208), 1.25, 3, False),
])
def test_the_bound_counts_only_the_new_spots_that_still_fit(rect, spacing, new, cut):
    reg, rooms, info = _rect_rooms({"Den": rect}, FLOOR_SCALE)
    kw = dict(spacing_m=spacing, per_room=8, edge_margin_m=0.25)
    standard, _ = ev.plan_targets(reg, info, rooms, **kw)
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[t["px"] for t in standard], **kw)
    assert len(plan) >= len(standard) and sum(t["new"] for t in plan) == new
    if cut is not None:
        assert not any(t["cut"] for t in plan)


@pytest.mark.parametrize("spacing", [0.0, -1.0, float("nan")])
def test_a_spacing_of_nothing_never_plans_a_spot_twice(spacing):
    # The CLI takes a spacing of 0 or less, or NaN, which keeps the chosen
    # spots in the pool: with earlier stops over all but one corner, the
    # room must still get distinct spots, not that corner four times.
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 400, 320)}, FLOOR_SCALE)
    kw = dict(spacing_m=spacing, per_room=4, edge_margin_m=0.75)
    earlier = [(x, y) for x in range(0, 440, 40) for y in range(0, 360, 40) if x > 120 or y > 120]
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=earlier, **kw)
    assert len(plan) == 4 and len({tuple(t["px"]) for t in plan}) == 4
    # Nor once the new ones run out and every other candidate sits right on
    # an earlier stop: a 1.75 m x 3.75 m nook has nine, in a column.
    reg, rooms, info = _rect_rooms({"Nook": (0, 0, 140, 300)}, FLOOR_SCALE)
    kw = dict(spacing_m=spacing, per_room=8, edge_margin_m=0.75)
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=[(70, 170), (70, 190), (70, 210), (70, 230)], **kw)
    assert len(plan) == 8 and len({tuple(t["px"]) for t in plan}) == 8
    assert sum(t["new"] for t in plan) == 2


def test_a_room_with_nothing_new_never_reads_as_cut(monkeypatch):
    # With earlier stops every metre over it no spot can be new, so a search
    # out of budget can't have missed one: the plan doesn't say it ran out.
    # Nor does a plan with no earlier stops, which never searches.
    reg, rooms, info = _rect_rooms({"Den": (0, 0, 304, 304)}, FLOOR_SCALE)
    kw = dict(spacing_m=1.5, per_room=5, edge_margin_m=0.75)
    assert not any(t["cut"] for t in ev.plan_targets(reg, info, rooms, **kw)[0])
    monkeypatch.setattr(sys.modules["bps_survey_core"], "SURVEY_PLAN_BUDGET", 1)
    grid = [(x, y) for x in range(0, 320, 80) for y in range(0, 320, 80)]
    plan, _ = ev.plan_targets(reg, info, rooms, visited_px=grid, **kw)
    assert plan and not any(t["new"] or t["cut"] for t in plan)


@pytest.mark.parametrize("away,near_m,new", [(0.996, 0.99, False), (1.0, 1.0, True), (1.004, 1.0, True)])
def test_near_m_never_rounds_a_spot_up_to_new(away, near_m, new):
    # A 1.75 m square room has one spot, in its middle: 0.875 m from the
    # walls, the only candidate past the 0.75 m margin.
    reg, rooms, info = _rect_rooms({"Nook": (0, 0, 140, 140)}, FLOOR_SCALE)
    plan, _ = ev.plan_targets(reg, info, rooms, spacing_m=1.5, per_room=2, edge_margin_m=0.75,
                              visited_px=[(70 + away * FLOOR_SCALE, 70)])
    assert [t["px"] for t in plan] == [[70.0, 70.0]]
    assert plan[0]["near_m"] == near_m and plan[0]["new"] is new


def _gap_m(t, pts):
    return min(math.hypot(t["px"][0] - p[0], t["px"][1] - p[1]) for p in pts) / FLOOR_SCALE


def test_new_spots_keep_a_metre_from_earlier_stops():
    reg, rooms = _survey_reg()
    info = _survey_floor()
    first, _ = ev.plan_targets(reg, info, rooms, spacing_m=1.5, per_room=2, edge_margin_m=0.75)
    earlier = [t["px"] for t in first]
    second, skipped = ev.plan_targets(reg, info, rooms, spacing_m=1.5, per_room=2, edge_margin_m=0.75,
                                      visited_px=earlier)
    assert not skipped and len(second) == len(first) == 4
    assert [t["label"] for t in second] == [t["label"] for t in first]   # labels per room, as ever
    for t in second:
        assert t["new"] is True and t["near_m"] >= ev.SURVEY_NEW_SPOT_M == 1.0
        assert t["near_m"] == pytest.approx(_gap_m(t, earlier), abs=0.006)
        assert ev.zone_for_point(info["zones"], t["px"]) == t["zone"] and t["edge_m"] >= 0.75
    for zone in ("Kitchen", "Salon"):
        a, b = [t for t in second if t["zone"] == zone]
        assert _gap_m(a, [b["px"]]) >= 1.5
    # Earlier stops in the Salon move the Salon's spots; the Kitchen keeps its
    # deepest spot (its second only leans away from the Salon's stops, as
    # distance on the plan doesn't stop at walls).
    salon_only = [p for p, t in zip(earlier, first) if t["zone"] == "Salon"]
    third, _ = ev.plan_targets(reg, info, rooms, spacing_m=1.5, per_room=2, edge_margin_m=0.75,
                               visited_px=salon_only)
    assert [t for t in third if t["zone"] == "Kitchen"][0]["px"] == \
        [t for t in first if t["zone"] == "Kitchen"][0]["px"]
    assert all(t["new"] and _gap_m(t, salon_only) >= 1.0 for t in third)


def test_runs_that_each_plan_new_spots_cover_the_room_before_any_repeats():
    reg, rooms = _survey_reg()
    info = _survey_floor()
    earlier, rounds = [], []
    while True:
        plan, _ = ev.plan_targets(reg, info, rooms, spacing_m=1.5, per_room=2, edge_margin_m=0.75,
                                  visited_px=earlier)
        if not all(t["new"] for t in plan):
            break
        rounds.append(plan)
        earlier += [t["px"] for t in plan]
        assert len(rounds) < 20
    # Every spot of every round is a metre from every other one, and the
    # spacing from the others of its own round.
    assert len(rounds) >= 2
    for i, p in enumerate(earlier):
        others = earlier[:i] + earlier[i + 1:]
        assert min(math.hypot(p[0] - q[0], p[1] - q[1]) for q in others) / FLOOR_SCALE >= 1.0
    for plan in rounds:
        for zone in ("Kitchen", "Salon"):
            a, b = [t for t in plan if t["zone"] == zone]
            assert _gap_m(a, [b["px"]]) >= 1.5
    # The same rooms always got planned: a fourth repeat of the old plan
    # would have put 4 runs on 4 spots.
    assert len(earlier) == 4 * len(rounds)


def test_a_room_with_no_new_spot_left_still_gets_its_spots():
    reg, rooms = _survey_reg()
    info = _survey_floor()
    # Earlier stops every metre over the Kitchen: no spot there is a metre from all of them.
    earlier = [(40 + 80 * i, 40 + 80 * j) for i in range(6) for j in range(4)]
    plan, _ = ev.plan_targets(reg, info, rooms, spacing_m=1.5, per_room=2, edge_margin_m=0.75,
                              visited_px=earlier)
    kitchen = [t for t in plan if t["zone"] == "Kitchen"]
    salon = [t for t in plan if t["zone"] == "Salon"]
    assert len(kitchen) == 2 and len(salon) == 2
    assert all(t["new"] is False and t["near_m"] < 1.0 for t in kitchen)
    assert all(t["new"] is True for t in salon)
    a, b = kitchen
    assert _gap_m(a, [b["px"]]) >= 1.5                   # still apart from each other
    # The first is the candidate farthest from every earlier stop. Candidates
    # sit on the 0.25 m grid (10 px in), at least 0.75 m (60 px) from the walls.
    grid = [(10 + 20 * i, 10 + 20 * j) for i in range(24) for j in range(16)]
    inside = [p for p in grid if 60 <= p[0] <= 420 and 60 <= p[1] <= 260]
    best = max(min(math.hypot(p[0] - q[0], p[1] - q[1]) for q in earlier) for p in inside)
    assert a["near_m"] == pytest.approx(best / FLOOR_SCALE, abs=0.006)
    assert _gap_m(a, earlier) == pytest.approx(best / FLOOR_SCALE)


def test_plan_svg_draws_the_earlier_stops():
    import xml.dom.minidom
    info = _survey_floor()
    svg = ev.plan_svg(info, [{"label": "x-1", "px": [100, 100]}], dock_px=(50, 50),
                      earlier_px=[(200, 200), [300.5, 100]])
    doc = xml.dom.minidom.parseString(svg)
    grey = [c for c in doc.getElementsByTagName("circle") if c.getAttribute("fill") == "#9e9e9e"]
    assert [(c.getAttribute("cx"), c.getAttribute("cy")) for c in grey] == [("200.0", "200.0"),
                                                                            ("300.5", "100.0")]


def test_tour_order_untangles_a_crossing():
    import itertools
    pts = [(3500, 4500), (1500, 6000), (7500, 2000), (1000, 1000), (0, 6000), (8500, 4500)]
    start = (0, 0)

    def length(seq):
        r = [start] + list(seq) + [start]
        return sum(math.hypot(r[i + 1][0] - r[i][0], r[i + 1][1] - r[i][1]) for i in range(len(r) - 1))
    best = min(length(p) for p in itertools.permutations(pts))   # 25683 mm
    tour = ev.order_targets([{"label": str(i), "mm": p} for i, p in enumerate(pts)], start)
    # Nearest-neighbour alone gives 30526 mm here; 2-opt has to find the best.
    assert length([t["mm"] for t in tour]) == pytest.approx(best)


def test_frame_drift_detects_a_remapped_robot():
    reg, rooms = _survey_reg()
    assert ev.frame_drift_m(reg, rooms) == pytest.approx(0.0)
    moved = {k: {**v, "x0": v["x0"] + 800, "x1": v["x1"] + 800} for k, v in rooms.items()}
    assert ev.frame_drift_m(reg, moved) == pytest.approx(0.8)
    assert ev.frame_drift_m(reg, {}) is None


def test_plan_svg_is_well_formed_and_escaped():
    import xml.dom.minidom
    info = _survey_floor()
    info["zones"][0]["name"] = "Kids' <room> & co"
    svg = ev.plan_svg(info, [{"label": "x-1", "px": [100, 100]}], dock_px=(50, 50))
    xml.dom.minidom.parseString(svg)


class FakeRobot:
    """A Roborock on a simulated clock. It leaves the dock `depart_s` after a
    go-to, drives at `speed` mm/s, and stops `idle`. `script` can override the
    status at given simulated times. Async, like the real links: sleep()
    advances the clock and then yields to the event loop, so a test can
    cancel the drive between two steps. `stop_at` asks for a stop (the
    panel's button) at that simulated time: the next sleep raises it once."""

    def __init__(self, dock=(0.0, 0.0), speed=300.0, depart_s=6.0, battery=90.0,
                 refuse=False, never_arrive=False, script=None, drop_home=0, fail_reads=0,
                 stop_at=None):
        self.t = 0.0
        self.pos = list(dock)
        self.dock = dock
        self.speed, self.depart_s = speed, depart_s
        self.battery_level = battery
        self.refuse, self.never_arrive = refuse, never_arrive
        self.script = script or {}
        self.status_now = "charging"
        self.target = None
        self.sent_at = None
        self.commands = []
        self.offset = 0.0
        self.drop_home = drop_home      # this many return_to_base calls are lost
        self.fail_reads = fail_reads    # this many position reads fail
        self.entities = ev.robot_entities("vacuum.q")
        self.stop_at = stop_at
        self.stop_requested = False
        self.stops_raised = 0

    # clock
    def now(self):
        return self.t

    def ha_now(self):
        return self.t + 1000.0

    async def sleep(self, s):
        self._advance(s)
        await asyncio.sleep(0)
        if self.stop_at is not None and self.t >= self.stop_at:
            self.stop_at, self.stop_requested = None, True
        if self.stop_requested:
            # The stop latch: raised once, then cleared, like the HA link's.
            self.stop_requested = False
            self.stops_raised += 1
            raise ev.SurveyAbort("stopped", "stopped from the panel")

    def _advance(self, s):
        end = self.t + s
        while self.t < end:
            step = min(1.0, end - self.t)
            self.t += step
            if self.target is not None and self.status_now in ("charging", "going_to_target",
                                                                "idle", "charger_disconnected"):
                if self.t - self.sent_at >= self.depart_s:
                    if self.never_arrive:
                        self.status_now = "going_to_target"
                        continue
                    dx, dy = self.target[0] - self.pos[0], self.target[1] - self.pos[1]
                    dist = math.hypot(dx, dy)
                    if dist <= self.speed * step:
                        self.pos = list(self.target)
                        self.target = None
                        self.status_now = "idle"
                    else:
                        self.pos[0] += dx / dist * self.speed * step
                        self.pos[1] += dy / dist * self.speed * step
                        self.status_now = "going_to_target"
            if self.status_now == "returning_home" and self.t - self.sent_at >= 20:
                self.status_now, self.pos = "charging", list(self.dock)

    # HA
    async def state(self, key):
        # script: {from_t: (key, value)} holds from then on, or
        #         {from_t: (key, value, until_t)} holds for a window only.
        for when, entry in sorted(self.script.items()):
            k, value = entry[0], entry[1]
            until = entry[2] if len(entry) > 2 else float("inf")
            if k == key and when <= self.t < until:
                return value
        if key == "status":
            return self.status_now
        if key == "error":
            return "none"
        if key == "battery":
            return str(self.battery_level)
        return {"cleaning": "off", "mop_drying": "off", "dock_error": "ok"}.get(key)

    async def battery(self):
        return ev._state_number(await self.state("battery"))

    async def position(self):
        self.commands.append("position")
        if self.fail_reads:
            self.fail_reads -= 1
            raise RuntimeError("Home Assistant answered 500: map fetch failed")
        return tuple(self.pos)

    async def goto(self, mm):
        self.commands.append(("goto", tuple(mm)))
        if self.refuse:
            return
        self.target, self.sent_at = tuple(mm), self.t

    async def stop(self):
        self.commands.append("stop")
        self.target = None
        self.status_now = "idle"

    async def go_home(self):
        self.commands.append("go_home")
        if self.drop_home:
            self.drop_home -= 1
            return
        self.target, self.sent_at, self.status_now = None, self.t, "returning_home"


def _opts(**kw):
    reg, _ = _survey_reg()
    base = dict(tracker="tag", height=0.1, dwell=90.0, settle=30.0, max_minutes=90.0,
                home_battery=35.0, reg=reg)
    base.update(kw)
    return types.SimpleNamespace(**base)


TARGETS = [{"label": "kitchen-1", "zone": "Kitchen", "mm": [3000, 2000]},
           {"label": "salon-1", "zone": "Salon", "mm": [8000, 2000]}]


def _drive(robot, targets=TARGETS, heard=lambda t0, t1: 50, **kw):
    out, said = [], []
    ended, counts = asyncio.run(ev.drive_survey(robot, targets, tuple(robot.dock), _opts(**kw),
                                                out.append, said.append, heard))
    return ended, counts, out, said


def test_survey_happy_path_keeps_every_stop_and_goes_home():
    robot = FakeRobot()
    ended, counts, stops, _ = _drive(robot)
    assert ended == "all spots done" and counts == {"kept": 2, "invalid": 0, "rejected": 0}
    assert [s["label"] for s in stops] == ["kitchen-1", "salon-1"]
    assert all(s["valid"] and s["source"] == "robot-goto" for s in stops)
    assert stops[0]["robot_mm_a"] == [3000, 2000] and stops[0]["miss_m"] == 0.0
    assert stops[0]["t1"] - stops[0]["t0"] >= 90
    assert robot.commands[-1] == "go_home"
    sent = {c[0] if isinstance(c, tuple) else c for c in robot.commands}
    assert sent <= {"goto", "position", "go_home", "stop"}, "never vacuum.start"


def test_a_fault_ends_the_survey_and_sends_nothing_more():
    robot = FakeRobot(script={10.0: ("status", "error")})
    ended, counts, stops, _ = _drive(robot)
    assert "reports error" in ended
    assert "go_home" not in robot.commands and "stop" not in robot.commands


def test_someone_else_taking_the_robot_ends_the_survey_quietly():
    robot = FakeRobot(script={12.0: ("status", "segment_cleaning")})
    ended, counts, stops, _ = _drive(robot)
    assert "segment_cleaning" in ended
    assert robot.commands.count(("goto", (3000, 2000))) == 1
    assert "go_home" not in robot.commands


def test_a_spot_it_never_reaches_is_stopped_and_two_in_a_row_end_it():
    robot = FakeRobot(never_arrive=True)
    ended, counts, stops, _ = _drive(robot)
    assert robot.commands.count("stop") == 2
    assert "timed out" in ended and robot.commands[-1] == "go_home"
    assert all(s["timed_out"] for s in stops)


def test_two_refused_spots_end_it():
    robot = FakeRobot(refuse=True)
    ended, counts, _, _ = _drive(robot)
    assert counts["rejected"] == 2 and "refused two spots" in ended
    assert "go_home" not in robot.commands, "it never left the dock: nothing to send home"


def test_a_silent_tag_twice_ends_it():
    robot = FakeRobot()
    ended, counts, stops, _ = _drive(robot, heard=lambda t0, t1: 0)
    assert "tag still on" in ended
    assert [s["reason"] for s in stops] == ["tag not heard (0 fixes from BPS)"] * 2


def test_a_robot_that_moves_mid_stop_is_not_kept():
    robot = FakeRobot(script={70.0: ("status", "going_to_target", 75.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert stops[0]["valid"] is False and "moved" in stops[0]["reason"]


def test_low_battery_ends_it_and_goes_home():
    robot = FakeRobot(battery=30.0)
    ended, counts, stops, _ = _drive(robot)
    assert "battery" in ended and stops == [] and robot.commands == []


def test_an_interrupt_still_sends_it_home():
    robot = FakeRobot()

    def boom(t0, t1):
        raise KeyboardInterrupt
    ended, counts, stops, _ = _drive(robot, heard=boom)
    assert ended == "interrupted" and robot.commands[-1] == "go_home"


def _preflight(robot, **kw):
    reg, rooms = _survey_reg()
    opts = types.SimpleNamespace(ignore_dock_error=False, min_battery=60, allow_autocal=False,
                                 allow_night=False)
    for k, v in kw.items():
        setattr(opts, k, v)
    import datetime as dt
    layout = {"auto_calibration": kw.pop("autocal", False)}
    plan = {"registration": ev.registration_fingerprint(reg)}
    return asyncio.run(ev.survey_preflight(robot, opts, layout, reg, rooms, plan,
                                           dt.datetime(2026, 12, 20, 14, 0)))


def test_preflight_passes_a_docked_ready_robot():
    assert _preflight(FakeRobot()) == ([], [])


@pytest.mark.parametrize("script, needle", [
    ({0.0: ("status", "idle")}, "start on its dock"),
    ({0.0: ("error", "robot_trapped")}, "robot_trapped"),
    ({0.0: ("dock_error", "water_empty")}, "water_empty"),
    ({0.0: ("cleaning", "on")}, "cleaning job"),
    ({0.0: ("mop_drying", "on")}, "drying the mops"),
    ({0.0: ("battery", "40")}, "battery at 40%"),
])
def test_preflight_refuses(script, needle):
    problems, _ = _preflight(FakeRobot(script=script))
    assert any(needle in p for p in problems), problems


def test_preflight_dock_error_can_be_waived_and_autocal_refused():
    problems, notes = _preflight(FakeRobot(script={0.0: ("dock_error", "water_empty")}),
                                 ignore_dock_error=True)
    assert problems == [] and any("water_empty" in n for n in notes)
    robot = FakeRobot()
    reg, rooms = _survey_reg()
    import datetime as dt
    opts = types.SimpleNamespace(ignore_dock_error=False, min_battery=60, allow_autocal=False,
                                 allow_night=False)
    plan = {"registration": ev.registration_fingerprint(reg)}
    problems, _ = asyncio.run(ev.survey_preflight(robot, opts, {"auto_calibration": True}, reg, rooms,
                                                  plan, dt.datetime(2026, 12, 20, 14, 0)))
    assert any("auto calibration" in p for p in problems)
    problems, _ = asyncio.run(ev.survey_preflight(robot, opts, {}, reg, rooms, plan,
                                                  dt.datetime(2026, 12, 20, 23, 0)))
    assert any("night" in p for p in problems)
    problems, _ = asyncio.run(ev.survey_preflight(robot, opts, {}, reg, rooms, {"registration": "other"},
                                                  dt.datetime(2026, 12, 20, 14, 0)))
    assert any("another registration" in p for p in problems)


def test_a_brief_idle_mid_trip_is_not_an_arrival():
    # Roborocks show "idle" for a few seconds mid-job; arriving needs it held.
    # A 9 m trip takes ~30 s, so a 4 s idle at 12-16 s is mid-way.
    far = [{"label": "far-1", "zone": "Salon", "mm": [9000, 0]}]
    robot = FakeRobot(script={12.0: ("status", "idle", 16.0)})
    ended, counts, stops, _ = _drive(robot, targets=far)
    assert stops[0]["valid"], stops[0]["reason"]
    assert stops[0]["robot_mm_a"] == [9000, 0], "read A only once it really arrived"


def test_stops_lost_to_movement_are_not_a_missing_tag():
    # Two stops spoilt by the robot moving: not kept, but the survey goes on.
    robot = FakeRobot(script={60.0: ("status", "going_to_target", 64.0),
                              150.0: ("status", "going_to_target", 154.0)})
    ended, counts, stops, _ = _drive(robot)
    assert [s["valid"] for s in stops] == [False, False]
    assert ended == "all spots done"


def test_preflight_refuses_a_remapped_robot():
    reg, rooms = _survey_reg()
    moved = {k: {**v, "x0": v["x0"] + 800, "x1": v["x1"] + 800} for k, v in rooms.items()}
    import datetime as dt
    opts = types.SimpleNamespace(ignore_dock_error=False, min_battery=60, allow_autocal=False,
                                 allow_night=False)
    problems, _ = asyncio.run(ev.survey_preflight(FakeRobot(), opts, {}, reg, moved,
                                                  {"registration": ev.registration_fingerprint(reg)},
                                                  dt.datetime(2026, 12, 20, 14, 0)))
    assert any("moved 0.80 m" in p for p in problems), problems


# --- survey review regressions ------------------------------------------------------
def test_a_person_pausing_the_robot_is_a_takeover():
    # The survey never pauses; a pause mid-trip is a person (or the robot itself).
    robot = FakeRobot(script={15.0: ("status", "paused")})
    ended, counts, stops, _ = _drive(robot, targets=[{"label": "far-1", "zone": "Salon", "mm": [9000, 0]}])
    assert "paused" in ended and stops == []
    assert robot.commands == [("goto", (9000, 0))], "nothing sent after the pause"


def test_a_dropped_return_to_base_is_sent_again():
    robot = FakeRobot(drop_home=1)
    ended, counts, stops, said = _drive(robot, targets=TARGETS[:1])
    assert robot.commands.count("go_home") == 2 and "  docked." in said


def test_a_mop_wash_before_leaving_is_not_a_refusal():
    # The dock washes for 100 s before the robot leaves: longer than the 75 s
    # departure window, but it isn't ignoring us.
    robot = FakeRobot(depart_s=100.0, script={1.0: ("status", "washing_the_mop", 100.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert counts == {"kept": 1, "invalid": 0, "rejected": 0}, ended


class _FlakyReads(FakeRobot):
    """Position reads fail ("Something went wrong creating the map") while
    failing(n, t) says so; n counts the reads from 1."""

    def __init__(self, failing, **kw):
        super().__init__(**kw)
        self.failing, self.reads, self.read_times = failing, 0, []

    async def position(self):
        self.reads += 1
        self.read_times.append(self.t)
        if self.failing(self.reads, self.t):
            self.commands.append("position")
            raise RuntimeError("Something went wrong creating the map")
        return await super().position()


# Without failures a two-spot run reads: arrival 1, end 1, arrival 2, end 2.
# A read that never comes back is tried 8 times: at 0, 20, 50, 95, 155, 215,
# 275 and 335 s after the first failure (the next would be past 360 s).
READ_TRIES = 8


def test_failed_position_reads_are_retried_further_apart_until_one_works():
    robot = _FlakyReads(lambda n, t: n <= 3)
    ended, counts, stops, said = _drive(robot, targets=TARGETS[:1])
    assert ended == "all spots done" and counts["kept"] == 1, ended
    gaps = [b - a for a, b in zip(robot.read_times, robot.read_times[1:4])]
    assert gaps == [20.0, 30.0, 45.0]
    assert sum("trying again for up to 6 min" in s for s in said) == 1
    assert stops[0]["valid"] and "single_read" not in stops[0]


def test_two_failed_reads_no_longer_end_the_survey():
    robot = FakeRobot(fail_reads=2)
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert ended == "all spots done" and counts["kept"] == 1


def test_a_read_that_never_comes_back_costs_the_spot_not_the_survey():
    robot = _FlakyReads(lambda n, t: n <= READ_TRIES)
    ended, counts, stops, said = _drive(robot)
    assert ended == "all spots done", ended
    assert counts == {"kept": 1, "invalid": 1, "rejected": 0}
    assert [s["label"] for s in stops] == ["salon-1"] and stops[0]["valid"]
    assert any(s.startswith("  kitchen-1: couldn't read the robot's position when it arrived "
                            f"({READ_TRIES} tries over 6 min)") and s.endswith("skipped")
               for s in said), said
    tries = robot.read_times[:READ_TRIES]
    assert tries[-1] - tries[0] == 335.0
    assert robot.commands[-1] == "go_home"


def test_two_spots_in_a_row_with_no_position_end_it_and_send_it_home():
    robot = _FlakyReads(lambda n, t: True)
    ended, counts, stops, _ = _drive(robot)
    assert ended == "couldn't read the robot's position at two spots in a row"
    assert counts == {"kept": 0, "invalid": 2, "rejected": 0} and stops == []
    assert robot.commands[-1] == "go_home"


def test_one_unread_spot_between_good_ones_doesnt_add_up():
    # kitchen-1 is lost, salon-1 kept, then kitchen-1-again lost: never two in a row.
    targets = TARGETS + [{**TARGETS[0], "label": "kitchen-1-again"}]
    robot = _FlakyReads(lambda n, t: n <= READ_TRIES or READ_TRIES + 2 < n <= 2 * READ_TRIES + 2)
    ended, counts, stops, _ = _drive(robot, targets=targets)
    assert ended == "all spots done" and counts == {"kept": 1, "invalid": 2, "rejected": 0}


def test_a_failed_end_read_keeps_a_still_stop_on_its_arrival_read():
    robot = _FlakyReads(lambda n, t: 2 <= n <= READ_TRIES + 1)
    ended, counts, stops, said = _drive(robot)
    assert ended == "all spots done" and counts["kept"] == 2
    first = stops[0]
    assert first["valid"] and first["single_read"] is True and first["reason"] is None
    assert first["robot_mm_b"] is None and first["moved_m"] is None
    reg = _opts().reg
    assert first["truth_px"] == pytest.approx(list(ev.apply_registration(reg, first["robot_mm_a"])))
    assert any("kept on its arrival read" in s for s in said)
    assert "single_read" not in stops[1]


def test_a_failed_end_read_after_a_status_gap_is_not_kept():
    # The status went unread for 6 s mid-stop: with no end read to back it,
    # the arrival read can't stand for the stop.
    robot = _FlakyReads(lambda n, t: 2 <= n <= READ_TRIES + 1,
                        script={60.0: ("status", "unavailable", 66.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert counts == {"kept": 0, "invalid": 1, "rejected": 0}
    assert not stops[0]["valid"] and "status went unread" in stops[0]["reason"]
    assert "single_read" not in stops[0]


def test_a_status_blip_with_both_reads_still_keeps_the_stop():
    robot = _FlakyReads(lambda n, t: False, script={60.0: ("status", "unavailable", 66.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert stops[0]["valid"] and "single_read" not in stops[0]


def test_a_fault_while_a_read_is_retried_ends_it_sending_nothing():
    robot = _FlakyReads(lambda n, t: True, script={100.0: ("status", "error")})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert "reports error" in ended and "reading its position" in ended
    assert "go_home" not in robot.commands


def test_someone_taking_the_robot_while_a_read_is_retried_ends_it_quietly():
    robot = _FlakyReads(lambda n, t: True, script={100.0: ("status", "paused")})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert "'paused'" in ended and "go_home" not in robot.commands


def test_no_status_while_a_read_is_retried_is_waited_out():
    # An outage: no status for 4 minutes, longer than the 2 minutes a drive
    # tolerates, but a read being retried waits it out.
    robot = _FlakyReads(lambda n, t: n <= 5, script={45.0: ("status", "unavailable", 285.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert ended == "all spots done" and counts["kept"] == 1, ended


def test_a_stop_pressed_while_a_read_is_retried_ends_it_once_and_sends_it_home():
    robot = _FlakyReads(lambda n, t: True, stop_at=70.0)
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert ended == "stopped from the panel" and robot.stops_raised == 1
    assert robot.commands[-1] == "go_home"


def test_a_spot_not_set_off_for_whose_read_fails_is_skipped():
    # The robot ignores the go-to and no read works: nothing to tell where it
    # is, so the spot is skipped; it never left its dock, so nothing goes home.
    robot = _FlakyReads(lambda n, t: True, refuse=True)
    ended, counts, stops, said = _drive(robot)
    assert ended == "couldn't read the robot's position at two spots in a row"
    assert counts == {"kept": 0, "invalid": 2, "rejected": 0}
    assert any("checking whether it moved" in s and s.endswith("skipped") for s in said)
    assert "go_home" not in robot.commands


def test_an_unknown_start_gets_the_longest_time_limit():
    robot = FakeRobot(never_arrive=True)
    said = []
    outcome, end_mm, _reason = asyncio.run(ev.drive_target(
        robot, TARGETS[0], None, _opts(), lambda row: None, said.append, None))
    assert any("still going after 600 s" in s for s in said), said
    assert outcome.startswith("timed_out+")


def test_read_position_gives_up_after_its_budget():
    robot = _FlakyReads(lambda n, t: True, script={0.0: ("status", "idle")})
    with pytest.raises(ev.PositionUnread, match=r"when starting \(2 tries\)"):
        asyncio.run(ev._read_position(robot, "starting", budget_s=30.0))
    assert robot.read_times == [0.0, 20.0]


class _SlowReads(_FlakyReads):
    """Each read takes `read_s` (a cloud map fetch: ~10 s when it fails)."""

    def __init__(self, *a, read_s=5.0, **kw):
        super().__init__(*a, **kw)
        self.read_s = read_s

    async def position(self):
        self._advance(self.read_s)
        return await super().position()


def test_an_outage_ridden_out_by_a_read_isnt_held_against_the_stop():
    # The status goes missing right after the go-to, so the robot is never
    # seen leaving; the "did it move" read needs 4 tries, and the status is
    # back long before it works. One blip at the first poll of the stop must
    # not read as "2 minutes without a status".
    robot = _SlowReads(lambda n, t: n <= 3, script={1.0: ("status", "unavailable", 100.0),
                                                    186.0: ("status", "unavailable", 194.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert ended == "all spots done" and counts["kept"] == 1, ended


def test_after_a_timed_out_leg_the_same_outage_is_ridden_out():
    robot = _SlowReads(lambda n, t: n <= 3, never_arrive=True,
                       script={139.0: ("status", "unavailable", 160.0),
                               278.0: ("status", "unavailable", 292.0)})
    outcome, end_mm, reason = asyncio.run(ev.drive_target(
        robot, TARGETS[0], robot.dock, _opts(), lambda row: None, lambda s: None, None))
    assert outcome.startswith("timed_out+"), (outcome, reason)


def _first_end_read_t():
    dry = _FlakyReads(lambda n, t: False)
    _drive(dry)
    return dry.read_times[1]        # [arrival 1, end 1, arrival 2, end 2]


def test_a_robot_docked_by_someone_during_a_read_retry_is_a_takeover():
    # Someone sends it home just as the stop ends; the trip is shorter than
    # the retry's waits, so the polls only ever see it on its dock. Out at a
    # spot that is a takeover: nothing more is sent, least of all a go-to.
    t_end = _first_end_read_t()
    robot = _FlakyReads(lambda n, t: 2 <= n <= READ_TRIES + 1,
                        script={t_end + 1: ("status", "returning_home", t_end + 16),
                                t_end + 16: ("status", "charging")})
    ended, counts, stops, _ = _drive(robot)
    assert "'charging'" in ended and "reading its position when the stop ended" in ended
    gotos = [c for c in robot.commands if isinstance(c, tuple)]
    assert len(gotos) == 1 and "go_home" not in robot.commands


def test_a_late_go_to_seen_during_a_read_retry_is_not_a_takeover():
    # An outage hides the departure: the go-to was delivered and the robot
    # crawls there while the "did it move" read is retried. Travelling is
    # what it should be doing: the run goes on and the robot goes home.
    robot = _FlakyReads(lambda n, t: t < 130.0, speed=20.0,
                        script={1.0: ("status", "unavailable", 100.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert "going_to_target" not in ended and robot.commands[-1] == "go_home", ended


def test_a_dock_still_busy_during_a_read_retry_is_not_a_takeover():
    robot = _FlakyReads(lambda n, t: t < 330.0, refuse=True,
                        script={1.0: ("status", "washing_the_mop", 340.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert "washing_the_mop" not in ended and robot.commands[-1] == "go_home", ended


def test_a_lost_end_read_doesnt_save_a_stop_spoilt_otherwise():
    t_end = _first_end_read_t()
    # It moved during the stop:
    robot = _FlakyReads(lambda n, t: 2 <= n <= READ_TRIES + 1,
                        script={t_end - 30: ("status", "going_to_target", t_end - 25)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert not stops[0]["valid"] and stops[0]["reason"] == "the robot moved during the stop"
    assert "single_read" not in stops[0]
    # BPS didn't hear the tag:
    robot = _FlakyReads(lambda n, t: 2 <= n <= READ_TRIES + 1)
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1], heard=lambda t0, t1: 0)
    assert not stops[0]["valid"] and stops[0]["reason"].startswith("tag not heard")


class _ParksShort(_FlakyReads):
    """Stops 0.4 m short of every spot, as a real robot does."""

    async def goto(self, mm):
        await super().goto((mm[0] - 400.0, mm[1]))


def test_a_single_read_stop_is_where_the_robot_was_not_where_it_was_sent():
    robot = _ParksShort(lambda n, t: 2 <= n <= READ_TRIES + 1)
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    first = stops[0]
    assert first["single_read"] and first["robot_mm_a"] != first["target_mm"]
    reg = _opts().reg
    assert first["truth_px"] == pytest.approx(list(ev.apply_registration(reg, first["robot_mm_a"])))


THREE = TARGETS + [{"label": "hall-1", "zone": "Hall", "mm": [5000, 6000]}]


class _DropsSecondGoto(_FlakyReads):
    """Drives to the first spot; the second go-to is swallowed (it stays put,
    as when the cloud drops it). On read `docked_at`, someone sends the robot
    home from the app: FakeRobot docks it 20 s later."""

    def __init__(self, *a, docked_at=None, **kw):
        super().__init__(*a, **kw)
        self.gotos, self.docked_at = 0, docked_at

    async def goto(self, mm):
        self.gotos += 1
        if self.gotos == 2:
            self.commands.append(("goto", tuple(mm)))
            return
        await super().goto(mm)

    async def position(self):
        if self.reads + 1 == self.docked_at:
            self.target, self.sent_at, self.status_now = None, self.t, "returning_home"
        return await super().position()


def test_a_robot_docked_mid_retry_after_setting_off_from_a_spot_is_a_takeover():
    # Reads 1-2 are spot 1's; 3.. are the "did it move" read for spot 2,
    # set off from spot 1 (mid-house). The send-home lands between retries
    # (20 s and then 60 s apart), so the polls only see it on its dock.
    for fails, docked_at in (((3, 4), 3), ((3, 7), 7)):
        robot = _DropsSecondGoto(lambda n, t, f=fails: f[0] <= n <= f[1], docked_at=docked_at)
        ended, counts, stops, _ = _drive(robot, targets=THREE)
        gotos = [c for c in robot.commands if isinstance(c, tuple)]
        assert "checking whether it moved" in ended and "'charging'" in ended, ended
        assert len(gotos) == 2 and "go_home" not in robot.commands, robot.commands


def test_the_same_send_home_while_its_departure_is_watched_is_a_takeover():
    class Watched(_DropsSecondGoto):
        async def goto(self, mm):
            await super().goto(mm)
            if self.gotos == 2:
                self.target, self.sent_at, self.status_now = None, self.t, "returning_home"
    robot = Watched(lambda n, t: False)
    ended, counts, stops, _ = _drive(robot, targets=THREE)
    assert "returning_home" in ended
    assert len([c for c in robot.commands if isinstance(c, tuple)]) == 2


class _SentHomeUnseen(_DropsSecondGoto):
    """Spot 2's go-to (from spot 1, mid-house) is dropped and someone sends
    the robot home from the app; its status is unavailable for the 40 s it
    takes to dock, so "returning_home" is never seen."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.blind = None

    async def goto(self, mm):
        await super().goto(mm)
        if self.gotos == 2:
            self.target, self.sent_at, self.status_now = None, self.t, "returning_home"
            self.blind = (self.t, self.t + 40)

    async def state(self, key):
        if key == "status" and self.blind and self.blind[0] <= self.t < self.blind[1]:
            return "unavailable"
        return await super().state(key)


def test_docked_by_someone_else_is_a_takeover_however_it_is_first_seen():
    # Seen by the departure loop (the first read works) or by a read's
    # retries (it fails once): either way spot 3's go-to never goes out.
    for failing in (lambda n, t: False, lambda n, t: n == 3):
        robot = _SentHomeUnseen(failing)
        ended, counts, stops, _ = _drive(robot, targets=THREE)
        gotos = [c for c in robot.commands if isinstance(c, tuple)]
        assert "'charging'" in ended and len(gotos) == 2, (ended, gotos)
        assert "go_home" not in robot.commands


def test_a_dock_reseat_while_sat_on_the_dock_is_not_a_takeover():
    # The Qrevo re-seats on its contacts: charging -> docking -> charging.
    robot = _FlakyReads(lambda n, t: n <= 3, refuse=True,
                        script={90.0: ("status", "docking", 130.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert "docking" not in ended, ended
    assert ev._classify("docking") == "dock_busy"


def test_where_drive_target_says_the_robot_is():
    def run(robot):
        return asyncio.run(ev.drive_target(robot, TARGETS[0], robot.dock, _opts(),
                                           lambda row: None, lambda s: None, lambda a, b: 50))
    # Kept on its arrival read alone: still there.
    outcome, end_mm, _ = run(_FlakyReads(lambda n, t: 2 <= n <= READ_TRIES + 1))
    assert outcome == "kept" and end_mm == (3000, 2000)
    # No end read and a status gap: not known.
    outcome, end_mm, _ = run(_FlakyReads(lambda n, t: 2 <= n <= READ_TRIES + 1,
                                         script={60.0: ("status", "unavailable", 66.0)}))
    assert outcome == "invalid" and end_mm is None
    # No arrival read: the spot is lost, and where it is isn't known.
    outcome, end_mm, _ = run(_FlakyReads(lambda n, t: True))
    assert outcome == "unread" and end_mm is None


def test_a_timed_out_leg_whose_read_never_comes_back():
    robot = _FlakyReads(lambda n, t: True, never_arrive=True)
    outcome, end_mm, reason = asyncio.run(ev.drive_target(
        robot, TARGETS[0], robot.dock, _opts(), lambda row: None, lambda s: None, None))
    assert outcome == "timed_out+unread" and end_mm is None
    assert reason == "couldn't read where it stopped"


def _cli_drive(tmp_path, monkeypatch, capsys, states, fail_reads=1, extra=None, linking=None,
               spots=1):
    import argparse
    layout = {"floor": [
        {"name": "F", "scale": 0.04, "zones": [],
         "receivers": [{"entity_id": "rx_a", "cords": {"x": 0, "y": 0}},
                       {"entity_id": "rx_b", "cords": {"x": 10, "y": 0}}]},
        # No scale: BPS doesn't solve with this floor's receivers.
        {"name": "Attic", "scale": None, "zones": [],
         "receivers": [{"entity_id": "rx_attic", "cords": {"x": 5, "y": 5}}]}],
        "tracker_heights": {"tag": 0.1}}

    class Link:
        def __init__(self, *a, **k):
            self.t, self.reads = 0.0, 0

        def now(self):
            return self.t

        def ha_now(self):
            return self.t

        async def sleep(self, s):
            self.t += s

        async def state(self, key):
            return "charging" if key == "status" else "none"

        async def position(self):
            self.reads += 1
            if self.reads <= fail_reads:
                raise RuntimeError("Something went wrong creating the map")
            return (0.0, 0.0)

    (tmp_path / "reg.json").write_text(json.dumps({"floor": "F"}))
    (tmp_path / "plan.json").write_text(json.dumps({
        "targets": [{"label": f"s{i + 1}", "mm": [1, 1]} for i in range(spots)],
        "dock_mm": [0, 0]}))
    monkeypatch.setattr(ev, "_token", lambda a: "t")
    monkeypatch.setattr(ev, "_fetch_layout", lambda b, t: layout)
    monkeypatch.setattr(ev, "_map_rooms", lambda *a: {})
    monkeypatch.setattr(ev, "_ha_clock_offset", lambda b, t: 0.0)
    monkeypatch.setattr(ev, "RobotLink", Link)

    async def preflight(*a):
        return [], []
    monkeypatch.setattr(ev, "survey_preflight", preflight)
    monkeypatch.setattr(ev, "_get", lambda url, tok: [{"ent": "tag"}] if url.endswith("/cords")
                        else (linking or {"placed": []}) if url.endswith("/scanner_linking")
                        else states)
    monkeypatch.setattr("builtins.input", lambda prompt="": "no")
    args = argparse.Namespace(**{
        "url": "http://ha", "reg": str(tmp_path / "reg.json"), "plan": str(tmp_path / "plan.json"),
        "max_targets": None, "map_entity": None, "revisit": False, "robot": "vacuum.q",
        "position_service": None, "tracker": "tag", "height": 0.1, "dwell": 60.0, "yes": False,
        **(extra or {})})
    rc = ev.cmd_survey_drive(args)
    return rc, capsys.readouterr()


def test_cli_drive_warns_about_unheard_receivers_and_retries_the_dock_read(tmp_path, monkeypatch,
                                                                           capsys):
    states = [{"entity_id": "sensor.tag_distance_to_old_a",
               "attributes": {"friendly_name": "Tag Distance to Rx A"}},
              {"entity_id": "sensor.tag_distance_to_rx_b", "attributes": {}},
              {"entity_id": "sensor.phone_distance_to_rx_a", "attributes": {}}]
    rc, out = _cli_drive(tmp_path, monkeypatch, capsys, states)
    warn = [line for line in out.out.splitlines() if line.startswith("warning:")]
    assert len(warn) == 1 and warn[0].startswith("warning: rx_a:") and "old_a" in warn[0], out
    assert "couldn't read the robot's position" not in out.err, out.err
    assert "About to drive" in out.out and rc == 1        # declined at the prompt
    # Two failed dock reads: refused before anything is asked.
    rc, out = _cli_drive(tmp_path, monkeypatch, capsys, states, fail_reads=2)
    assert rc == 1 and "couldn't read the robot's position when starting (2 tries)" in out.err
    assert "About to drive" not in out.out


def test_cli_drive_counts_a_receiver_bps_reads_through_its_probes_identity(tmp_path, monkeypatch,
                                                                          capsys):
    # The tag's rx_a sensor kept the probe's old name; BPS 2.6.0 reads it.
    states = [{"entity_id": "sensor.tag_distance_to_old_a", "attributes": {}},
              {"entity_id": "sensor.tag_distance_to_rx_b", "attributes": {}},
              {"entity_id": "sensor.phone_distance_to_rx_a", "attributes": {}}]
    linking = {"placed": [{"entity_id": "rx_a", "sensors": [
        {"device": "phone", "entity_id": "sensor.phone_distance_to_rx_a", "state": "3.0"},
        {"device": "tag", "entity_id": "sensor.tag_distance_to_old_a", "via": "identity",
         "replaced": False, "state": "2.0"}]}]}
    rc, out = _cli_drive(tmp_path, monkeypatch, capsys, states, linking=linking)
    assert not [line for line in out.out.splitlines() if line.startswith("warning:")], out.out
    assert "note: rx_a: BPS reads sensor.tag_distance_to_old_a for it" in out.out, out.out


def test_the_recorder_samples_what_bps_reads():
    sensors = {"sensor.tag_distance_to_salon": ("tag", "salon"),
               "sensor.tag_distance_to_salon_2": ("tag", "salon_2"),
               "sensor.tag_distance_to_hall": ("tag", "hall")}
    links_ = {"tag": {"salon": "sensor.tag_distance_to_salon_2"},
              "phone": {"hall": "sensor.phone_distance_to_old_hall"}}   # not recorded
    assert ev._apply_identity_links(sensors, links_) == {
        "sensor.tag_distance_to_salon_2": ("tag", "salon"),
        "sensor.tag_distance_to_hall": ("tag", "hall")}
    assert ev._apply_identity_links(sensors, {}) == sensors


def test_the_recorder_opens_on_the_sensors_bps_reads(tmp_path, monkeypatch):
    states = [{"entity_id": "sensor.tag_distance_to_salon", "attributes": {}},
              {"entity_id": "sensor.tag_distance_to_salon_2", "attributes": {}}]
    view = {"placed": [{"entity_id": "salon", "sensors": [
        {"device": "tag", "entity_id": "sensor.tag_distance_to_salon_2", "via": "identity"}]}]}
    monkeypatch.setattr(ev, "_fetch_scales", lambda b, t: {})
    monkeypatch.setattr(ev, "_fetch_layout", lambda b, t: {"floor": []})
    monkeypatch.setattr(ev, "_get", lambda url, tok: view if url.endswith("/scanner_linking")
                        else states)
    rec = ev.Recorder("http://ha", "t", str(tmp_path / "r.jsonl"), 1.0, ["tag"], offset=0.0).open()
    try:
        assert rec.sensors == {"sensor.tag_distance_to_salon_2": ("tag", "salon")}
    finally:
        rec.fh.close()


def test_identity_links_from_the_debug_view(monkeypatch):
    view = {"placed": [
        {"entity_id": "salon", "sensors": [
            {"device": "tag", "entity_id": "sensor.tag_distance_to_salon_2", "via": "identity"},
            {"device": "phone", "entity_id": "sensor.phone_distance_to_salon"}]},
        {"entity_id": "hall", "sensors": "junk"}, "junk"]}
    monkeypatch.setattr(ev, "_get", lambda url, tok: view)
    assert ev._identity_links("http://ha", "t") == {"tag": {"salon": "sensor.tag_distance_to_salon_2"}}

    def broken(url, tok):
        raise OSError("no route")
    monkeypatch.setattr(ev, "_get", broken)
    assert ev._identity_links("http://ha", "t") == {}
    monkeypatch.setattr(ev, "_get", lambda url, tok: None)       # an older BPS: 404
    assert ev._identity_links("http://ha", "t") == {}


def test_cli_drive_takes_its_time_limit_from_the_plan(tmp_path, monkeypatch, capsys):
    # One spot at 60 s: (60 + 120) / 60 + 15 = 18 minutes.
    states = [{"entity_id": "sensor.tag_distance_to_rx_a", "attributes": {}},
              {"entity_id": "sensor.tag_distance_to_rx_b", "attributes": {}}]
    _rc, out = _cli_drive(tmp_path, monkeypatch, capsys, states)
    assert "about 2 minutes, then back to the dock (no new spot after 18 minutes; the one under " \
        "way finishes)" in out.out, out.out
    _rc, out = _cli_drive(tmp_path, monkeypatch, capsys, states, extra={"max_minutes": 45.0})
    assert "(no new spot after 45 minutes;" in out.out, out.out


def test_the_parser_leaves_the_time_limit_to_the_plan():
    args = ev.build_parser().parse_args([
        "survey", "drive", "--url", "u", "--plan", "p", "--reg", "r", "--robot", "vacuum.q",
        "--tracker", "tag", "--out", "o", "--stops-out", "s"])
    assert args.max_minutes is None


@pytest.mark.parametrize("extra, want", [
    ({"max_targets": 1, "revisit": True}, (2, 21.0)),     # what's driven: 2 * 180 s + 15 min
    ({"dwell": 30000.0}, (3, 360.0)),                    # the cap
    ({"max_minutes": 45.0}, (3, 45.0)),                  # your own
])
def test_cli_drive_hands_the_plans_time_limit_to_the_drive(tmp_path, monkeypatch, capsys,
                                                           extra, want):
    states = [{"entity_id": "sensor.tag_distance_to_rx_a", "attributes": {}},
              {"entity_id": "sensor.tag_distance_to_rx_b", "attributes": {}}]
    seen = []

    class Rec:
        def __init__(self, *a, **k):
            pass

        def open(self):
            return self

        def run(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    async def drive(link, targets, dock_mm, opts, emit, log, heard=None, counts=None):
        seen.append((len(targets), opts.max_minutes))
        return "all spots done", counts
    monkeypatch.setattr(ev, "Recorder", Rec)
    monkeypatch.setattr(ev, "drive_survey", drive)
    rc, out = _cli_drive(tmp_path, monkeypatch, capsys, states, spots=3, extra={
        "yes": True, "out": str(tmp_path / "rec.jsonl"), "stops_out": str(tmp_path / "s.jsonl"),
        "sensors": None, **extra})
    assert rc == 0 and seen == [want], out


def test_the_night_rule_holds_for_the_whole_run():
    import datetime as dt
    reg, rooms = _survey_reg()
    plan = {"registration": ev.registration_fingerprint(reg)}

    def preflight(hour, minute, allow_night=False, max_minutes=187.0, dwell=120.0):
        opts = types.SimpleNamespace(ignore_dock_error=False, min_battery=60, allow_autocal=False,
                                     allow_night=allow_night, max_minutes=max_minutes, dwell=dwell)
        problems, notes = asyncio.run(ev.survey_preflight(
            FakeRobot(), opts, {}, reg, rooms, plan, dt.datetime(2026, 12, 20, hour, minute)))
        return problems, notes, opts.max_minutes
    # Started at 20:30: no new spot after 22:00, 90 minutes on.
    problems, notes, limit = preflight(20, 30)
    assert problems == [] and limit == 90.0
    assert "no new spot is started after 22:00, 90 minutes from now (--allow-night to go on)" in notes
    assert preflight(12, 0)[2] == 187.0                    # ends long before the night
    assert preflight(20, 30, allow_night=True)[2] == 187.0
    # Too late for a single spot (120 s dwell + 120 s): refused, not a run that ends at once.
    problems, _notes, _limit = preflight(21, 57)
    assert any("nearly 22:00" in p and "--allow-night to run anyway" in p for p in problems)
    assert preflight(21, 56)[0] == [] and preflight(21, 56)[2] == 4.0
    # A caller with no limit (the record step): nothing to cap.
    problems, notes, limit = preflight(20, 30, max_minutes=None)
    assert problems == [] and limit is None and not any("22:00" in n for n in notes)


# --------------------------------------------------------------------------- #
# The run's time limit follows the plan
# --------------------------------------------------------------------------- #
def test_the_time_limit_grows_with_the_spots_and_the_dwell():
    # The run that hit the old flat 90 minutes: 43 spots at 120 s.
    assert ev.survey_time_limit(43, 120) == 187.0          # 43 * 240 s + 15 min
    assert ev.survey_time_limit(7, 90) == 40.0              # 24.5 + 15, rounded up
    assert ev.survey_time_limit(0, 90) == 15.0
    assert ev.survey_time_limit(200, 600) == ev.SURVEY_LIMIT_CAP_MIN == 360.0
    assert ev.survey_time_limit(200, 600, cap=None) == 2415.0      # 200 * 720 s + 15 min
    assert ev.survey_estimate_minutes(43, 120) == pytest.approx(150.5)     # 43 * 210 s
    last = 0.0
    for spots in range(1, 120):
        for dwell in (60.0, 90.0, 120.0, 300.0, 600.0):
            limit = ev.survey_time_limit(spots, dwell, cap=None)
            # A run at the estimate's pace (dwell + 90 s a spot) never hits it,
            # with the slack for failed map reads to spare.
            assert limit >= ev.survey_estimate_minutes(spots, dwell) + ev.SURVEY_LIMIT_SLACK_MIN
            # Nor does one at the pace my four runs actually went at
            # (dwell + 55 s typical, + 95 s at their 90th percentile).
            assert limit * 60 >= spots * (dwell + 95.0)
        assert limit >= last
        last = limit


def test_read_position_watches_the_status_its_caller_allows():
    robot = _FlakyReads(lambda n, t: True, script={0.0: ("status", "charging")})
    with pytest.raises(ev.SurveyAbort, match="'charging'"):
        asyncio.run(ev._read_position(robot, "the stop ended", allowed=("stopped", "travel")))
    robot = _FlakyReads(lambda n, t: n == 1, script={0.0: ("status", "charging")})
    assert asyncio.run(ev._read_position(robot, "starting")) == (0.0, 0.0)


# --------------------------------------------------------------------------- #
# Receiver links: which placed receivers BPS hears a tracker through
# --------------------------------------------------------------------------- #
def _sensor(eid, name=None, scanner=None, disabled_by=None):
    return {"entity_id": eid, "name": name, "scanner": scanner, "disabled_by": disabled_by}


def test_bermuda_scanner_key():
    assert ev.bermuda_scanner_key("dev1_AA:BB:CC:01:02:03_range") == "aa:bb:cc:01:02:03"
    assert ev.bermuda_scanner_key("dev1_aa:bb:cc:01:02:03_range_raw") == "aa:bb:cc:01:02:03"
    assert ev.bermuda_scanner_key("uuid_1_2_aa:bb_range") == "aa:bb"
    assert ev.bermuda_scanner_key("dev1_range") is None          # no scanner part
    assert ev.bermuda_scanner_key("dev1_area_last_seen") is None
    assert ev.bermuda_scanner_key(None) is None


def test_a_linked_receiver_is_not_reported():
    sensors = [_sensor("sensor.tag_distance_to_rx_a", "Distance to Rx A")]
    assert ev.receiver_links("tag", ["rx_a"], sensors) == []


def test_an_old_name_sensor_is_found_by_its_scanner():
    sensors = [
        _sensor("sensor.phone_distance_to_bermuda_a", "Distance to Bermuda A", "k1"),
        # The tag's sensor kept the scanner's old name; its name moved on.
        _sensor("sensor.tag_distance_to_esphome_a", "Distance to Bermuda A", "k1"),
        _sensor("sensor.tag_distance_to_esphome_b", "Distance to Esphome B", "k2"),
    ]
    links = ev.receiver_links("tag", ["bermuda_a"], sensors)
    assert links == [{"receiver": "bermuda_a", "expected": "sensor.tag_distance_to_bermuda_a",
                      "kind": "renamed", "sensor": "sensor.tag_distance_to_esphome_a",
                      "disabled_by": None, "unmatched": False, "offline": False, "live": False}]


def test_the_scanner_key_beats_a_look_alike_name():
    sensors = [
        _sensor("sensor.phone_distance_to_bermuda_a", "Distance to Bermuda A", "k1"),
        _sensor("sensor.tag_distance_to_esphome_a", "Distance to Bermuda A", "k9"),
    ]
    links = ev.receiver_links("tag", ["bermuda_a"], sensors)
    assert links[0]["kind"] == "missing" and links[0]["unmatched"] is False


def test_with_no_scanner_keys_the_name_finds_it():
    # The command line: friendly names, no unique ids.
    sensors = [
        _sensor("sensor.phone_distance_to_bermuda_a", "Maxi phone Distance to Bermuda A"),
        _sensor("sensor.tag_distance_to_esphome_a", "Calibration tag Distance to Bermuda A"),
    ]
    links = ev.receiver_links("tag", ["bermuda_a"], sensors)
    assert links[0]["kind"] == "renamed" and links[0]["sensor"] == "sensor.tag_distance_to_esphome_a"
    # No other tracker has one either: the receiver's own name still matches.
    links = ev.receiver_links("tag", ["bermuda_a"], sensors[1:])
    assert links[0]["kind"] == "renamed"


def test_a_disabled_sensor_is_reported():
    sensors = [_sensor("sensor.tag_distance_to_rx_a", "Distance to Rx A", "k1", "integration")]
    links = ev.receiver_links("tag", ["rx_a"], sensors)
    assert links[0]["kind"] == "disabled" and links[0]["disabled_by"] == "integration"
    assert links[0]["sensor"] == "sensor.tag_distance_to_rx_a"


def test_an_old_name_sensor_that_is_disabled_says_so_and_an_enabled_one_wins():
    sensors = [
        _sensor("sensor.phone_distance_to_rx_a", "Distance to Rx A", "k1"),
        _sensor("sensor.tag_distance_to_old_a", "Distance to Rx A", "k1", "integration"),
    ]
    links = ev.receiver_links("tag", ["rx_a"], sensors)
    assert links[0]["kind"] == "renamed" and links[0]["disabled_by"] == "integration"
    sensors.append(_sensor("sensor.tag_distance_to_older_a", "Distance to Rx A", "k1"))
    links = ev.receiver_links("tag", ["rx_a"], sensors)
    assert links[0]["sensor"] == "sensor.tag_distance_to_older_a" and links[0]["disabled_by"] is None


def test_a_sensor_named_after_another_placed_receiver_is_not_offered():
    sensors = [
        _sensor("sensor.phone_distance_to_rx_a", "Distance to Rx A", "k1"),
        _sensor("sensor.tag_distance_to_rx_b", "Distance to Rx A", "k1"),
    ]
    links = ev.receiver_links("tag", ["rx_a", "rx_b"], sensors)
    assert [(f["receiver"], f["kind"]) for f in links] == [("rx_a", "missing")]


def test_missing_and_unmatched():
    sensors = [_sensor("sensor.phone_distance_to_rx_a", "Distance to Rx A", "k1")]
    links = ev.receiver_links("tag", ["rx_a", "rx_ghost"], sensors)
    assert [(f["receiver"], f["kind"], f["unmatched"]) for f in links] == [
        ("rx_a", "missing", False), ("rx_ghost", "missing", True)]


def test_the_unfiltered_twin_is_its_own_tracker():
    sensors = [
        _sensor("sensor.tag_distance_to_rx_a", "Distance to Rx A", "k1"),
        _sensor("sensor.tag_unfiltered_distance_to_old_a", "Unfiltered Distance to Rx A", "k1"),
    ]
    assert ev.receiver_links("tag", ["rx_a"], sensors) == []
    links = ev.receiver_links("tag_unfiltered", ["rx_a"], sensors)
    assert links[0]["kind"] == "renamed"
    assert links[0]["sensor"] == "sensor.tag_unfiltered_distance_to_old_a"


def test_with_a_scanner_key_but_nothing_to_match_it_the_name_still_finds_it():
    # The tag is the only tracker with a sensor for this scanner: no key to
    # compare with, so the scanner's name in the sensor's name decides.
    sensors = [_sensor("sensor.tag_distance_to_esphome_a", "Distance to Bermuda A", "k1")]
    links = ev.receiver_links("tag", ["bermuda_a"], sensors)
    assert links[0]["kind"] == "renamed" and links[0]["sensor"] == "sensor.tag_distance_to_esphome_a"


def _dev(eid, name, scanner, device, live=True, disabled_by=None):
    return {"entity_id": eid, "name": name, "scanner": scanner, "device": device, "live": live,
            "disabled_by": disabled_by}


def test_a_sensor_left_over_from_a_replaced_probe_is_the_wrong_scanner():
    # The salon probe got a new board (scanner k2). The tag's salon sensor is
    # the old board's, dead; Bermuda named the new one salon_2.
    sensors = [_dev("sensor.tag_distance_to_salon", "Distance to Salon", "k1", "tag", live=False),
               _dev("sensor.tag_unfiltered_distance_to_salon", "Unfiltered Distance to Salon",
                    "k1", "tag", live=False),
               _dev("sensor.tag_distance_to_salon_2", "Distance to Salon", "k2", "tag"),
               _dev("sensor.phone_distance_to_salon", "Distance to Salon", "k2", "phone")]
    links = ev.receiver_links("tag", ["salon"], sensors)
    assert [(f["kind"], f["sensor"]) for f in links] == [("wrong_scanner",
                                                          "sensor.tag_distance_to_salon_2")]


def test_a_name_given_to_another_probe_is_the_wrong_scanner_not_linked():
    # Probe k1 was 'salon' and is now 'kitchen'; new probe k2 took 'salon'.
    # The tag's sensors predate both: salon is k1's, kitchen has none.
    sensors = [_dev("sensor.tag_distance_to_salon", "Distance to Kitchen", "k1", "tag"),
               _dev("sensor.tag_unfiltered_distance_to_salon", "Unfiltered Distance to Kitchen",
                    "k1", "tag"),
               _dev("sensor.tag_distance_to_salon_2", "Distance to Salon", "k2", "tag"),
               _dev("sensor.phone_distance_to_salon", "Distance to Salon", "k2", "phone"),
               _dev("sensor.phone_distance_to_kitchen", "Distance to Kitchen", "k1", "phone")]
    kinds = {f["receiver"]: (f["kind"], f["sensor"])
             for f in ev.receiver_links("tag", ["salon", "kitchen"], sensors)}
    assert kinds["salon"] == ("wrong_scanner", "sensor.tag_distance_to_salon_2")
    assert kinds["kitchen"][0] == "missing"


def test_a_linked_receiver_with_matching_keys_stays_quiet():
    sensors = [_dev("sensor.tag_distance_to_salon", "Distance to Salon", "k1", "tag"),
               _dev("sensor.tag_unfiltered_distance_to_salon", "Unfiltered Distance to Salon",
                    "k1", "tag"),
               _dev("sensor.phone_distance_to_salon", "Distance to Salon", "k1", "phone"),
               # A dead leftover of an old board on the phone proves nothing.
               _dev("sensor.phone_distance_to_salon_old", "Distance to Salon", "k0", "phone",
                    live=False)]
    assert ev.receiver_links("tag", ["salon"], sensors) == []
    assert ev.receiver_links("tag_unfiltered", ["salon"], sensors) == []


def test_a_receiver_whose_sensors_are_all_dead_is_offline_not_a_tag_gap():
    sensors = [_dev("sensor.phone_distance_to_closet", "Distance to Closet", "k5", "phone",
                    live=False),
               _dev("sensor.tag_distance_to_salon", "Distance to Salon", "k1", "tag")]
    links = ev.receiver_links("tag", ["closet", "salon"], sensors)
    assert [(f["receiver"], f["kind"], f["offline"], f["unmatched"]) for f in links] == [
        ("closet", "missing", True, False)]
    # One working sensor elsewhere: Bermuda just hasn't made the tag's.
    sensors.append(_dev("sensor.watch_distance_to_closet", "Distance to Closet", "k5", "watch"))
    links = ev.receiver_links("tag", ["closet", "salon"], sensors)
    assert links[0]["offline"] is False
    # Only a disabled one elsewhere (no state, so no say): not offline either.
    sensors[-1] = _dev("sensor.watch_distance_to_closet", "Distance to Closet", "k5", "watch",
                       live=None, disabled_by="user")
    sensors[0] = _dev("sensor.phone_distance_to_closet", "Distance to Closet", "k5", "phone",
                      live=None, disabled_by="user")
    links = ev.receiver_links("tag", ["closet", "salon"], sensors)
    assert links[0]["kind"] == "missing" and links[0]["offline"] is False


def test_a_disabled_sensor_elsewhere_doesnt_make_a_linked_one_wrong():
    sensors = [_dev("sensor.tag_distance_to_salon", "Distance to Salon", "k1", "tag"),
               _dev("sensor.phone_distance_to_salon", "Distance to Salon", "k9", "phone",
                    live=None, disabled_by="user")]
    assert ev.receiver_links("tag", ["salon"], sensors) == []


def test_a_dead_leftover_key_doesnt_pick_the_old_boards_sensor():
    # Renamed AND replaced: the old board's key lives on only in dead sensors,
    # the tag's old-name sensor for the NEW board is what to rename.
    sensors = [_dev("sensor.phone_distance_to_salon", "Distance to Salon", "k2", "phone"),
               _dev("sensor.watch_distance_to_salon", "Distance to Salon", "k1", "watch",
                    live=False),
               _dev("sensor.tag_distance_to_a_salon_board", "Distance to Salon", "k1", "tag",
                    live=False),
               _dev("sensor.tag_distance_to_esp_salon", "Distance to Salon", "k2", "tag")]
    links = ev.receiver_links("tag", ["salon"], sensors)
    assert links[0]["kind"] == "renamed" and links[0]["sensor"] == "sensor.tag_distance_to_esp_salon"


def test_a_dead_sensor_with_a_new_boards_sibling_offers_it_without_asserting_a_swap():
    # Every tracker predates the swap: after a restart the old board's
    # sensors are restored placeholders, and the new board's are salon_2,
    # disabled as Bermuda makes every distance sensor.
    sensors = [_dev("sensor.tag_distance_to_salon", "Distance to Salon", "k1", "tag", live=False),
               _dev("sensor.tag_distance_to_salon_2", "Distance to Salon", "k2", "tag",
                    live=None, disabled_by="integration"),
               _dev("sensor.phone_distance_to_salon", "Distance to Salon", "k1", "phone",
                    live=False),
               _dev("sensor.phone_distance_to_salon_2", "Distance to Salon", "k2", "phone",
                    live=None, disabled_by="integration"),
               _dev("sensor.tag_distance_to_hall", "Distance to Hall", "k3", "tag")]
    [f] = ev.receiver_links("tag", ["salon", "hall"], sensors)
    # Dead either way: an offline probe looks just the same. The new
    # board's sensor is offered for "if it was replaced".
    assert (f["kind"], f["sensor"], f["disabled_by"], f["live"]) == (
        "dead", "sensor.tag_distance_to_salon_2", "integration", False)
    said = ev._link_warning(f)
    assert said.startswith("salon: sensor.tag_distance_to_salon is unavailable") \
        and "if this probe's board was replaced" in said and "salon_2" in said, said
    # Enabled by hand: same finding, nothing to enable.
    for s in sensors:
        if s["entity_id"].endswith("_salon_2"):
            s.update(live=True, disabled_by=None)
    [f] = ev.receiver_links("tag", ["salon", "hall"], sensors)
    assert (f["kind"], f["sensor"], f["disabled_by"]) == (
        "dead", "sensor.tag_distance_to_salon_2", None)


def test_a_probe_offline_since_the_restart_is_dead_and_offline():
    sensors = [_dev("sensor.tag_distance_to_closet", "Distance to Closet", "k5", "tag", live=False),
               _dev("sensor.phone_distance_to_closet", "Distance to Closet", "k5", "phone",
                    live=False),
               _dev("sensor.tag_distance_to_salon", "Distance to Salon", "k1", "tag")]
    links = ev.receiver_links("tag", ["closet", "salon"], sensors)
    assert [(f["receiver"], f["kind"], f["offline"]) for f in links] == [("closet", "dead", True)]
    # Another tracker still hears it: only the tag's is gone.
    sensors[1]["live"] = True
    [f] = ev.receiver_links("tag", ["closet", "salon"], sensors)
    assert (f["kind"], f["offline"]) == ("dead", False)
    # A dead sensor of the SAME scanner under another name is no way out.
    sensors.append(_dev("sensor.tag_distance_to_old_closet", "Distance to Closet", "k5", "tag",
                        live=True))
    [f] = ev.receiver_links("tag", ["closet", "salon"], sensors)
    assert f["kind"] == "dead"


def test_a_tag_not_seen_since_the_restart_gets_no_dead_findings():
    sensors = [_dev("sensor.tag_distance_to_closet", "Distance to Closet", "k5", "tag", live=False),
               _dev("sensor.tag_distance_to_salon", "Distance to Salon", "k1", "tag", live=False),
               _dev("sensor.phone_distance_to_closet", "Distance to Closet", "k5", "phone")]
    assert ev.receiver_links("tag", ["closet", "salon"], sensors) == []


def test_a_live_wrong_scanner_is_marked_live():
    sensors = [_dev("sensor.tag_distance_to_salon", "Distance to Kitchen", "k1", "tag"),
               _dev("sensor.tag_distance_to_salon_2", "Distance to Salon", "k2", "tag"),
               _dev("sensor.phone_distance_to_salon", "Distance to Salon", "k2", "phone")]
    [f] = ev.receiver_links("tag", ["salon"], sensors)
    assert (f["kind"], f["live"]) == ("wrong_scanner", True)
    said = ev._link_warning(f)
    assert "its distances are placed at salon" in said and "salon_2" in said, said


def test_cli_wording_doesnt_blame_the_probe_for_what_the_tag_lacks():
    leftover = {"entity_id": "sensor.oldphone_distance_to_closet", "state": "unavailable",
                "attributes": {"restored": True, "friendly_name": "Old phone Distance to Closet"}}
    # The tag's own closet sensor is disabled (so absent over REST).
    states = [leftover, {"entity_id": "sensor.tag_distance_to_salon", "state": "2.4",
                         "attributes": {"friendly_name": "Tag Distance to Salon"}}]
    [f] = ev.receiver_links("tag", ["closet", "salon"], ev._states_distance_entries(states))
    said = ev._link_warning(f)
    assert "no such sensor, or it is disabled" in said and "is the probe online?" in said, said
    # The probe now reports as Hall closet: the tag hears it under that name.
    states = [leftover, {"entity_id": "sensor.tag_distance_to_hall_closet", "state": "2.4",
                         "attributes": {"friendly_name": "Tag Distance to Hall closet"}}]
    [f] = ev.receiver_links("tag", ["closet"], ev._states_distance_entries(states))
    assert "no such sensor, or it is disabled" in ev._link_warning(f)
    # The tag's own is the placeholder: say so.
    states = [{"entity_id": "sensor.tag_distance_to_closet", "state": "unavailable",
               "attributes": {"restored": True}},
              {"entity_id": "sensor.tag_distance_to_salon", "state": "2.4", "attributes": {}}]
    [f] = ev.receiver_links("tag", ["closet", "salon"], ev._states_distance_entries(states))
    said = ev._link_warning(f)
    assert said.startswith("closet: sensor.tag_distance_to_closet is unavailable") \
        and "is the probe online?" in said, said


def test_a_dead_sensor_never_gets_a_board_swap_asserted():
    # A board tried once under the same name (k2, since removed) left
    # salon_2 entries; the phone (around) has only a placeholder for k2, so
    # Bermuda doesn't know k2 today: it's no candidate.
    sensors = [_dev("sensor.tag_distance_to_salon", "Distance to Salon", "k1", "tag", live=False),
               _dev("sensor.tag_distance_to_salon_2", "Distance to Salon", "k2", "tag",
                    live=None, disabled_by="integration"),
               _dev("sensor.phone_distance_to_salon", "Distance to Salon", "k1", "phone",
                    live=False),
               _dev("sensor.phone_distance_to_salon_2", "Distance to Salon", "k2", "phone",
                    live=False),
               _dev("sensor.phone_distance_to_hall", "Distance to Hall", "k3", "phone"),
               _dev("sensor.tag_distance_to_hall", "Distance to Hall", "k3", "tag")]
    [f] = ev.receiver_links("tag", ["salon", "hall"], sensors)
    assert (f["kind"], f["sensor"], f["offline"]) == ("dead", "sensor.tag_distance_to_salon", True)
    # Replaced twice (k1 -> k2 -> k3): the current board's is offered, not the gone one's.
    sensors.append(_dev("sensor.tag_distance_to_salon_3", "Distance to Salon", "k3b", "tag",
                        live=None, disabled_by="integration"))
    [f] = ev.receiver_links("tag", ["salon", "hall"], sensors)
    assert (f["kind"], f["sensor"]) == ("dead", "sensor.tag_distance_to_salon_3")


def test_a_sensor_the_user_disabled_is_no_new_board():
    # The swap was fixed by hand long ago: the old board's sensor renamed
    # out of the way and disabled. Today the probe is just offline.
    sensors = [_dev("sensor.tag_distance_to_salon", "Distance to Salon", "k2", "tag", live=False),
               _dev("sensor.tag_distance_to_salon_old", "Distance to Salon", "k1", "tag",
                    live=None, disabled_by="user"),
               _dev("sensor.tag_distance_to_hall", "Distance to Hall", "k3", "tag")]
    [f] = ev.receiver_links("tag", ["salon", "hall"], sensors)
    assert (f["kind"], f["sensor"]) == ("dead", "sensor.tag_distance_to_salon")


def test_a_dead_sensor_borrows_no_name_from_another_scanners_sensor():
    # k7 was 'Salon' when the phone joined, now 'Kitchen' (unplaced); the
    # phone's sensor kept the salon id. Today's salon (k1) is offline.
    sensors = [_dev("sensor.tag_distance_to_salon", "Distance to Salon", "k1", "tag", live=False),
               _dev("sensor.tag_distance_to_kitchen", "Distance to Kitchen", "k7", "tag"),
               _dev("sensor.phone_distance_to_salon", "Distance to Kitchen", "k7", "phone",
                    live=None, disabled_by="integration"),
               _dev("sensor.tag_distance_to_hall", "Distance to Hall", "k3", "tag")]
    [f] = ev.receiver_links("tag", ["salon", "hall"], sensors)
    assert (f["kind"], f["sensor"]) == ("dead", "sensor.tag_distance_to_salon"), f
    # The same over REST (no scanner keys): only names to go by.
    states = [{"entity_id": "sensor.tag_distance_to_salon", "state": "unavailable",
               "attributes": {"restored": True, "friendly_name": "Tag Distance to Salon"}},
              {"entity_id": "sensor.tag_distance_to_kitchen", "state": "3.1",
               "attributes": {"friendly_name": "Tag Distance to Kitchen"}},
              {"entity_id": "sensor.phone_distance_to_salon", "state": "4.0",
               "attributes": {"friendly_name": "Phone Distance to Kitchen"}},
              {"entity_id": "sensor.tag_distance_to_hall", "state": "2.4",
               "attributes": {"friendly_name": "Tag Distance to Hall"}}]
    [f] = ev.receiver_links("tag", ["salon", "hall"], ev._states_distance_entries(states))
    said = ev._link_warning(f)
    assert f["kind"] == "dead" and "kitchen" not in said, (f, said)


def test_bermuda_device_key():
    assert ev.bermuda_device_key("Dev1_AA:BB:CC:01:02:03_range") == "dev1"
    assert ev.bermuda_device_key("uuid_1_2_aa:bb_range_raw") == "uuid_1_2"
    assert ev.bermuda_device_key("dev1_area_last_seen") is None


def test_cli_link_entries_and_wording():
    states = [{"entity_id": "sensor.tag_distance_to_old_a",
               "attributes": {"friendly_name": "Tag Distance to Rx A"}, "state": "2.1"},
              {"entity_id": "sensor.robo_battery", "attributes": {}, "state": "90"},
              {"entity_id": "sensor.phone_distance_to_rx_a", "attributes": None, "state": "3"}]
    entries = ev._states_distance_entries(states)
    assert [e["entity_id"] for e in entries] == ["sensor.tag_distance_to_old_a",
                                                 "sensor.phone_distance_to_rx_a"]
    links = ev.receiver_links("tag", ["rx_a", "rx_b"], entries)
    said = [ev._link_warning(f) for f in links]
    assert "rename its entity ID to sensor.tag_distance_to_rx_a" in said[0]
    assert "no tracker has a distance sensor named after this receiver" in said[1]
    # A restored placeholder (no integration provides it) is no working sensor.
    states = [{"entity_id": "sensor.phone_distance_to_rx_c",
               "attributes": {"restored": True, "friendly_name": "Phone Distance to Rx C"}}]
    entries = ev._states_distance_entries(states)
    assert entries[0]["live"] is False
    links = ev.receiver_links("tag", ["rx_c"], entries)
    assert links[0]["offline"] and "is the probe online?" in ev._link_warning(links[0])


def test_a_status_blip_mid_stop_doesnt_spoil_it():
    robot = FakeRobot(script={60.0: ("status", "unavailable", 66.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert stops[0]["valid"], stops[0]["reason"]


def test_a_dead_recording_stops_the_survey():
    robot = FakeRobot()

    def heard(t0, t1):
        raise ev.SurveyAbort("stopped", "the BPS recording stopped")
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1], heard=heard)
    assert ended == "the BPS recording stopped" and robot.commands[-1] == "go_home"


def test_an_unreadable_battery_three_times_ends_it():
    robot = FakeRobot(script={0.0: ("battery", "unavailable")})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS * 2)
    assert "unreadable" in ended and len(stops) == 2


def test_preflight_wants_battery_and_error_readable():
    problems, _ = _preflight(FakeRobot(script={0.0: ("battery", "unavailable")}))
    assert any("can't read the battery" in p for p in problems)
    robot = FakeRobot()
    real = robot.state

    async def no_error_sensor(key):
        return None if key == "error" else await real(key)
    robot.state = no_error_sensor
    problems, _ = _preflight(robot)
    assert any("doesn't exist" in p for p in problems)


# =========================================================================== #
# survey_core: the code the CLI shares with the integration's Robot survey tab
# =========================================================================== #
def test_an_unknown_status_is_an_outage_not_a_fault():
    # HA shows a sensor with no value as "unknown" (a restart, a reconnect).
    # A short spell of it doesn't spoil a stop...
    robot = FakeRobot(script={60.0: ("status", "unknown", 90.0)})
    ended, counts, stops, _ = _drive(robot, targets=TARGETS[:1])
    assert ended == "all spots done" and stops[0]["valid"], stops[0]["reason"]
    # ...and a long one ends the survey with the robot sent home, not stranded.
    robot = FakeRobot(script={20.0: ("status", "unknown", 200.0)})
    ended, counts, stops, said = _drive(robot)
    assert ended.startswith("lost the robot's status for 2 minutes"), ended
    assert robot.commands[-1] == "go_home" and "  docked." in said


def test_a_stop_from_the_panel_sends_it_home_with_the_usual_patience():
    robot = FakeRobot(stop_at=50.0)   # while it listens at the first spot
    ended, counts, stops, said = _drive(robot)
    assert ended == "stopped from the panel"
    assert robot.stops_raised == 1, "raised once, then cleared"
    assert stops == [], "a stop cut short is not a stop"
    assert robot.commands.count("go_home") == 1 and robot.commands[-1] == "go_home"
    assert "  docked." in said, "it waited to see the robot docked"


def test_a_stop_asked_for_on_the_way_home_changes_nothing():
    robot = FakeRobot()
    said = []

    def say(msg):
        said.append(msg)
        if msg == "sending the robot home...":
            robot.stop_requested = True   # Stop pressed as it heads home anyway
    ended, counts = asyncio.run(ev.drive_survey(robot, TARGETS[:1], tuple(robot.dock), _opts(),
                                                [].append, say, lambda t0, t1: 50))
    assert ended == "all spots done" and robot.stops_raised == 1
    assert robot.commands.count("go_home") == 1 and "  docked." in said


def _cancel_drive(robot, until, targets=TARGETS):
    """Run the drive as a task and cancel it (HA unloading, Ctrl-C) once
    until(robot) holds. Returns (simulated time of the cancel, said)."""
    said = []

    async def main():
        task = asyncio.create_task(ev.drive_survey(robot, targets, tuple(robot.dock), _opts(),
                                                   [].append, said.append, lambda t0, t1: 50))
        while not until(robot) and not task.done():
            await asyncio.sleep(0)
        assert not task.done(), "the drive ended before it could be cancelled"
        cancelled_at = robot.t
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return cancelled_at
    return asyncio.run(main()), said


@pytest.mark.parametrize("cancel_at, script, homes", [
    (2.0, None, 1),    # on the dock, its go-to not started yet: it would still leave
    (10.0, None, 1),   # driving to the first spot
    (50.0, None, 1),   # listening at the first spot
    (10.0, {10.0: ("status", "error")}, 0),   # in fault: a person has to look, as ever
])
def test_a_cancelled_run_sends_it_home_once_quickly_and_lets_the_cancel_through(cancel_at, script, homes):
    robot = FakeRobot(script=script)
    cancelled_at, said = _cancel_drive(robot, lambda r: r.t >= cancel_at)
    assert robot.commands.count("go_home") == homes
    if homes:
        assert robot.commands[-1] == "go_home" and any("not waiting" in s for s in said)
    assert robot.t == cancelled_at, "nothing is waited for once cancelled"


def test_a_cancel_while_it_heads_home_still_lets_the_cancel_through():
    # The run ended normally and is waiting to see the robot docked.
    robot = FakeRobot()
    _cancel_drive(robot, lambda r: "go_home" in r.commands, targets=TARGETS[:1])
    assert robot.commands.count("go_home") == 2, "one quick go more, in case the first was lost"


# --- survey review 2: a stop, a go-to not yet set off, a status that won't come back ---
def _drive_result(robot, targets=TARGETS, heard=lambda t0, t1: 50):
    """_drive, keeping drive_survey's `result` (home_ok) as well."""
    said, result = [], {}
    ended, counts = asyncio.run(ev.drive_survey(robot, targets, tuple(robot.dock), _opts(),
                                                [].append, said.append, heard, result=result))
    return ended, counts, said, result


class _StopDuringRead(FakeRobot):
    """Stop is pressed while the n-th position read - a cloud map fetch, and
    no sleep anywhere near it - is in flight."""

    def __init__(self, stop_on_read, **kw):
        super().__init__(**kw)
        self.stop_on_read, self.reads = stop_on_read, 0

    async def position(self):
        self.reads += 1
        if self.reads == self.stop_on_read:
            self.stop_requested = True
        return await super().position()


@pytest.mark.parametrize("stop_on_read, refuse, homes", [
    (2, False, 1),   # the read that ends the first stop: the robot is out, it goes home
    (1, True, 0),    # "did it move?" after a refused spot: still on its dock
])
def test_a_stop_during_a_position_read_sends_no_new_go_to(stop_on_read, refuse, homes):
    robot = _StopDuringRead(stop_on_read, refuse=refuse)
    ended, counts, said, result = _drive_result(robot)
    assert ended == "stopped from the panel" and robot.stops_raised == 1
    gotos = [c for c in robot.commands if isinstance(c, tuple) and c[0] == "goto"]
    assert gotos == [("goto", (3000, 2000))], robot.commands
    assert robot.commands.count("go_home") == homes and result["home_ok"] is True
    # Ended where it was asked for: the next spot wasn't even announced (the
    # panel's phase would say "setting off" for it).
    assert not any(s.startswith("[2/") for s in said), said


def test_a_stop_during_the_battery_read_sends_no_go_to_at_all():
    # A link whose reads really wait (the CLI's are HTTP): the stop lands in
    # the battery read, after the loop's own check and before the go-to.
    robot = FakeRobot()
    real_state = robot.state

    async def state(key):
        if key == "battery" and not robot.stops_raised:
            robot.stop_requested = True
        return await real_state(key)
    robot.state = state
    ended, counts, said, result = _drive_result(robot)
    assert ended == "stopped from the panel"
    assert robot.commands == [], "nothing sent, nothing to send home"
    assert "  already on the dock." in said and result["home_ok"] is True


@pytest.mark.parametrize("robot_kw", [
    {"stop_at": 2.0},                                    # accepted, still charging
    {"stop_at": 20.0, "depart_s": 100.0,                 # the dock washes the mop first
     "script": {1.0: ("status", "washing_the_mop", 100.0)}},
])
def test_a_stop_before_the_go_to_sets_off_still_sends_it_home(robot_kw):
    # The go-to is in, the robot still on its dock: "already on the dock"
    # would let the go-to play out after the run ended, stranding the robot.
    robot = FakeRobot(**robot_kw)
    ended, counts, said, result = _drive_result(robot)
    assert ended == "stopped from the panel"
    assert robot.commands == [("goto", (3000, 2000)), "go_home"], robot.commands
    assert result["home_ok"] is True and "  already on the dock." not in said
    assert robot.target is None, "the go-to was cancelled"


def test_a_go_to_held_up_by_a_long_dock_wash_is_still_cancelled_at_the_end():
    # The dock washes past the 300 s departure limit: the first spot counts
    # as refused, but its go-to still waits to set off after the wash. The
    # run ends with the dock still busy - return_to_base must cancel it.
    robot = FakeRobot(depart_s=1000.0, script={1.0: ("status", "washing_the_mop", 2000.0)})
    ended, counts, said, result = _drive_result(robot)
    assert counts["rejected"] == 1 and "the dock stayed busy" in ended, ended
    assert robot.commands[-1] == "go_home" and robot.target is None, robot.commands
    assert "  already on the dock." not in said


def test_a_status_that_never_comes_back_still_sends_it_home_and_ends_the_run():
    robot = FakeRobot(script={20.0: ("status", "unknown")})
    ended, counts, said, result = _drive_result(robot)
    assert ended.startswith("lost the robot's status for 2 minutes"), ended
    assert "go_home" in robot.commands
    assert result["home_ok"] is False, "never seen docked: someone should check"
    assert any("status can't be read" in s for s in said), said
    assert robot.t < 400, f"waited {robot.t:.0f} s for a status that never came"


class _LongTripHome:
    """A robot that takes 2 minutes to drive home, with the status missing
    for a few seconds on the way (one missed coordinator refresh)."""

    def __init__(self, blip=(61.0, 70.0)):   # polls run 6 s apart: one sees it
        self.t, self.sent_at, self.blip, self.commands = 0.0, None, blip, []

    def now(self):
        return self.t

    async def sleep(self, s):
        self.t += s

    async def state(self, key):
        if self.sent_at is None:
            return "idle"
        since = self.t - self.sent_at
        if self.blip[0] <= since < self.blip[1]:
            return "unknown"
        return "returning_home" if since < 120 else "charging"

    async def go_home(self):
        self.commands.append(("go_home", self.t))
        if self.sent_at is None:
            self.sent_at = self.t


def test_a_status_blip_on_a_long_trip_home_is_waited_through():
    robot, said = _LongTripHome(), []
    ok = asyncio.run(ev._send_home(robot, said.append))
    assert ok is True, said
    assert said[-1].strip() == "docked.", said
    assert robot.t >= 120


def test_a_status_lost_for_good_on_the_way_home_still_ends_the_wait():
    robot, said = _LongTripHome(blip=(61.0, 10_000.0)), []
    ok = asyncio.run(ev._send_home(robot, said.append))
    assert ok is False
    assert any("status can't be read" in m for m in said), said
    # Re-sent while blind (30 s apart, up to 3 sends), then 60 s more at most.
    assert robot.t <= 61.0 + 2 * 30 + 60 + 15, robot.t


@pytest.mark.parametrize("script, known_at", [
    ({0.0: ("status", "unknown", 10.0)}, 10.0),                  # no status yet
    ({0.0: ("status", "washing_the_mop", 20.0),                  # a blip mid-wash
      20.0: ("status", "unknown", 25.0),
      25.0: ("status", "washing_the_mop", 60.0)}, 60.0),
    ({0.0: ("status", "going_to_target", 20.0),                  # a blip while it still moves
      20.0: ("status", "unknown", 25.0),
      25.0: ("status", "going_to_target", 40.0)}, 40.0),
    ({0.0: ("status", "washing_the_mop", 20.0),                  # a blip as an old go-to sets
      20.0: ("status", "going_to_target", 30.0),                 # off late, after the wash
      30.0: ("status", "unknown", 36.0),
      36.0: ("status", "going_to_target", 50.0)}, 50.0),
    # No status when a wait's own time is up is not a verdict on the robot:
    # neither "it kept moving on its own" (a takeover: nothing sent home)
    # nor "the dock stayed busy". It is waited out like any other outage.
    ({0.0: ("status", "going_to_target", 85.0),                  # still moving: 90 s
      85.0: ("status", "unknown", 130.0)}, 130.0),
    ({0.0: ("status", "washing_the_mop", 20.0),                  # setting off late: 90 s
      20.0: ("status", "going_to_target", 110.0),
      110.0: ("status", "unknown", 150.0)}, 150.0),
    ({0.0: ("status", "washing_the_mop", 296.0),                 # the dock: 300 s
      296.0: ("status", "unknown", 330.0)}, 330.0),
])
def test_a_go_to_waits_for_a_status_it_knows(script, known_at):
    robot = FakeRobot(script=script)
    sent_at = []
    real_goto = robot.goto

    async def goto(mm):
        sent_at.append(robot.t)
        await real_goto(mm)
    robot.goto = goto
    ended, counts, said, result = _drive_result(robot, targets=TARGETS[:1])
    assert sent_at and sent_at[0] >= known_at, sent_at
    assert ended == "all spots done" and counts["kept"] == 1


def test_a_cancel_cut_short_says_the_command_may_have_gone_out():
    robot = FakeRobot()

    async def cut_short():
        robot.commands.append("go_home")
        raise asyncio.CancelledError()
    robot.go_home = cut_short
    said = []
    asyncio.run(ev._send_home_on_cancel(robot, said.append, _opts()))
    assert robot.commands == ["go_home"]
    assert any("may have been sent" in s for s in said), said
    assert not any("could not send it home" in s for s in said), said


def test_a_waiting_go_to_return_to_base_cant_cancel_is_given_up_on():
    # Stop while the dock washes the mop before a go-to it holds, and
    # return_to_base keeps failing: `attempts` tries, then the run ends
    # saying a go-to may still be waiting - not 15 minutes of retries.
    robot = FakeRobot(stop_at=20.0, depart_s=1000.0,
                      script={1.0: ("status", "washing_the_mop", 2000.0)})

    async def refused():
        robot.commands.append("go_home")
        raise RuntimeError("vacuum.q is unavailable")
    robot.go_home = refused
    ended, counts, said, result = _drive_result(robot)
    assert ended == "stopped from the panel"
    assert robot.commands.count("go_home") == 3, robot.commands
    assert result["home_ok"] is False
    assert any("a go-to may still be waiting" in s for s in said), said
    assert robot.t < 300, f"kept trying for {robot.t:.0f} s"


def test_rooms_given_as_objects_with_int_keys():
    import dataclasses

    @dataclasses.dataclass
    class Room:   # roborock_custom_map's attribute, in-process: {segment id: Room}
        number: int
        name: str
        x0: float
        y0: float
        x1: float
        y1: float
    rooms = {16: Room(16, "A", 1, 2, 3, 4), 17: Room(17, "", 1, 2, 3, 4),
             18: Room(18, "B", None, 2, 3, 4), 19: types.SimpleNamespace(name="C", x0=5, y0=6, x1=7, y1=8)}
    assert ev.robot_rooms(rooms) == [{"name": "A", "box": (1.0, 2.0, 3.0, 4.0)},
                                     {"name": "C", "box": (5.0, 6.0, 7.0, 8.0)}]
    assert ev.robot_rooms({16: {"x0": 1, "y0": 2, "x1": 3, "y1": 4, "name": "A"}}) == \
        [{"name": "A", "box": (1.0, 2.0, 3.0, 4.0)}]
    # A whole registration reads them exactly like the JSON form.
    rooms, zones = _rooms_and_zones(_true_reg())
    info = {"scale": FLOOR_SCALE, "zones": zones}
    as_objects = {int(k): types.SimpleNamespace(**v) for k, v in rooms.items()}
    a = ev.register_floor(info, rooms, floor_name="F", map_entity=None)
    b = ev.register_floor(info, as_objects, floor_name="F", map_entity=None)
    assert {k: v for k, v in a.items() if k != "created"} == {k: v for k, v in b.items() if k != "created"}


REG_KEYS = ["version", "created", "floor", "floor_scale", "map_entity", "zone_point", "fixed_scale",
            "rotation_set", "scale_set", "fit_free", "problems", "a", "b", "flip", "px_per_m",
            "scale_ratio", "rotation_deg", "rms_m", "loo_max_m", "pairs"]


def test_register_floor_is_what_register_writes(tmp_path):
    true = _true_reg(rot_deg=-2.0)
    rooms, zones = _rooms_and_zones(true)
    layout = {"floor": [{"name": "Home", "scale": FLOOR_SCALE, "receivers": [], "zones": [
        {"entity_id": z["name"], "poly": True, "cords": [{"x": x, "y": y} for x, y in z["cords"]]}
        for z in zones]}]}
    (tmp_path / "layout.json").write_text(json.dumps({"data": layout}), encoding="utf-8")
    (tmp_path / "rooms.json").write_text(json.dumps({"attributes": {"rooms": rooms}}), encoding="utf-8")
    px = ev.apply_registration(true, (21000.0, 22000.0))
    pin = f"21000,22000={px[0]!r},{px[1]!r}"
    out = tmp_path / "reg.json"
    assert ev.main(["register", "--layout-file", str(tmp_path / "layout.json"), "--rooms-file",
                    str(tmp_path / "rooms.json"), "--out", str(out), "--pin", pin]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))

    info = ev.layout_snapshot(layout)["floors"]["Home"]
    reg = ev.register_floor(info, rooms, pins=[ev._parse_pin(pin)], floor_name="Home", map_entity=None)
    assert list(reg) == REG_KEYS
    assert json.loads(json.dumps(reg)) == {**written, "created": reg["created"]}
    # The panel's pin form fits the same.
    panel = ev.register_floor(info, rooms, pins=[{"mm": [21000, 22000], "px": list(px)}],
                              floor_name="Home", map_entity=None)
    assert panel["a"] == pytest.approx(reg["a"]) and panel["pairs"][-1]["name"] == "pin 1"
    # Nothing to fit: the error says which rooms found no zone, for aliases.
    with pytest.raises(ev.RegistrationError) as err:
        ev.register_floor(info, {"1": rooms["1"], "9": {"x0": 0, "y0": 0, "x1": 1, "y1": 1, "name": "Pit"}},
                          floor_name="Home", map_entity=None)
    assert err.value.matched == 1 and err.value.unmatched == ["Pit"]
    with pytest.raises(ValueError, match="no scale"):
        ev.register_floor({**info, "scale": None}, rooms, floor_name="Home", map_entity=None)


def test_build_plan_is_what_survey_plan_writes(tmp_path, monkeypatch):
    reg, rooms = _survey_reg()
    floor = _survey_floor()
    layout = {"floor": [{"name": "F", "scale": FLOOR_SCALE, "receivers": [], "zones": [
        {"entity_id": z["name"], "poly": True, "cords": [{"x": x, "y": y} for x, y in z["cords"]]}
        for z in floor["zones"]]}]}
    (tmp_path / "reg.json").write_text(json.dumps(reg), encoding="utf-8")
    dock = (12000.0, 23000.0)

    def fake_get(url, token, timeout=10):
        if url.endswith("/api/bps/read_text"):
            return {"coordinates": json.dumps(layout)}
        if url.endswith("/api/states/image.map"):
            return {"attributes": {"rooms": rooms}}
        raise AssertionError(url)
    monkeypatch.setattr(ev, "_get", fake_get)
    monkeypatch.setattr(ev, "_request", lambda *a, **k: (
        {"service_response": {"vacuum.q": {"x": dock[0], "y": dock[1]}}}, {}))
    out = tmp_path / "plan.json"
    assert ev.main(["survey", "plan", "--url", "http://ha", "--token", "t", "--reg", str(tmp_path / "reg.json"),
                    "--map-entity", "image.map", "--robot", "vacuum.q", "--out", str(out)]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))

    info = ev.layout_snapshot(layout)["floors"]["F"]
    plan = ev.build_plan(reg, info, rooms, dock_mm=dock, map_entity="image.map")
    assert list(plan) == ["version", "created", "floor", "registration", "map_entity", "dock_mm",
                          "targets", "skipped", "tour_m", "earlier_px"]
    assert plan["earlier_px"] == []
    assert json.loads(json.dumps(plan)) == {**written, "created": plan["created"]}
    # Today's assembly: the room-by-room spots, toured from the dock.
    targets, _skipped = ev.plan_targets(reg, info, rooms)
    assert plan["targets"] == ev.order_targets(targets, dock) and len(targets) == 4
    tour = [dock] + [t["mm"] for t in plan["targets"]] + [dock]
    assert plan["tour_m"] == pytest.approx(sum(math.hypot(tour[i + 1][0] - tour[i][0], tour[i + 1][1] - tour[i][1])
                                               for i in range(len(tour) - 1)) / 1000.0, abs=0.05)
    # No spot anywhere: an empty plan that says why, for the caller to refuse.
    empty = ev.build_plan(reg, info, rooms, edge_margin=2.5, map_entity="image.map")
    assert empty["targets"] == [] and empty["tour_m"] == 0.0 and empty["dock_mm"] is None
    assert {s["zone"] for s in empty["skipped"]} == {"Kitchen", "Salon"}


def test_survey_plan_avoid_takes_stops_files_and_run_files(tmp_path, monkeypatch, capsys):
    reg, rooms = _survey_reg()
    floor = _survey_floor()
    layout = {"floor": [{"name": "F", "scale": FLOOR_SCALE, "receivers": [], "zones": [
        {"entity_id": z["name"], "poly": True, "cords": [{"x": x, "y": y} for x, y in z["cords"]]}
        for z in floor["zones"]]}]}
    (tmp_path / "reg.json").write_text(json.dumps(reg), encoding="utf-8")

    def fake_get(url, token, timeout=10):
        if url.endswith("/api/bps/read_text"):
            return {"coordinates": json.dumps(layout)}
        if url.endswith("/api/states/image.map"):
            return {"attributes": {"rooms": rooms}}
        raise AssertionError(url)
    monkeypatch.setattr(ev, "_get", fake_get)
    info = ev.layout_snapshot(layout)["floors"]["F"]
    first, _ = ev.plan_targets(reg, info, rooms)
    k1, s1 = first[0]["px"], first[1]["px"]
    stops = tmp_path / "stops.jsonl"
    stops.write_text("\n".join(json.dumps(r) for r in [
        {"type": "stop", "label": "a", "floor": "F", "valid": True, "truth_px": k1},
        {"type": "stop", "label": "b", "floor": "F", "valid": False, "truth_px": [1, 1]},
        {"type": "fix", "truth_px": [2, 2]}]) + "\n", encoding="utf-8")
    run = tmp_path / "run.json"
    run.write_text(json.dumps({"version": 1, "header": {}, "stops": [
        {"label": "c", "floor": "F", "valid": True, "truth_px": s1},
        {"label": "d", "floor": "G", "valid": True, "truth_px": [3, 3]},
        {"label": "e", "floor": "F", "valid": True, "truth_px": [float("nan"), 4]},
        None, "junk", 3]}), encoding="utf-8")
    out = tmp_path / "plan.json"
    args = ["survey", "plan", "--url", "http://ha", "--token", "t", "--reg", str(tmp_path / "reg.json"),
            "--map-entity", "image.map", "--out", str(out)]
    assert ev.main(args + ["--avoid", str(stops), "--avoid", str(run)]) == 0
    plan = json.loads(out.read_text(encoding="utf-8"))
    assert plan["earlier_px"] == [k1, s1]
    assert all(t["new"] and t["near_m"] >= 1.0 for t in plan["targets"])
    got = capsys.readouterr()
    assert f"{len(plan['targets'])} of {len(plan['targets'])} spots are new" in got.out
    assert "warning" not in got.err
    assert ev.main(args + ["--avoid", str(tmp_path / "missing.jsonl")]) == 2
    # A file with nothing to keep away from says so, instead of quietly
    # planning the same spots as ever.
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"stops": [{"floor": "G", "valid": True, "truth_px": [3, 3]}]}),
                     encoding="utf-8")
    cut = tmp_path / "cut.json"
    cut.write_text(run.read_text(encoding="utf-8")[:40], encoding="utf-8")
    capsys.readouterr()
    assert ev.main(args + ["--avoid", str(other), "--avoid", str(cut), "--avoid", str(stops)]) == 0
    err = capsys.readouterr().err
    assert f"no kept stop on floor F in {other}" in err and f"no kept stop on floor F in {cut}" in err
    assert str(stops) not in err
    assert json.loads(out.read_text(encoding="utf-8"))["earlier_px"] == [k1]
    # A room with no new space left, whose search finished, isn't listed as
    # running out.
    grid = tmp_path / "grid.jsonl"
    grid.write_text("\n".join(json.dumps({"type": "stop", "floor": "F", "valid": True,
                                          "truth_px": [40 + 80 * i, 40 + 80 * j]})
                              for i in range(6) for j in range(4)) + "\n", encoding="utf-8")
    capsys.readouterr()
    assert ev.main(args + ["--avoid", str(grid)]) == 0
    got = capsys.readouterr().out
    plan = json.loads(out.read_text(encoding="utf-8"))
    assert not all(t["new"] for t in plan["targets"]) and not any(t["cut"] for t in plan["targets"])
    assert "ran out of time" not in got
    # Rooms whose search ran out say so, new spots or not, instead of
    # claiming no more fit; the others aren't listed.
    real_build = ev.build_plan
    marks = {}

    def cut_plan(*a, **k):
        plan = real_build(*a, **k)
        for t in plan["targets"]:
            t.update(marks.get(t["zone"], {"new": False, "cut": False}))
        return plan
    monkeypatch.setattr(ev, "build_plan", cut_plan)
    zones = sorted({t["zone"] for t in plan["targets"]})
    assert len(zones) == 2
    for mark, listed in (({"new": False, "cut": True}, zones[0]), ({"new": True, "cut": True}, zones[0])):
        marks.clear()
        marks[zones[0]] = mark
        capsys.readouterr()
        assert ev.main(args + ["--avoid", str(stops)]) == 0
        got = capsys.readouterr().out
        assert f"the search ran out of time in {listed}: more new spots may fit there" in got
        assert zones[1] not in got.split("ran out of time in", 1)[1].split(":", 1)[0]


def test_a_stop_reports_where_bps_put_the_tag():
    fixes = [_fix(1000 + i, 1000, 1000, zone="Salon") for i in range(30)]   # before the settle
    fixes += [_fix(1040 + i, 300 + i, 320) for i in range(6)]               # x 300..305
    fixes += [_fix(1046, 2000, 2000)]                                       # one stray fix
    fixes += [_fix(1047, 900, 900, floor="Upstairs")]                       # another floor
    fixes += [{"ent": "tag", "updated": 1048.0, "cords": None, "floor": "F", "zone": "Kitchen"}]
    res = ev.score_stop(_stop(), fixes, [], _floor_info())
    assert res["fix_px"] == [303, 320], "the per-axis median: the stray fix can't drag it"
    assert ev.score_stop(_stop(), [], [], _floor_info())["fix_px"] is None


def test_the_cli_link_is_async_and_spaces_its_reads(monkeypatch):
    calls, slept = [], []

    def fake_position(base, token, vacuum, service):
        calls.append("position")
        return (1.0, 2.0)

    def fake_get(url, token, timeout=10):
        if url.endswith("/sensor.q_battery"):
            return {"state": "87"}
        if url.endswith("/sensor.q_status"):
            raise OSError("timed out")
        return None
    monkeypatch.setattr(ev, "_robot_position", fake_position)
    monkeypatch.setattr(ev, "_request", lambda *a, **k: calls.append(a[:4]) or (None, {}))
    monkeypatch.setattr(ev, "_get", fake_get)
    link = ev.RobotLink("http://ha", "t", "vacuum.q")

    async def fake_sleep(s):
        slept.append(s)
    link.sleep = fake_sleep

    async def run():
        assert await link.battery() == 87.0
        assert await link.state("status") == "unreachable", "a failed read is not a verdict"
        assert await link.state("error") is None, "no such entity"
        assert await link.position() == (1.0, 2.0)
        assert await link.position() == (1.0, 2.0)
        await link.goto((1234.7, -5.2))
    asyncio.run(run())
    assert calls[:2] == ["position", "position"]
    assert len(slept) == 1 and slept[0] == pytest.approx(ev.SURVEY_READ_GAP_S, abs=1.0)
    assert calls[-1] == ("POST", "http://ha/api/services/roborock/set_vacuum_goto_position", "t",
                         {"entity_id": "vacuum.q", "x": 1234, "y": -5})
