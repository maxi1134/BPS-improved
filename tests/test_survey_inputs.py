"""The robot survey records the tracking loop's exact solver inputs.

update_receiver_radii hands a running survey's recorder, every cycle, what it
read for the surveyed tag: per receiver the distance in metres before the
correction and the trim, the reading's age and the correction; per cycle the
trim, the tracker height and the age limit, and the layout whenever it
changed. The run file keeps them (version 2, `inputs`), so a run can be
re-solved exactly instead of guessed from 5 s sensor polls.
"""
import asyncio
import copy
import math
import time
import types

import pytest

import bps
from bps import survey
from bps.const import SURVEY_CAPTURE_KEY
from conftest import make_hass

SCALE = 40.0
TAG = "tag"


def run(coro):
    return asyncio.run(coro)


class _Stamp:
    def __init__(self, age_secs):
        self._ts = time.time() - age_secs

    def timestamp(self):
        return self._ts


def _state(value, unit="m", age=2.0):
    st = types.SimpleNamespace(state=value, attributes={"unit_of_measurement": unit})
    if age is not None:
        st.last_updated = _Stamp(age)
    return st


class _States:
    def __init__(self, states):
        self._s = dict(states)

    def get(self, eid):
        return self._s.get(eid)


def _hass(states, captures=None):
    data = {}
    if captures is not None:
        data["bps"] = {SURVEY_CAPTURE_KEY: captures}
    return types.SimpleNamespace(data=data, states=_States(states))


def _layout():
    return {
        "tracker_height": 0.1,
        "tracker_heights": {TAG: 0.75},            # the tag's own, not the global one
        "tracker_ref_offsets": {TAG: 3.0},
        "reading_max_age": 45,                     # not BPS's default 30
        "floor": [{"name": "F", "scale": SCALE, "receivers": [
            {"entity_id": "probe_a", "cords": {"x": 0, "y": 0}, "correction": 1.2, "height": 0.1},
            {"entity_id": "probe_b", "cords": {"x": 100, "y": 0}, "height": 2.2},
            {"entity_id": "probe_c", "cords": {"x": 0, "y": 100}},
            {"entity_id": "probe_d", "cords": {"x": 100, "y": 100}},
            {"entity_id": "probe_e", "cords": {"x": 50, "y": 50}},
        ]}],
    }


def _sensor(rx, tracker=TAG):
    return f"sensor.{tracker}_distance_to_{rx}"


def _states():
    # Made per test: the stamps are relative to now.
    return {
        _sensor("probe_a"): _state("2.5"),
        _sensor("probe_b"): _state("10", unit="ft", age=4.0),
        _sensor("probe_c"): _state("3.0", age=120.0),          # stale: out of the solve
        _sensor("probe_d"): _state("unavailable"),
        # probe_e: no sensor at all
    }


def _radii(hass, data, entity=TAG):
    run(bps.update_receiver_radii(hass, {"entity": entity, "data": data}))
    return {r["entity_id"]: (r.get("distance"), r["cords"].get("r")) for r in data["floor"][0]["receivers"]}


def test_capture_hands_over_what_the_cycle_read():
    cycles = []
    live = _radii(_hass(_states(), {TAG: cycles.append}), _layout())
    assert len(cycles) == 1
    c = cycles[0]
    assert abs(c["t"] - time.time()) < 5
    assert c["trim"] == pytest.approx(bps._tracker_distance_factor(_layout(), TAG))
    assert c["trim"] != 1.0 and c["h"] == 0.75 and c["max_age"] == 45
    r = c["readings"]
    assert set(r) == {"probe_a", "probe_b", "probe_c"}       # d not a number, e no sensor
    assert r["probe_a"][0] == 2.5 and r["probe_a"][3] == {"F": 1.2}
    assert r["probe_b"][0] == pytest.approx(3.048) and r["probe_b"][3] == {"F": 1.0}
    assert r["probe_a"][1] == pytest.approx(2.0, abs=1) and r["probe_b"][1] == pytest.approx(4.0, abs=1)
    assert r["probe_a"][2] is False and r["probe_b"][2] is False
    # The stale one is recorded with its age, flagged, and still left out of the solve.
    assert r["probe_c"][0] == 3.0 and r["probe_c"][1] > 100 and r["probe_c"][2] is True
    assert live["probe_c"][0] is None
    # The capture changes nothing the tracking computes.
    assert _radii(_hass(_states()), _layout()) == live


