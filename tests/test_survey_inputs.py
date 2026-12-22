"""The robot survey records the tracking loop's exact solver inputs.

update_receiver_radii hands a running survey's recorder, every cycle, what it
read for the surveyed tag: per receiver the distance in metres before the
correction and the trim, the reading's age and the correction; per cycle the
trim, the tracker height and the age limit. The run file keeps them (version
2, `inputs`), so a run can be re-solved exactly instead of guessed from 5 s
sensor polls.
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
        "tracker_ref_offsets": {TAG: 3.0},
        "reading_max_age": 30,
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
    assert c["trim"] != 1.0 and c["h"] == 0.1 and c["max_age"] == 30
    r = c["readings"]
    assert set(r) == {"probe_a", "probe_b", "probe_c"}       # d not a number, e no sensor
    assert r["probe_a"][0] == 2.5 and r["probe_a"][2] == 1.2
    assert r["probe_b"][0] == pytest.approx(3.048) and r["probe_b"][2] == 1.0
    assert r["probe_a"][1] == pytest.approx(2.0, abs=1) and r["probe_b"][1] == pytest.approx(4.0, abs=1)
    # The stale one is recorded with its age, and still left out of the solve.
    assert r["probe_c"][0] == 3.0 and r["probe_c"][1] > 100
    assert live["probe_c"][0] is None
    # The capture changes nothing the tracking computes.
    assert _radii(_hass(_states()), _layout()) == live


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


def test_a_receiver_on_two_floors_keeps_its_first_floor():
    data = _layout()
    second = copy.deepcopy(data["floor"][0])
    second["name"] = "G"
    second["receivers"][0]["correction"] = 2.0
    data["floor"].append(second)
    cycles = []
    _radii(_hass(_states(), {TAG: cycles.append}), data)
    assert cycles[0]["readings"]["probe_a"][2] == 1.2


def test_the_recorded_inputs_reproduce_the_solve_exactly():
    """Feed a captured cycle back through update_receiver_radii as sensor
    states: every receiver gets the same distance and radius as live."""
    cycles = []
    live = _radii(_hass(_states(), {TAG: cycles.append}), _layout())
    log = survey.InputLog()
    log.add(cycles[0])
    enc = log.encode()
    cyc = enc["cycles"][0]
    settings = cyc["settings"]
    replayed = {}
    for i, metres, age in cyc["d"]:
        replayed[_sensor(enc["receivers"][i])] = _state(str(metres), age=age)
    data = _layout()
    corrections = {enc["receivers"][i]: c for i, c in cyc["corrections"]}
    for rx in data["floor"][0]["receivers"]:
        rx.pop("correction", None)
        if corrections.get(rx["entity_id"], 1.0) != 1.0:
            rx["correction"] = corrections[rx["entity_id"]]
    data["tracker_height"] = settings["tracker_height"]
    data["reading_max_age"] = settings["max_age"]
    data["tracker_ref_offsets"] = {TAG: 30 * math.log10(settings["trim"])}
    again = _radii(_hass(replayed), data)
    for rid in live:
        a, b = live[rid], again[rid]
        assert (a[0] is None) == (b[0] is None), rid
        if a[0] is not None:
            assert a[0] == pytest.approx(b[0], rel=1e-5) and a[1] == pytest.approx(b[1], rel=1e-5), rid


# --------------------------------------------------------------------------- #
# InputLog
# --------------------------------------------------------------------------- #
def _cycle(t, readings, trim=1.0, h=1.0, max_age=30):
    return {"t": t, "trim": trim, "h": h, "max_age": max_age, "readings": readings}


def test_input_log_encodes_settings_and_corrections_only_when_they_change():
    log = survey.InputLog()
    log.add(_cycle(100.0, {"a": (1.23456, 2.04, 1.0), "b": (3.0, None, 0.9)}))
    log.add(_cycle(101.0, {"a": (1.3, 3.0, 1.0), "b": (3.1, 1.0, 0.9)}))
    log.add(_cycle(102.0, {"a": (1.4, 0.5, 1.1), "c": (5.0, 0.0, 1.0)}, trim=1.25))
    log.add({"t": "not a time"})                                  # dropped, not raised
    log.add({"readings": {}})
    assert len(log) == 3
    enc = log.encode()
    assert enc["version"] == 1 and enc["receivers"] == ["a", "b", "c"]
    c0, c1, c2 = enc["cycles"]
    assert c0 == {"t": 100.0, "d": [[0, 1.2346, 2.04], [1, 3.0, None]],
                  "settings": {"trim": 1.0, "tracker_height": 1.0, "max_age": 30.0},
                  "corrections": [[0, 1.0], [1, 0.9]]}
    assert c1 == {"t": 101.0, "d": [[0, 1.3, 3.0], [1, 3.1, 1.0]]}
    assert c2["settings"]["trim"] == 1.25
    assert c2["corrections"] == [[0, 1.1], [2, 1.0]]
    # Windowed: the first kept cycle carries the settings and corrections in force.
    only_last = log.encode(lambda t: t >= 101.0)
    assert only_last["cycles"][0]["settings"]["trim"] == 1.0
    assert only_last["cycles"][0]["corrections"] == [[0, 1.0], [1, 0.9]]
    assert "settings" in only_last["cycles"][1]
    assert survey.InputLog().encode() == {"version": 1, "receivers": [], "cycles": []}


def test_input_log_keeps_times_unrounded():
    # The Kalman step is time-based: a replay at rounded times drifts.
    log = survey.InputLog()
    log.add(_cycle(1797809680.131599, {"a": (1.0, 0.0004, 1.0)}))
    c = log.encode()["cycles"][0]
    assert c["t"] == 1797809680.131599 and c["d"] == [[0, 1.0, 0.0]]


def test_input_log_without_an_age_limit():
    log = survey.InputLog()
    log.add(_cycle(1.0, {"a": (1.0, 1.0, 1.0)}, max_age=0))
    assert log.encode()["cycles"][0]["settings"]["max_age"] is None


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
    run(bps.update_receiver_radii(hass, {"entity": TAG, "data": _layout()}))
    run(bps.update_receiver_radii(hass, {"entity": "phone", "data": _layout()}))
    rec.stop()
    run(bps.update_receiver_radii(hass, {"entity": TAG, "data": _layout()}))
    assert len(rec.inputs) == 1
    assert rec.inputs.receivers == ["probe_a", "probe_b", "probe_c"]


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
    assert raw["sensors"][0]["updated"] == 119.0
    assert [f["updated"] for f in raw["fixes"]] == [100.0]
    # A caller without inputs (older code paths) still writes a valid file.
    assert survey._raw_payload("r1", {}, stops, TAG, [], [], None, {}, [])["inputs"] is None
