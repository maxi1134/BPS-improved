"""The tracking pass solves off the event loop, in one executor job per pass.

The scipy fit (trilaterate) used to run on the event loop for every tracker and
candidate floor, so each pass held up Home Assistant for its whole length. Now
process_entities plans every tracker's solves on the loop, runs them all in
ONE executor job, and scores and publishes on the loop, yielding between
trackers. The update interval is an entry option (default 1 s). Both build on
mhoogenbosch's PR #133.
"""
import asyncio
import importlib
import logging
import sys
import threading
import types

import pytest

import bps
from bps.const import (
    DEFAULT_UPDATE_INTERVAL,
    MAX_UPDATE_INTERVAL,
    MIN_UPDATE_INTERVAL,
    OPTION_UPDATE_INTERVAL,
    clamp_update_interval,
)

SCALE = 40.0  # px per metre


# --------------------------------------------------------------------------- #
# Fixtures: trackers on a two-floor layout, without Home Assistant
# --------------------------------------------------------------------------- #
class FakeSensor:
    def __init__(self):
        self._state = None
        self._attrs = None

    def async_write_ha_state(self):
        pass


@pytest.fixture(autouse=True)
def fresh_tracking_state(monkeypatch):
    """Every test starts with no tracker history and no published fixes."""
    monkeypatch.setattr(bps, "apitricords", [])
    for name in ("_floor_probability", "_floor_challenge", "_floor_dark_cycles", "_kf_position_state"):
        monkeypatch.setattr(bps, name, {})
    for attr in ("last_r_values", "last_floor"):
        monkeypatch.setattr(bps.update_trilateration_and_zone, attr, {}, raising=False)

    async def radii_already_set(hass, eids):
        return None

    # The fixtures below carry their radii already; update_receiver_radii
    # (which reads Bermuda's sensors) has tests of its own.
    monkeypatch.setattr(bps, "update_receiver_radii", radii_already_set)


def _receivers(readings):
    return [
        {"entity_id": f"r{i}", "cords": {"x": x, "y": y, "r": d * SCALE}, "distance": d}
        for i, (x, y, d) in enumerate(readings)
    ]


# Upstairs ("Up") hears every tracker a little further away than downstairs.
DOWN = [(0, 0, 2.0), (400, 0, 8.5), (0, 400, 8.5), (400, 400, 11.0)]
UP = [(0, 0, 4.0), (400, 0, 9.0), (0, 400, 9.5)]


def _floors(down, up):
    floors = [{"name": "Down", "scale": SCALE, "receivers": _receivers(down), "zones": [], "subzones": []}]
    if up is not None:
        floors.append({"name": "Up", "scale": SCALE, "receivers": _receivers(up), "zones": [], "subzones": []})
    return floors


def _pass_data():
    """Four trackers that exercise every branch of a pass:
    a: two solvable floors; b: one; c: only two receivers (nothing to solve);
    d: no receiver hears it at all."""
    return [
        {"entity": "a", "data": {"floor": _floors(DOWN, UP)}},
        {"entity": "b", "data": {"floor": _floors([(0, 0, 6.0), (400, 0, 4.0), (0, 400, 9.0)], None)}},
        {"entity": "c", "data": {"floor": _floors(DOWN[:2], None)}},
        {"entity": "d", "data": {"floor": _floors([], None)}},
    ]


def _with_sensors(hass, entities=("a", "b", "c", "d")):
    hass.data["bps_sensors"] = {
        f"sensor.{e}_bps_{k}": FakeSensor()
        for e in entities for k in ("zone", "nearest_zone", "floor", "sub_zone")
    }
    return hass.data["bps_sensors"]


def _published():
    """What a pass published, without the wall-clock stamp."""
    return {e["ent"]: {k: v for k, v in e.items() if k != "updated"} for e in bps.apitricords}


def _threaded_executor(hass):
    """hass.async_add_executor_job the way Home Assistant does it."""
    loop = asyncio.get_running_loop()
    hass.async_add_executor_job = lambda target, *args: loop.run_in_executor(None, target, *args)


