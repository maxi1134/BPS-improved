"""While a robot survey records its tag, the tracking loop runs every second.

Beta only: this is where #152 (solve off the loop, update_interval option)
meets the robot survey. The option can slow passes to 10 s, but each survey
stop counts the fixes it hears after its settle time and wants a few, so at
10 s some stops would fail as "tag not heard". _tracking_interval keeps the
passes at 1 s for as long as a SurveyRecorder has its capture hook in.
"""
import asyncio
import types

import pytest

import bps
from bps import survey
from bps.const import DOMAIN, SURVEY_CAPTURE_KEY


class _Done:
    """A background task that has already finished (the recorder's own loop
    isn't what these tests are about)."""

    def __init__(self, coro):
        coro.close()

    def done(self):
        return True

    def cancel(self):
        pass


def _recorder(hass, tracker="tag"):
    hass.async_create_background_task = lambda coro, name: _Done(coro)
    return survey.SurveyRecorder(hass, tracker, {})


def test_no_survey_keeps_the_configured_interval(hass, monkeypatch):
    monkeypatch.setattr(bps, "secToUpdate", 10)
    assert bps._tracking_interval(hass) == 10
    hass.data[DOMAIN] = {}
    assert bps._tracking_interval(hass) == 10
    hass.data[DOMAIN][SURVEY_CAPTURE_KEY] = {}
    assert bps._tracking_interval(hass) == 10


def test_a_recording_survey_runs_passes_every_second(hass, monkeypatch):
    monkeypatch.setattr(bps, "secToUpdate", 10)
    rec = _recorder(hass).start()
    assert bps._tracking_interval(hass) == 1
    rec.stop()
    # stop() leaves an empty hook table behind: that's no survey.
    assert hass.data[DOMAIN][SURVEY_CAPTURE_KEY] == {}
    assert bps._tracking_interval(hass) == 10


def test_the_interval_comes_back_only_when_the_last_recorder_stops(hass, monkeypatch):
    monkeypatch.setattr(bps, "secToUpdate", 7)
    first = _recorder(hass, "tag").start()
    second = _recorder(hass, "other_tag").start()
    first.stop()
    assert bps._tracking_interval(hass) == 1
    second.stop()
    assert bps._tracking_interval(hass) == 7


def test_one_second_stays_one_second(hass, monkeypatch):
    monkeypatch.setattr(bps, "secToUpdate", 1)
    _recorder(hass).start()
    assert bps._tracking_interval(hass) == 1


@pytest.mark.parametrize("data", [
    None,
    {DOMAIN: []},
    {DOMAIN: {SURVEY_CAPTURE_KEY: ["tag"]}},
    {DOMAIN: {SURVEY_CAPTURE_KEY: "tag"}},
])
def test_odd_data_keeps_the_configured_interval(monkeypatch, data):
    monkeypatch.setattr(bps, "secToUpdate", 4)
    assert bps._tracking_interval(types.SimpleNamespace(data=data)) == 4


def test_the_tracking_loop_sleeps_one_second_while_a_survey_records(hass, monkeypatch):
    """The loop itself: 10 s, then 1 s while a recorder runs, then 10 s again."""
    passes = []

    async def one_pass(hass, data):
        passes.append(len(data))

    monkeypatch.setattr(bps, "process_entities", one_pass)
    sensor_ids = [f"sensor.{e}_distance_to_r{i}" for e in ("a", "b", "c") for i in range(2)]
    monkeypatch.setattr(bps, "_bermuda_distance_sensor_ids", lambda hass: sensor_ids)
    monkeypatch.setattr(bps.links_mod, "refresh_due", lambda hass, now: False)
    hass.data.setdefault(DOMAIN, {})["layout"] = {"floor": []}
    for attr in ("last_liveness", "last_selftest", "last_history_flush"):
        monkeypatch.setattr(bps.update_tracked_entities, attr, 1e18, raising=False)
    monkeypatch.setattr(bps, "secToUpdate", 10)

    real_sleep = asyncio.sleep
    delays = []
    recorder = _recorder(hass)

    class Stop(Exception):
        pass

    async def loop_sleep(delay, *a, **k):
        delays.append(delay)
        if len(delays) == 1:
            recorder.start()      # a survey starts during the first sleep
        elif len(delays) == 2:
            recorder.stop()       # and is over by the end of the second
        else:
            raise Stop
        return await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", loop_sleep)
    with pytest.raises(Stop):
        asyncio.run(bps.update_tracked_entities(hass))
    assert passes == [3, 3, 3]
    assert delays == [10, 1, 10]