def test_the_stale_flag_is_the_loops_own_decision(monkeypatch):
    """The age is read once, and the flag is what the loop decided: a reading
    a hair over the limit is stale in the file too, whatever rounding does to
    its age (review F2)."""
    calls = []
    real = bps._reading_age_secs

    def age(state):
        calls.append(state)
        return real(state)
    monkeypatch.setattr(bps, "_reading_age_secs", age)
    now = 1797809680.0                                      # a frozen clock: exact ages
    monkeypatch.setattr(bps, "time", types.SimpleNamespace(time=lambda: now))
    states = {_sensor("probe_a"): _state("2.5"), _sensor("probe_b"): _state("3.0")}
    states[_sensor("probe_a")].last_updated = types.SimpleNamespace(timestamp=lambda: now - 45.0004)
    states[_sensor("probe_b")].last_updated = types.SimpleNamespace(timestamp=lambda: now - 2.0)
    cycles = []
    live = _radii(_hass(states, {TAG: cycles.append}), _layout())
    assert len(calls) == 2                                  # once per reading, not twice
    r = cycles[0]["readings"]
    assert r["probe_a"][2] is True and live["probe_a"][0] is None
    log = survey.InputLog()
    log.add(cycles[0])
    cyc = log.encode()["cycles"][0]
    # Rounded to the ms, the age reads exactly the limit, not over it: only
    # the flag says the loop dropped it.
    assert cyc["stale"] == [0] and cyc["d"][2] == 45.0 == cyc["settings"]["max_age"]


def test_without_a_survey_nothing_is_captured_and_no_hass_data_is_fine():
    hass = types.SimpleNamespace(states=_States(_states()))          # no .data at all
    out = _radii(hass, _layout())
    assert out["probe_a"][0] is not None
    assert bps._survey_capture(_hass(_states(), {"phone": lambda c: None}), TAG) is None


def test_only_the_surveyed_tracker_is_captured():
    cycles = []
    states = {**_states(), _sensor("probe_a", "phone"): _state("1.0")}
    run(bps.update_receiver_radii(_hass(states, {TAG: cycles.append}),
                                  {"entity": "phone", "data": _layout()}))
    assert cycles == []


def test_a_failing_capture_never_breaks_tracking():
    def boom(_cycle):
        raise RuntimeError("recorder gone wrong")
    live = _radii(_hass(_states(), {TAG: boom}), _layout())
    assert live == _radii(_hass(_states()), _layout())


def test_odd_states_are_skipped_not_raised():
    cycles = []
    weird = {_sensor("probe_a"): _state("abc"), _sensor("probe_b"): _state("nan", age=None)}
    _radii(_hass(weird, {TAG: cycles.append}), _layout())
    r = cycles[0]["readings"]
    assert "probe_a" not in r
    assert math.isnan(r["probe_b"][0]) and r["probe_b"][1] is None    # what the solve read, as is
    assert r["probe_b"][2] is False                                  # no age: never stale


def test_a_receiver_on_two_floors_keeps_each_floors_correction():
    # Calibration solves corrections per floor (review A1/F1).
    data = _layout()
    second = copy.deepcopy(data["floor"][0])
    second["name"] = "G"
    second["receivers"][0]["correction"] = 2.0
    data["floor"].append(second)
    cycles = []
    _radii(_hass(_states(), {TAG: cycles.append}), data)
    assert cycles[0]["readings"]["probe_a"][3] == {"F": 1.2, "G": 2.0}
    log = survey.InputLog()
    log.add(cycles[0])
    enc = log.encode()
    assert enc["floors"] == ["F", "G"]
    a = enc["receivers"].index("probe_a")
    assert [c for c in enc["cycles"][0]["corrections"] if c[0] == a] == [[a, 0, 1.2], [a, 1, 2.0]]