# --------------------------------------------------------------------------- #
# Off the loop, in one job
# --------------------------------------------------------------------------- #
def test_every_solve_runs_in_the_executor_never_on_the_loop(hass, monkeypatch):
    threads = []
    real = bps.trilaterate

    def recording_trilaterate(*args, **kwargs):
        threads.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(bps, "trilaterate", recording_trilaterate)

    async def main():
        _threaded_executor(hass)
        await bps.process_entities(hass, _pass_data())
        return threading.get_ident()

    loop_thread = asyncio.run(main())
    assert len(threads) == 3, "a: two floors, b: one, c and d: none"
    assert loop_thread not in threads
    assert set(_published()) == {"a", "b"}


def test_the_whole_pass_is_one_executor_job(hass):
    jobs = []
    inline = hass.async_add_executor_job

    async def counting(target, *args):
        jobs.append((target, args))
        return await inline(target, *args)

    hass.async_add_executor_job = counting
    asyncio.run(bps.process_entities(hass, _pass_data()))
    assert len(jobs) == 1
    target, args = jobs[0]
    assert target is bps._solve_floor_fits
    assert len(args[0]) == 3


def test_no_executor_job_when_nothing_needs_solving(hass):
    calls = []
    hass.async_add_executor_job = lambda *a: calls.append(a)
    data = [e for e in _pass_data() if e["entity"] in ("c", "d")]
    sensors = _with_sensors(hass)
    asyncio.run(bps.process_entities(hass, data))
    assert calls == []
    assert sensors["sensor.d_bps_nearest_zone"]._state == "unknown"


def test_a_pass_publishes_what_the_single_tracker_path_publishes(hass):
    # process_entities batches every tracker's solves; update_trilateration_and_zone
    # runs one tracker alone. Same inputs, same fixes, floor votes, radii.
    for _ in range(3):  # a few cycles, so the Kalman and floor state carry over
        asyncio.run(bps.process_entities(hass, _pass_data()))
    batched = _published()

    bps.apitricords = []
    for name in ("_floor_probability", "_floor_challenge", "_floor_dark_cycles", "_kf_position_state"):
        getattr(bps, name).clear()
    bps.update_trilateration_and_zone.last_r_values.clear()
    bps.update_trilateration_and_zone.last_floor.clear()
    for _ in range(3):
        for entry in _pass_data():
            asyncio.run(bps.update_trilateration_and_zone(hass, _pass_data(), entry["entity"]))
    assert _published() == batched
    assert set(batched) == {"a", "b"}
    assert set(batched["a"]["floors"]) == {"Down", "Up"}


def test_the_loop_serves_other_work_while_the_pass_solves(hass):
    async def main():
        loop = asyncio.get_running_loop()
        job = loop.create_future()
        submitted = asyncio.Event()
        call = []

        def slow_executor(target, *args):
            call.append((target, args))
            submitted.set()
            return job

        hass.async_add_executor_job = slow_executor
        pass_task = asyncio.create_task(bps.process_entities(hass, _pass_data()))
        await submitted.wait()
        # The solve is pending: the loop is free, and nothing is published yet.
        others = []
        loop.call_soon(others.append, "served")
        await asyncio.sleep(0)
        assert others == ["served"]
        assert not pass_task.done()
        assert bps.apitricords == []
        target, args = call[0]
        job.set_result(target(*args))
        await pass_task

    asyncio.run(main())
    assert set(_published()) == {"a", "b"}


