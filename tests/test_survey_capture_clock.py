"""The survey capture and the Kalman filter read one clock per tracker per pass.

Beta only: this is where #152 (one executor job per pass) meets the robot
survey's input capture (#140). The capture stamps the time a tracker's
readings were read; the Kalman steps by the time between fixes. Before #152
both were read a few milliseconds apart. Since #152 the pass's executor job
sits between reading and publishing, so a clock read at publish time would be
the job's length later, and a replay of the capture would step the filter by
a different dt than the live pass did. update_receiver_radii now stamps the
read time once, and the Kalman uses it.
"""
import asyncio
import types

import pytest

import bps
from bps import survey as survey_mod
from bps.const import DOMAIN, SURVEY_CAPTURE_KEY

import test_zone_cache as zc

SOLVE_S = 0.08  # what the pass's one executor job costs, on the test clock


@pytest.fixture(autouse=True)
def fresh_tracking_state(monkeypatch):
    monkeypatch.setattr(bps, "apitricords", [])
    for name in ("_floor_probability", "_floor_challenge", "_floor_dark_cycles", "_kf_position_state"):
        monkeypatch.setattr(bps, name, {})
    for attr in ("last_r_values", "last_floor"):
        monkeypatch.setattr(bps.update_trilateration_and_zone, attr, {}, raising=False)


def _run_passes(monkeypatch, hass, passes=5):
    """Real passes over the zone-cache walk, the executor job taking SOLVE_S.
    Yields (clock at the start of the pass, the pass's data) after each."""
    states = {}
    hass.states = types.SimpleNamespace(get=states.get)
    clock = zc._Clock(1_800_000_000.0)
    monkeypatch.setattr(bps, "time", clock)

    async def executor(func, *args):
        if func is bps._solve_floor_fits:
            clock.now += SOLVE_S
        return func(*args)

    hass.async_add_executor_job = executor
    layout = zc._tracking_layout()
    for cycle in range(passes):
        clock.now += 1.0
        start = clock.now
        states.clear()
        states.update(zc._readings(cycle, clock.now))
        data = [{"entity": e, "data": bps._clone_layout_for_entity(layout), "source": layout}
                for e in zc.TRACKERS]
        asyncio.run(bps.process_entities(hass, data))
        yield start, data


def test_the_capture_and_the_kalman_share_one_clock(hass, monkeypatch):
    log = survey_mod.InputLog()
    hass.data[DOMAIN] = {SURVEY_CAPTURE_KEY: {"ro_tag": log.add}}
    seen = 0
    for start, _data in _run_passes(monkeypatch, hass):
        t_capture = log.cycles[-1][0]
        assert t_capture == start
        assert bps._kf_position_state["ro_tag"]["ts"] == t_capture
        seen += 1
    assert seen == 5 and len(log.cycles) == 5


def test_every_tracker_s_kalman_steps_on_its_read_time(hass, monkeypatch):
    # Not only the surveyed tag: every tracker's filter steps by the time
    # between its readings, not by when the pass's job happened to end.
    for start, data in _run_passes(monkeypatch, hass):
        published = {e["ent"] for e in bps.apitricords}
        assert published, "the walk publishes fixes"
        for eids in data:
            assert eids["t"] == start
            if eids["entity"] in published:
                assert bps._kf_position_state[eids["entity"]]["ts"] == start


def test_the_kalman_clock_falls_back_to_the_call_time(monkeypatch):
    clock = zc._Clock(1_800_000_100.0)
    monkeypatch.setattr(bps, "time", clock)
    monkeypatch.setattr(bps, "_kf_position_state", {})
    bps._kalman_position_update("x", "G", (10.0, 10.0), 40.0, None)
    assert bps._kf_position_state["x"]["ts"] == clock.now
    bps._kalman_position_update("x", "G", (11.0, 10.0), 40.0, None, now=clock.now + 0.5)
    assert bps._kf_position_state["x"]["ts"] == clock.now + 0.5