def test_a_receiver_on_two_floors_is_kept_or_dropped_on_both(monkeypatch):
    """The age is read once a cycle per reading, so the clock moving on
    between two floors can't keep a reading on one and drop it on the other,
    and the flag in the file is the decision on both (re-review F2)."""
    clock = [1797809680.0]

    def tick():
        clock[0] += 0.001                     # every read of the clock moves it on
        return clock[0]
    monkeypatch.setattr(bps, "time", types.SimpleNamespace(time=tick))
    calls = []
    real = bps._reading_age_secs
    monkeypatch.setattr(bps, "_reading_age_secs", lambda st: calls.append(st) or real(st))
    data = _layout()
    second = copy.deepcopy(data["floor"][0])
    second["name"] = "G"
    data["floor"].append(second)
    st = _state("2.5")
    born = clock[0] + 0.0015 - 45.0           # 45 s old half-way through the cycle
    st.last_updated = types.SimpleNamespace(timestamp=lambda: born)
    cycles = []
    run(bps.update_receiver_radii(_hass({_sensor("probe_a"): st}, {TAG: cycles.append}),
                                  {"entity": TAG, "data": data}))
    assert len(calls) == 1
    kept = [("distance" in f["receivers"][0]) for f in data["floor"]]
    assert kept[0] == kept[1]
    assert cycles[0]["readings"]["probe_a"][2] is (not kept[0])


def _decode(enc, cyc):
    """{receiver: (metres, age, stale)} from an encoded cycle."""
    d, stale = cyc["d"], set(cyc.get("stale") or ())
    return {enc["receivers"][d[k]]: (d[k + 1], d[k + 2], d[k] in stale) for k in range(0, len(d), 3)}


def test_the_recorded_inputs_reproduce_the_solve_exactly():
    """Feed a captured cycle back through update_receiver_radii as sensor
    states: every receiver gets the same distance and radius as live, on
    every floor."""
    data = _layout()
    second = copy.deepcopy(data["floor"][0])
    second["name"] = "G"
    second["receivers"][0]["correction"] = 2.0
    data["floor"].append(second)
    cycles = []
    _radii(_hass(_states(), {TAG: cycles.append}), data)
    live = {f["name"]: {r["entity_id"]: (r.get("distance"), r["cords"].get("r"))
                        for r in f["receivers"]} for f in data["floor"]}
    log = survey.InputLog()
    log.add(cycles[0])
    enc = log.encode()
    cyc = enc["cycles"][0]
    settings = cyc["settings"]
    replayed = {}
    for rid, (metres, age, stale) in _decode(enc, cyc).items():
        # The flag decides: a stale reading is replayed well past the limit.
        replayed[_sensor(rid)] = _state(str(metres), age=settings["max_age"] + 10 if stale else age)
    again = _layout()
    again["floor"].append(copy.deepcopy(again["floor"][0]))
    again["floor"][1]["name"] = "G"
    corrections = {(enc["receivers"][i], enc["floors"][f]): c for i, f, c in cyc["corrections"]}
    for floor in again["floor"]:
        for rx in floor["receivers"]:
            rx.pop("correction", None)
            c = corrections.get((rx["entity_id"], floor["name"]), 1.0)
            if c != 1.0:
                rx["correction"] = c
    again["tracker_heights"] = {TAG: settings["tracker_height"]}
    again["reading_max_age"] = settings["max_age"]
    again["tracker_ref_offsets"] = {TAG: 30 * math.log10(settings["trim"])}
    run(bps.update_receiver_radii(_hass(replayed), {"entity": TAG, "data": again}))
    for floor in again["floor"]:
        for r in floor["receivers"]:
            a = live[floor["name"]][r["entity_id"]]
            b = (r.get("distance"), r["cords"].get("r"))
            assert (a[0] is None) == (b[0] is None), (floor["name"], r["entity_id"])
            if a[0] is not None:
                assert a[0] == pytest.approx(b[0], rel=1e-5) and a[1] == pytest.approx(b[1], rel=1e-5)