def test_the_pass_yields_between_trackers(hass, monkeypatch):
    # Even with an executor that runs inline, a pass is not one loop step:
    # other callbacks get in between trackers, in planning and in publishing.
    order = []
    real_publish = bps._publish_trilateration

    async def recording_publish(hass, data, plan, fits):
        order.append(("publish", plan["entity"]))
        await real_publish(hass, data, plan, fits)

    real_plan = bps._plan_floor_solves

    def recording_plan(data, entity):
        order.append(("plan", entity))
        return real_plan(data, entity)

    monkeypatch.setattr(bps, "_publish_trilateration", recording_publish)
    monkeypatch.setattr(bps, "_plan_floor_solves", recording_plan)

    async def ticker():
        while True:
            order.append("tick")
            await asyncio.sleep(0)

    async def main():
        tick = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        order.clear()
        await bps.process_entities(hass, _pass_data())
        tick.cancel()

    asyncio.run(main())
    steps = [o for o in order if o != "tick"]
    assert len(steps) == 8
    for before, after in zip(order, order[1:]):
        assert not (before != "tick" and after != "tick"), f"{before} and {after} ran in one loop step"


# --------------------------------------------------------------------------- #
# Passes never overlap; a cancelled pass publishes nothing
# --------------------------------------------------------------------------- #
def test_a_pass_cannot_overlap_the_next(hass, monkeypatch):
    events = []
    real_process = bps.process_entities

    async def recording_process(hass, data):
        events.append("start")
        try:
            await real_process(hass, data)
        finally:
            events.append("end")

    monkeypatch.setattr(bps, "process_entities", recording_process)
    sensor_ids = [f"sensor.{e}_distance_to_r{i}" for e in ("a", "b", "c") for i in range(2)]
    monkeypatch.setattr(bps, "_bermuda_distance_sensor_ids", lambda hass: sensor_ids)
    layout = {"floor": _floors(DOWN, UP)}
    hass.data.setdefault("bps", {})["layout"] = layout
    for attr in ("last_liveness", "last_selftest", "last_history_flush"):
        monkeypatch.setattr(bps.update_tracked_entities, attr, 1e18, raising=False)

    real_sleep = asyncio.sleep

    class Done(Exception):
        pass

    async def loop_sleep(delay, *a, **k):
        events.append(("sleep", delay))
        if events.count("end") >= 2:
            raise Done
        return await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", loop_sleep)
    monkeypatch.setattr(bps, "secToUpdate", 3)

    async def main():
        loop = asyncio.get_running_loop()
        jobs = []

        def slow_executor(target, *args):
            fut = loop.create_future()
            jobs.append((fut, target, args))
            return fut

        hass.async_add_executor_job = slow_executor
        task = asyncio.create_task(bps.update_tracked_entities(hass))
        for expected in (1, 2):
            while len(jobs) < expected:
                await real_sleep(0)
            # A slow solve: whatever else runs meanwhile, no second pass starts.
            for _ in range(20):
                await real_sleep(0)
            assert events.count("start") == expected
            assert events.count("end") == expected - 1
            fut, target, args = jobs[-1]
            fut.set_result(target(*args))
        with pytest.raises(Done):
            await task

    asyncio.run(main())
    assert events == ["start", "end", ("sleep", 3), "start", "end", ("sleep", 3)]


def test_a_pass_cancelled_while_solving_publishes_nothing(hass):
    sensors = _with_sensors(hass)
    inline = hass.async_add_executor_job

    async def main():
        loop = asyncio.get_running_loop()
        job = loop.create_future()
        submitted = asyncio.Event()

        def slow_executor(target, *args):
            submitted.set()
            return job

        hass.async_add_executor_job = slow_executor
        task = asyncio.create_task(bps.process_entities(hass, _pass_data()))
        await submitted.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert bps.apitricords == []
    assert bps.update_trilateration_and_zone.last_r_values == {}
    assert bps.update_trilateration_and_zone.last_floor == {}
    assert all(s._state is None for s in sensors.values())

    # The next pass starts clean and publishes normally.
    hass.async_add_executor_job = inline
    asyncio.run(bps.process_entities(hass, _pass_data()))
    assert set(_published()) == {"a", "b"}


# --------------------------------------------------------------------------- #
# One tracker's failure costs only that tracker
# --------------------------------------------------------------------------- #
def test_a_failing_solve_costs_only_its_own_tracker(hass, monkeypatch):
    real = bps.trilaterate
    b_first_receiver = (0, 0, 6.0 * SCALE)

    def trilaterate(points, **kwargs):
        if tuple(points[0][:3]) == b_first_receiver:
            raise ValueError("Residuals are not finite in the initial point")
        return real(points, **kwargs)

    monkeypatch.setattr(bps, "trilaterate", trilaterate)
    sensors = _with_sensors(hass)
    with pytest.raises(ValueError, match="not finite"):
        asyncio.run(bps.process_entities(hass, _pass_data()))
    assert set(_published()) == {"a"}
    assert "b" not in bps.update_trilateration_and_zone.last_r_values
    assert "a" in bps.update_trilateration_and_zone.last_r_values
    assert sensors["sensor.d_bps_nearest_zone"]._state == "unknown"


def test_a_failing_plan_costs_only_its_own_tracker(hass, monkeypatch):
    async def radii(hass, eids):
        if eids["entity"] == "a":
            raise KeyError("scale")

    monkeypatch.setattr(bps, "update_receiver_radii", radii)
    with pytest.raises(KeyError):
        asyncio.run(bps.process_entities(hass, _pass_data()))
    assert set(_published()) == {"b"}


def test_only_the_first_error_is_raised(hass, monkeypatch):
    async def radii(hass, eids):
        if eids["entity"] in ("a", "b"):
            raise RuntimeError(f"radii {eids['entity']}")

    monkeypatch.setattr(bps, "update_receiver_radii", radii)
    with pytest.raises(RuntimeError, match="radii a"):
        asyncio.run(bps.process_entities(hass, _pass_data()))


def test_the_first_tracker_s_error_is_raised_whatever_the_step(hass, monkeypatch):
    # a fails in its solve (found at publish), b already in its plan: the gather
    # ran a to its end before b started, so a's error is the one it raised.
    real = bps.trilaterate

    def trilaterate(points, **kwargs):
        if tuple(points[0][:3]) == (0, 0, 2.0 * SCALE):
            raise ValueError("a's solve")
        return real(points, **kwargs)

    async def radii(hass, eids):
        if eids["entity"] == "b":
            raise RuntimeError("b's radii")

    monkeypatch.setattr(bps, "trilaterate", trilaterate)
    monkeypatch.setattr(bps, "update_receiver_radii", radii)
    with pytest.raises(ValueError, match="a's solve"):
        asyncio.run(bps.process_entities(hass, _pass_data()))


def test_solve_floor_fits_keeps_going_after_a_bad_job():
    good = [(0, 0, 100.0), (400, 0, 340.0), (0, 400, 340.0)]
    bad = [(0, 0, float("nan")), (400, 0, 340.0), (0, 400, 340.0)]
    fits = bps._solve_floor_fits([(bad, None, 1e-3), (good, None, 1e-3), (good[:2], None, 1e-3)])
    assert isinstance(fits[0], ValueError)
    assert fits[1] == bps.trilaterate(good)
    assert fits[2] is None  # fewer than three points: trilaterate's own None


def test_a_floor_that_does_not_converge_is_skipped_quietly(hass, monkeypatch):
    real = bps.trilaterate
    b_first_receiver = (0, 0, 6.0 * SCALE)

    def trilaterate(points, **kwargs):
        if tuple(points[0][:3]) == b_first_receiver:
            return None  # trilaterate's own "did not converge"
        return real(points, **kwargs)

    monkeypatch.setattr(bps, "trilaterate", trilaterate)
    asyncio.run(bps.process_entities(hass, _pass_data()))  # no error raised
    assert set(_published()) == {"a"}
    assert "b" in bps.update_trilateration_and_zone.last_r_values