# --------------------------------------------------------------------------- #
# InputLog
# --------------------------------------------------------------------------- #
def _cycle(t, readings, trim=1.0, h=1.0, max_age=30, layout=None, floor="F"):
    """readings: {receiver: (metres, age, correction)} on one floor, or
    (metres, age, stale, {floor: correction}) as the capture hands them."""
    full = {rid: v if len(v) == 4 else (v[0], v[1], False, {floor: v[2]})
            for rid, v in readings.items()}
    return {"t": t, "trim": trim, "h": h, "max_age": max_age, "readings": full, "layout": layout}


def test_input_log_encodes_settings_and_corrections_only_when_they_change():
    log = survey.InputLog()
    log.add(_cycle(100.0, {"a": (1.23456, 2.04, 1.0), "b": (3.0, None, 0.9)}))
    log.add(_cycle(101.0, {"a": (1.3, 3.0, 1.0), "b": (3.1, 1.0, 0.9)}))
    log.add(_cycle(102.0, {"a": (1.4, 0.5, 1.1), "c": (5.0, 0.0, 1.0)}, trim=1.25))
    log.add({"t": "not a time"})                                  # dropped, not raised
    log.add({"readings": {}})
    log.add({"t": 103.0, "trim": 1.0, "h": 1.0, "max_age": 30,    # malformed reading: dropped
             "readings": {"a": (1.0, 1.0)}})
    assert len(log) == 3
    enc = log.encode()
    assert enc["version"] == 1 and enc["receivers"] == ["a", "b", "c"] and enc["floors"] == ["F"]
    c0, c1, c2 = enc["cycles"]
    assert c0 == {"t": 100.0, "d": [0, 1.2346, 2.04, 1, 3.0, None],
                  "settings": {"trim": 1.0, "tracker_height": 1.0, "max_age": 30.0},
                  "corrections": [[0, 0, 1.0], [1, 0, 0.9]]}
    assert c1 == {"t": 101.0, "d": [0, 1.3, 3.0, 1, 3.1, 1.0]}
    assert c2["settings"]["trim"] == 1.25
    assert c2["corrections"] == [[0, 0, 1.1], [2, 0, 1.0]]
    # Windowed: the first kept cycle carries the settings and corrections in force.
    only_last = log.encode(lambda t: t >= 101.0)
    assert only_last["cycles"][0]["settings"]["trim"] == 1.0
    assert only_last["cycles"][0]["corrections"] == [[0, 0, 1.0], [1, 0, 0.9]]
    assert "settings" in only_last["cycles"][1]
    assert survey.InputLog().encode() == {"version": 1, "receivers": [], "floors": [], "cycles": []}


def test_input_log_records_a_correction_change_on_its_own():
    # Review F3: a correction changing with nothing else, a receiver joining.
    log = survey.InputLog()
    log.add(_cycle(1.0, {"a": (1, 1, 1.0), "b": (2, 1, 0.9)}))
    log.add(_cycle(2.0, {"a": (1, 1, 1.25), "b": (2, 1, 0.9)}))
    log.add(_cycle(3.0, {"a": (1, 1, 1.25), "c": (3, 1, 0.9)}))
    log.add(_cycle(4.0, {"b": (2, 1, 0.9), "c": (3, 1, 0.9)}))
    c = log.encode()["cycles"]
    assert "settings" not in c[1] and c[1]["corrections"] == [[0, 0, 1.25]]
    assert c[2]["corrections"] == [[2, 0, 0.9]]
    assert "corrections" not in c[3]


def test_input_log_records_each_setting_change_alone():
    # Review F4: height and age limit count, not only the trim.
    log = survey.InputLog()
    for t, (h, max_age) in enumerate([(1.0, 30), (0.5, 30), (0.5, 60), (0.5, 0), (0.5, 0)]):
        log.add(_cycle(float(t), {"a": (1, 1, 1.0)}, h=h, max_age=max_age))
    assert [c.get("settings") for c in log.encode()["cycles"]] == [
        {"trim": 1.0, "tracker_height": 1.0, "max_age": 30.0},
        {"trim": 1.0, "tracker_height": 0.5, "max_age": 30.0},
        {"trim": 1.0, "tracker_height": 0.5, "max_age": 60.0},
        {"trim": 1.0, "tracker_height": 0.5, "max_age": None},
        None]


def test_input_log_keeps_times_unrounded():
    # The Kalman step is time-based: a replay at rounded times drifts.
    log = survey.InputLog()
    log.add(_cycle(1797809680.131599, {"a": (1.0, 0.0004, 1.0)}))
    c = log.encode()["cycles"][0]
    assert c["t"] == 1797809680.131599 and c["d"] == [0, 1.0, 0.0]


def test_input_log_without_an_age_limit():
    log = survey.InputLog()
    log.add(_cycle(1.0, {"a": (1.0, 1.0, 1.0)}, max_age=0))
    assert log.encode()["cycles"][0]["settings"]["max_age"] is None


def test_input_log_records_the_layout_when_it_changes():
    """A panel save during a run (receivers moved, a floor rescaled) changes
    the solve: the layout is recorded when its object changes and what it
    holds did too (review A6)."""
    l1, l2 = _layout(), _layout()
    l2["floor"][0]["receivers"][0]["cords"] = {"x": 5, "y": 5}
    l3 = copy.deepcopy(l2)                       # saved again, nothing different
    log = survey.InputLog()
    for t, layout in enumerate([l1, l1, l2, l3, None]):
        log.add(_cycle(float(t), {"probe_a": (1, 1, 1.0)}, layout=layout))
    assert len(log.layouts) == 2
    cycles = log.encode()["cycles"]
    assert [("layout" in c) for c in cycles] == [True, False, True, False, False]
    assert cycles[2]["layout"]["floors"]["F"]["receivers"]["probe_a"]["x"] == 5.0
    from bps import survey_core as core
    assert log.layout_changed(core.layout_snapshot(l1)) is True
    log1 = survey.InputLog()
    log1.add(_cycle(0.0, {}, layout=l1))
    assert log1.layout_changed(core.layout_snapshot(l1)) is False
    # Windowed past the change: the first kept cycle says the layout in force.
    assert log.encode(lambda t: t >= 3)["cycles"][0]["layout"]["floors"]["F"]["receivers"][
        "probe_a"]["x"] == 5.0


def test_a_layout_that_cant_be_snapshot_is_recorded_as_unknown():
    """Tracking copes with a junk tracker_ref_offsets; layout_snapshot
    doesn't. The cycles under it say the layout is unknown, never the
    previous one's (re-review F3), and none is dropped."""
    l1, bad = _layout(), _layout()
    bad["tracker_ref_offsets"] = "oops"
    bad["floor"][0]["scale"] = SCALE * 1.25
    log = survey.InputLog()
    for t, layout in enumerate([l1, bad, bad, copy.deepcopy(l1)]):
        log.add(_cycle(float(t), {"probe_a": (1, 1, 1.0)}, layout=layout))
    assert len(log) == 4 and len(log.layouts) == 3
    assert set(log.layouts[1]) == {"unreadable"}
    cycles = log.encode()["cycles"]
    assert [("layout" in c) for c in cycles] == [True, True, False, True]
    from bps import survey_core as core
    assert log.layout_changed(core.layout_snapshot(l1)) is True


def test_input_log_is_json_safe_as_built():
    """Not copied again for the file (review A2): nothing in it may be NaN
    or infinite."""
    import json
    log = survey.InputLog()
    bad = _layout()
    bad["floor"][0]["receivers"][0]["correction"] = float("inf")
    log.add(_cycle(1.0, {"a": (float("nan"), float("inf"), True, {"F": float("inf")})},
                   trim=float("inf"), layout=bad))
    json.dumps(log.encode(), allow_nan=False)


# --------------------------------------------------------------------------- #
# The recorder and the run file
# --------------------------------------------------------------------------- #
def _recorder(hass, tracker=TAG):
    hass.async_create_background_task = lambda coro, name: _Done(coro)
    return survey.SurveyRecorder(hass, tracker, {})


class _Done:
    def __init__(self, coro):
        coro.close()

    def done(self):
        return True

    def cancel(self):
        pass


def test_the_recorder_hooks_in_on_start_and_out_on_stop(tmp_path):
    hass = make_hass(tmp_path)
    rec = _recorder(hass).start()
    caps = hass.data["bps"][SURVEY_CAPTURE_KEY]
    assert caps[TAG] == rec.inputs.add
    # A second recorder for the same tag takes over; the first one's stop
    # must not unhook it.
    rec2 = _recorder(hass).start()
    rec.stop()
    assert caps[TAG] == rec2.inputs.add
    rec2.stop()
    assert TAG not in caps
    rec2.stop()                                                   # twice is fine