def test_the_first_publish_error_is_the_one_raised(hass, monkeypatch):
    real = bps.trilaterate
    marks = {(0, 0, 2.0 * SCALE): "a fails", (0, 0, 6.0 * SCALE): "b fails"}

    def trilaterate(points, **kwargs):
        mark = marks.get(tuple(points[0][:3]))
        if mark:
            raise ValueError(mark)
        return real(points, **kwargs)

    monkeypatch.setattr(bps, "trilaterate", trilaterate)
    with pytest.raises(ValueError, match="a fails"):
        asyncio.run(bps.process_entities(hass, _pass_data()))
    assert bps.apitricords == []


def test_the_single_tracker_path_also_solves_in_the_executor(hass, monkeypatch):
    threads = []
    real = bps.trilaterate

    def recording_trilaterate(*args, **kwargs):
        threads.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(bps, "trilaterate", recording_trilaterate)

    async def main():
        _threaded_executor(hass)
        await bps.update_trilateration_and_zone(hass, _pass_data(), "a")
        return threading.get_ident()

    loop_thread = asyncio.run(main())
    assert len(threads) == 2 and loop_thread not in threads
    assert set(_published()) == {"a"}


def test_the_fit_stays_on_the_floor(hass):
    # Every receiver reads as if the tracker were 30 m away, far off this
    # 10 m map: unbounded, the fit runs off the map. The planned solve carries
    # the floor's bounds, so the published fix sits on their edge instead.
    far = [(0, 0, 30.0), (400, 0, 32.0), (0, 400, 32.0), (400, 400, 34.0)]
    data = [{"entity": "a", "data": {"floor": _floors(far, None)}}]
    plan = bps._plan_floor_solves(data, "a")
    minx, miny, maxx, maxy = plan["floors"][0]["bounds"]
    assert plan["jobs"][0][2] == bps.MIN_WEIGHT_RADIUS_M * SCALE
    ux, uy = bps.trilaterate(plan["floors"][0]["weighted"], min_weight_radius=plan["jobs"][0][2])
    assert not (minx <= ux <= maxx and miny <= uy <= maxy), "fixture: the unbounded fit must leave the map"
    asyncio.run(bps.process_entities(hass, data))
    x, y = _published()["a"]["raw"]
    assert minx - 0.01 <= x <= maxx + 0.01 and miny - 0.01 <= y <= maxy + 0.01
    assert min(abs(x - minx), abs(x - maxx), abs(y - miny), abs(y - maxy)) < 0.01


def test_the_elected_floor_is_solved_even_below_the_cut():
    # FLOOR_CANDIDATES floors are solved, nearest first; the elected floor is
    # always solved too, however far down the ranking it falls this cycle.
    floors = [
        {"name": f"F{k}", "scale": SCALE, "receivers": _receivers([(0, 0, 1.0 + k), (400, 0, 8.0), (0, 400, 8.0)]),
         "zones": [], "subzones": []}
        for k in range(bps.FLOOR_CANDIDATES + 2)
    ]
    data = [{"entity": "a", "data": {"floor": floors}}]
    last = f"F{bps.FLOOR_CANDIDATES + 1}"
    assert [f["name"] for f in bps._plan_floor_solves(data, "a")["floors"]] == [
        f"F{k}" for k in range(bps.FLOOR_CANDIDATES)]
    bps.update_trilateration_and_zone.last_floor["a"] = last
    plan = bps._plan_floor_solves(data, "a")
    assert [f["name"] for f in plan["floors"]][-1] == last
    assert len(plan["jobs"]) == bps.FLOOR_CANDIDATES + 1


# --------------------------------------------------------------------------- #
# The update interval option (ported from PR #133)
# --------------------------------------------------------------------------- #
def _config(options):
    return types.SimpleNamespace(options=options)


def test_default_interval_is_the_historical_one_second(hass):
    assert DEFAULT_UPDATE_INTERVAL == 1
    assert bps._configured_update_interval(hass, _config({})) == 1


def test_interval_is_read_from_the_entry_options(hass):
    assert bps._configured_update_interval(hass, _config({OPTION_UPDATE_INTERVAL: 5})) == 5