def test_the_live_loop_feeds_a_running_recorder(tmp_path):
    hass = make_hass(tmp_path)
    hass.states = _States(_states())
    rec = _recorder(hass).start()
    source = _layout()
    run(bps.update_receiver_radii(hass, {"entity": TAG, "data": copy.deepcopy(source),
                                         "source": source}))
    run(bps.update_receiver_radii(hass, {"entity": "phone", "data": _layout()}))
    rec.stop()
    run(bps.update_receiver_radii(hass, {"entity": TAG, "data": _layout()}))
    assert len(rec.inputs) == 1
    assert rec.inputs.receivers == ["probe_a", "probe_b", "probe_c"]
    assert len(rec.inputs.layouts) == 1


def test_sensor_polls_carry_last_updated(tmp_path):
    hass = make_hass(tmp_path)
    hass.states = _States({_sensor("probe_a"): _state("2.5", age=7.0),
                           _sensor("probe_b"): _state("3.5", age=None)})
    rec = survey.SurveyRecorder(hass, TAG, {_sensor("probe_a"): "probe_a",
                                            _sensor("probe_b"): "probe_b"}, wall=lambda: 1000.0)
    rec.poll_once()
    by = {s["receiver"]: s for s in rec.sensors}
    assert by["probe_a"]["updated"] == pytest.approx(time.time() - 7.0, abs=2)
    assert by["probe_b"]["updated"] is None


def test_the_run_file_keeps_the_inputs_inside_the_stop_windows():
    log = survey.InputLog()
    for t in (10.0, 100.0, 120.0, 200.0):
        log.add(_cycle(t, {"a": (float(t), 1.0, 1.0)}))
    stops = [{"label": "s1", "t0": 110.0, "t1": 125.0}]          # window 80..130
    raw = survey._raw_payload("r1", {"tracker": TAG}, stops, TAG,
                              [{"updated": 100.0}, {"updated": 10.0}],
                              [{"receiver": "a", "t": 120.0, "value": 1.0, "updated": 119.0}],
                              None, {}, [], log)
    assert raw["version"] == 2
    assert raw["inputs"]["ent"] == TAG
    assert [c["t"] for c in raw["inputs"]["cycles"]] == [100.0, 120.0]
    import json
    json.dumps(raw, allow_nan=False)
    assert raw["sensors"][0]["updated"] == 119.0
    assert [f["updated"] for f in raw["fixes"]] == [100.0]
    # A caller without inputs (older code paths) still writes a valid file.
    assert survey._raw_payload("r1", {}, stops, TAG, [], [], None, {}, [])["inputs"] is None


def test_the_loop_hands_over_the_layout_it_copied(monkeypatch):
    """update_tracked_entities gives each tracker a copy of the layout and
    the layout itself as "source": the capture records it when it changes."""
    seen = []

    class Stop(Exception):
        pass

    async def stop(*_a):
        raise Stop

    async def noop(*_a):
        return None

    async def process(_hass, data):
        seen.extend(data)
    monkeypatch.setattr(bps.asyncio, "sleep", stop)
    monkeypatch.setattr(bps, "prune_stale_positions", noop)
    monkeypatch.setattr(bps, "process_entities", process)
    monkeypatch.setattr(bps, "_bermuda_distance_sensor_ids", lambda h: [
        _sensor("probe_a"), _sensor("probe_b"), _sensor("probe_c")])
    for name in ("last_liveness", "last_selftest", "last_history_flush"):
        monkeypatch.setattr(bps.update_tracked_entities, name, float("inf"), raising=False)
    layout = _layout()
    hass = types.SimpleNamespace(data={"bps": {"layout": layout}})
    with pytest.raises(Stop):
        run(bps.update_tracked_entities(hass))
    [eids] = seen
    assert eids["entity"] == TAG and eids["source"] is layout
    assert eids["data"] == layout and eids["data"] is not layout