def test_interval_is_clamped_to_the_allowed_range(hass):
    assert bps._configured_update_interval(hass, _config({OPTION_UPDATE_INTERVAL: 0})) == MIN_UPDATE_INTERVAL
    assert bps._configured_update_interval(hass, _config({OPTION_UPDATE_INTERVAL: 999})) == MAX_UPDATE_INTERVAL
    assert bps._configured_update_interval(hass, _config({OPTION_UPDATE_INTERVAL: 10})) == 10
    assert bps._configured_update_interval(hass, _config({OPTION_UPDATE_INTERVAL: 11})) == 10
    assert bps._configured_update_interval(hass, _config({OPTION_UPDATE_INTERVAL: 1})) == 1


def test_garbage_interval_falls_back_to_the_default(hass):
    for bad in ("fast", None, [], {}, float("nan"), float("inf")):
        assert bps._configured_update_interval(hass, _config({OPTION_UPDATE_INTERVAL: bad})) == (
            DEFAULT_UPDATE_INTERVAL
        )


def test_the_slowest_interval_keeps_the_kalman_smoothing(monkeypatch):
    # The filter caps its step at KF_MAX_DT_S and starts over after a gap of
    # KF_MAX_GAP_S. At the slowest allowed interval (plus a slow pass) it must
    # still be smoothing: a tracker walking 1 m per pass builds up velocity.
    # At #133's old 30 s ceiling it started over on every pass.
    clock = types.SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(bps, "time", types.SimpleNamespace(time=lambda: clock.now))

    def walk(interval):
        bps._kf_position_state.pop("walker", None)
        for step in range(6):
            bps._kalman_position_update("walker", "F", (step * SCALE, 0.0), SCALE, None)
            clock.now += interval
        return bps._kf_position_state["walker"]["x"][2]  # x velocity, px/s

    assert walk(MAX_UPDATE_INTERVAL + 0.5) > 0
    assert walk(30.5) == 0


def test_a_stored_interval_outside_the_range_is_clamped_for_the_form(monkeypatch):
    # The options form pre-fills the stored value; clamped, so a value from a
    # hand edit or another build can't make the form refuse its own default.
    flow = _load_config_flow(monkeypatch, _recording_voluptuous())
    for stored, shown in ((45, 10), (0, 1), ("abc", 1), (None, 1), (4, 4)):
        schema = _options_form(flow, {OPTION_UPDATE_INTERVAL: stored})
        assert schema[("required", OPTION_UPDATE_INTERVAL, shown)] is not None
    schema = _options_form(flow, {})
    assert ("required", OPTION_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL) in schema
    validator = schema[("required", OPTION_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)]
    assert ("range", MIN_UPDATE_INTERVAL, MAX_UPDATE_INTERVAL) in validator


def test_the_options_form_validates_with_real_voluptuous(monkeypatch):
    monkeypatch.delitem(sys.modules, "voluptuous")
    vol = pytest.importorskip("voluptuous")
    flow = _load_config_flow(monkeypatch, vol)
    schema = _options_form(flow, {OPTION_UPDATE_INTERVAL: 45, "show_sidebar_panel": False})
    assert schema({}) == {OPTION_UPDATE_INTERVAL: 10, "show_sidebar_panel": False}
    assert schema({OPTION_UPDATE_INTERVAL: "5"})[OPTION_UPDATE_INTERVAL] == 5
    for bad in (0, 11, "fast"):
        with pytest.raises(vol.Invalid):
            schema({OPTION_UPDATE_INTERVAL: bad})
    assert _options_form(flow, {})({})[OPTION_UPDATE_INTERVAL] == DEFAULT_UPDATE_INTERVAL


def test_clamp_update_interval():
    assert [clamp_update_interval(v) for v in (1, 5, 10, 11, 0, -3, 2.9, "7", True)] == [1, 5, 10, 10, 1, 1, 2, 7, 1]
    for bad in ("fast", None, [], {}, float("nan"), float("inf")):
        assert clamp_update_interval(bad) == DEFAULT_UPDATE_INTERVAL


def _recording_voluptuous():
    """voluptuous stand-in whose markers record what the form asked for."""
    return types.SimpleNamespace(
        Schema=lambda d: d,
        Required=lambda key, default=None: ("required", key, default),
        Optional=lambda key, default=None: ("optional", key, default),
        All=lambda *validators: validators,
        Coerce=lambda kind: ("coerce", kind),
        Range=lambda min=None, max=None: ("range", min, max),
    )


def _load_config_flow(monkeypatch, vol):
    """Import config_flow afresh against the given voluptuous and a minimal
    homeassistant.config_entries; it is dropped again after the test."""
    class ConfigFlow:
        def __init_subclass__(cls, domain=None, **kwargs):
            super().__init_subclass__(**kwargs)

    class OptionsFlow:
        def async_show_form(self, step_id, data_schema):
            return data_schema

        def async_create_entry(self, title, data):
            return data

    entries = types.ModuleType("homeassistant.config_entries")
    entries.ConfigFlow, entries.OptionsFlow = ConfigFlow, OptionsFlow
    monkeypatch.setitem(sys.modules, "homeassistant.config_entries", entries)
    monkeypatch.setattr(sys.modules["homeassistant"], "config_entries", entries, raising=False)
    monkeypatch.setitem(sys.modules, "voluptuous", vol)
    sys.modules.pop("bps.config_flow", None)
    module = importlib.import_module("bps.config_flow")
    sys.modules.pop("bps.config_flow", None)
    monkeypatch.delattr(bps, "config_flow", raising=False)
    return module


def _options_form(flow, options):
    entry = types.SimpleNamespace(options=options)
    return asyncio.run(flow.BPSOptionsFlow(entry).async_step_init())


def test_yaml_style_config_reads_the_entry(hass):
    # async_setup is also reached with a plain config dict (no .options): the
    # interval then comes from the first BPS config entry, if any.
    entry = types.SimpleNamespace(options={OPTION_UPDATE_INTERVAL: 7})
    hass.config_entries = types.SimpleNamespace(async_entries=lambda _domain: [entry])
    assert bps._configured_update_interval(hass, {}) == 7
    hass.config_entries = types.SimpleNamespace(async_entries=lambda _domain: [])
    assert bps._configured_update_interval(hass, {}) == DEFAULT_UPDATE_INTERVAL


def test_setup_hands_the_interval_to_the_tracking_loop(hass, monkeypatch, tmp_path, caplog):
    # The interval is the module global the loop sleeps on. Setting it inside
    # async_setup's nested initialize_bps would only bind a local there.
    monkeypatch.setattr(bps, "secToUpdate", 1)

    async def nothing(*a, **k):
        return None

    for name in ("migrate_legacy", "load_bps_data", "restore_position_history",
                 "async_restore_calibration_state", "async_start_auto_if_enabled",
                 "async_setup_survey"):
        monkeypatch.setattr(bps, name, nothing)
    created = []

    def create_task(coro):
        created.append(coro.__name__)
        coro.close()

    hass.http = types.SimpleNamespace(register_view=lambda view: None)
    hass.is_running = True
    hass.async_create_task = create_task
    hass.bus = types.SimpleNamespace(async_listen_once=lambda *a, **k: None,
                                     async_listen=lambda *a, **k: (lambda: None))
    hass.data["bps_views_registered"] = True
    entry = types.SimpleNamespace(options={OPTION_UPDATE_INTERVAL: 5, "show_sidebar_panel": False})
    with caplog.at_level(logging.ERROR, logger="bps"):
        assert asyncio.run(bps.async_setup(hass, entry)) is True
    # A setup step failing quietly (it is caught and logged) must not pass.
    assert not caplog.records, [r.getMessage() for r in caplog.records]
    assert created == ["update_tracked_entities"]
    assert bps.secToUpdate == 5
