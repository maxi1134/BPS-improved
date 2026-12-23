"""Runs nobody starts from the panel: Home Assistant's bps.start_survey /
bps.stop_survey actions, and the optional schedule (every N days, inside a
window of the day). Both go through the panel's own Start, with every check
it makes, and plan new spots first once a run has driven the plan."""
import asyncio
import datetime
import re
import time
from pathlib import Path

import pytest

import bps
from bps import survey
from homeassistant.exceptions import HomeAssistantError
from test_survey import ADMIN, TRACKER, USER, VAC, Env

YAML = Path(bps.__file__).parent / "services.yaml"


def _at(hour, minute=0, day=23):
    return datetime.datetime(2026, 12, day, hour, minute)


def _sched(**kw):
    return {**survey._default_schedule(), "enabled": True, **kw}


# --------------------------------------------------------------------------- #
# When the schedule is due
# --------------------------------------------------------------------------- #
def test_the_schedule_is_due_inside_its_window_every_n_days():
    s = _sched(every_days=7, start="10:00", end="16:00")
    assert survey.schedule_due(s, _at(10, 0), None)
    assert survey.schedule_due(s, _at(15, 59), None)
    assert not survey.schedule_due(s, _at(16, 0), None)          # the end is out
    assert not survey.schedule_due(s, _at(9, 59), None)
    assert not survey.schedule_due({**s, "enabled": False}, _at(12), None)
    # Every 7 days since the last run started, less 12 hours: a run that
    # started at 10:40 lets next week's start at 10:00.
    last = _at(10, 40, day=16).timestamp()
    assert survey.schedule_due(s, _at(10, 0, day=23), last)
    assert not survey.schedule_due(s, _at(15, 59, day=22), last)
    # Every day: never twice in one window.
    daily = _sched(every_days=1, start="10:00", end="16:00")
    assert not survey.schedule_due(daily, _at(15, 0), _at(10, 15).timestamp())
    assert survey.schedule_due(daily, _at(10, 0, day=24), _at(15, 50).timestamp())


def test_a_window_can_span_midnight():
    s = _sched(every_days=1, start="22:30", end="02:00")
    assert survey.schedule_due(s, _at(23, 0), None)
    assert survey.schedule_due(s, _at(1, 59, day=24), None)
    assert not survey.schedule_due(s, _at(2, 0, day=24), None)
    assert not survey.schedule_due(s, _at(12, 0), None)
    # Started at 23:00: not again after midnight, the same night.
    assert not survey.schedule_due(s, _at(0, 30, day=24), _at(23, 0).timestamp())
    assert survey.schedule_due(s, _at(22, 30, day=24), _at(23, 0).timestamp())


def test_the_schedules_settings_are_checked():
    base = survey._default_schedule()
    assert base == {"enabled": False, "every_days": 7, "start": "10:00", "end": "16:00"}
    ok = survey._schedule_from({"enabled": True, "every_days": 3, "start": "08:15", "end": "09:00"},
                               base, strict=True)
    assert ok == {"enabled": True, "every_days": 3, "start": "08:15", "end": "09:00"}
    for bad in ({"enabled": "yes"}, {"every_days": 0}, {"every_days": 31}, {"every_days": 2.5},
                {"every_days": True}, {"start": "7:00"}, {"end": "24:00"}, {"start": 10},
                {"start": "16:00"}):
        with pytest.raises(survey.SurveyError):
            survey._schedule_from(bad, base, strict=True)
    # From the Store, a bad value keeps the default instead.
    assert survey._schedule_from({"every_days": "x", "start": "16:00", "enabled": True}, base,
                                 strict=False) == {**base, "enabled": True}
    state = survey._normalize_state({"schedule": None, "schedule_last": "x"})
    assert state["schedule"] == base and state["schedule_last"] is None


# --------------------------------------------------------------------------- #
# The panel's side
# --------------------------------------------------------------------------- #
def test_the_panel_sets_the_schedule(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        status, st = await env.get()
        assert st["schedule"] == {**survey._default_schedule(), "last": None,
                                  "look_min": 15, "days_max": survey.SCHEDULE_DAYS_MAX}
        status, st = await env.post("schedule", enabled=True)
        assert status == 200 and st["schedule"]["enabled"] is True
        status, st = await env.post("schedule", every_days=2, start="09:00")
        assert status == 200 and st["schedule"]["every_days"] == 2 and st["schedule"]["start"] == "09:00"
        assert env.stored()["schedule"] == {"enabled": True, "every_days": 2, "start": "09:00",
                                            "end": "16:00"}
        status, res = await env.post("schedule", end="09:00")
        assert status == 400 and "differ" in res["error"]
        status, res = await env.post("schedule", enabled=False, user=USER)
        assert status == 400 and env.stored()["schedule"]["enabled"] is True
    asyncio.run(main())


def test_the_plan_keeps_its_options(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        res = await env.ready(spacing=2.0, edge_margin=0.5, new_spots=True)
        assert res["plan"]["options"] == {"spacing": 2.0, "per_room": 1, "edge_margin": 0.5,
                                          "new_spots": True}
        assert env.mgr._plan_driven() is False
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# The actions
# --------------------------------------------------------------------------- #
class _Call:
    def __init__(self, data=None, user_id=None):
        self.data = data or {}
        self.context = survey.Context(user_id=user_id)


async def _service(env, name, **data):
    await survey.async_setup_survey(env.hass)
    handler = env.hass.data["_admin_services"][("bps", name)]
    return await handler(_Call(data))


def test_an_automation_starts_and_stops_a_run(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        # Nothing set up yet: it says why.
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey")
        assert str(err.value).startswith("Robot survey: Not starting:")
        await env.ready()
        env.world.advance(5)
        created = env.mgr.data["plan"]["created"]
        await _service(env, "start_survey", max_spots=2, dwell=60)
        assert env.mgr.active
        run = env.mgr.run
        assert len(run["targets"]) == 2       # the fields reach the panel's own Start
        assert any("started by an automation" in m["msg"] for m in run["log"])
        assert env.mgr.data["plan"]["created"] == created       # nothing drove it yet
        # A second start while it runs: refused.
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey")
        assert "already running" in str(err.value)
        await _service(env, "stop_survey")
        await env.mgr.task
        assert env.stored()["runs"][0]["ended"].startswith("stopped")
        # Stopping when nothing runs does nothing.
        await _service(env, "stop_survey")
    asyncio.run(main())


def test_an_automation_plans_new_spots_once_a_run_drove_the_plan(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready(spacing=2.0)
        env.world.advance(5)
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        await env.mgr.task
        first = env.mgr.data["plan"]
        assert env.mgr._plan_driven()
        # new_plan false: the same plan again.
        env.world.advance(600)
        await _service(env, "start_survey", max_spots=1, dwell=60, new_plan=False)
        assert env.mgr.data["plan"]["created"] == first["created"]
        await env.mgr.task
        # By default: planned again, with the last plan's settings and new spots.
        env.world.advance(600)
        planned = []
        real_plan = survey.SurveyManager._act_plan

        async def spy(self, body, context):
            planned.append(dict(body))
            return await real_plan(self, body, context)
        monkeypatch.setattr(survey.SurveyManager, "_act_plan", spy)
        await _service(env, "start_survey", max_spots=1, dwell=60)
        assert planned == [{"spacing": 2.0, "per_room": 1, "edge_margin": first["options"]["edge_margin"],
                            "new_spots": True}]
        assert env.mgr.data["plan"]["options"]["new_spots"] is True
        await env.mgr.task
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", new_plan="yes")
        assert "new_plan" in str(err.value)
    asyncio.run(main())


def test_an_automation_gets_the_first_reason_a_start_is_refused(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.status = "idle"            # off its dock
        env.world.publish_states()
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey")
        assert str(err.value).startswith("Robot survey: Not starting:")
        assert not env.mgr.active
        bps_off = env.hass.data.pop("bps_initialized")
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey")
        assert "not running" in str(err.value)
        env.hass.data["bps_initialized"] = bps_off
    asyncio.run(main())


def test_the_actions_are_described(tmp_path):
    text = YAML.read_text(encoding="utf-8")
    assert re.search(r"^start_survey:", text, re.M) and re.search(r"^stop_survey:", text, re.M)
    dwell = re.search(r"dwell:.*?min: (\d+)\s+max: (\d+)", text, re.S)
    assert (float(dwell.group(1)), float(dwell.group(2))) == (survey.DWELL_MIN_S, survey.DWELL_MAX_S)
    assert "max_spots:" in text and "new_plan:" in text and "default: true" in text


# --------------------------------------------------------------------------- #
# The schedule's looks
# --------------------------------------------------------------------------- #
def _window_around(now):
    lo = (now - datetime.timedelta(hours=1)).strftime("%H:%M")
    hi = (now + datetime.timedelta(hours=1)).strftime("%H:%M")
    return {"start": lo, "end": hi}


def test_a_due_schedule_starts_a_run_and_retries_a_refusal(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        now = datetime.datetime.fromtimestamp(time.time())
        env.mgr.schedule_options["now"] = lambda: now
        # Off: nothing.
        assert await env.mgr.schedule_tick() is None
        env.mgr.data["schedule"] = {**_sched(every_days=7), **_window_around(now)}
        # Off its dock: refused, kept, tried again at the next look.
        env.world.status = "idle"
        env.world.publish_states()
        last = await env.mgr.schedule_tick()
        assert last["run"] is None and "Not starting" in last["why"] and not env.mgr.active
        status, st = await env.get()
        assert st["schedule"]["last"]["why"] == last["why"]
        env.world.status = "charging"
        env.world.publish_states()
        env.world.advance(5)
        last = await env.mgr.schedule_tick()
        assert last["why"] is None and last["run"] == env.mgr.run["id"] and env.mgr.active
        assert any("started by the schedule" in m["msg"] for m in env.mgr.run["log"])
        # Never while a run is on.
        assert await env.mgr.schedule_tick() is None
        env.mgr.run["stopping"] = True
        env.mgr.link.request_stop()
        await env.mgr.task
        # Just ran: not again for 7 days, even with the run deleted from the list.
        assert await env.mgr.schedule_tick() is None
        env.mgr.data["runs"] = []
        assert await env.mgr.schedule_tick() is None
        # Outside the window: nothing.
        env.mgr.data["schedule"] = {**_sched(every_days=1), "start": (now + datetime.timedelta(hours=2)).strftime("%H:%M"),
                                    "end": (now + datetime.timedelta(hours=3)).strftime("%H:%M")}
        env.mgr.data["schedule_last"] = None
        assert await env.mgr.schedule_tick() is None
        # Home Assistant stopping, or BPS not running: nothing.
        env.mgr.data["schedule"] = {**_sched(every_days=1), **_window_around(now)}
        env.mgr._ha_stopping = True
        assert await env.mgr.schedule_tick() is None
        env.mgr._ha_stopping = False
        flag = env.hass.data.pop("bps_initialized")
        assert await env.mgr.schedule_tick() is None
        env.hass.data["bps_initialized"] = flag
    asyncio.run(main())


def test_the_schedule_never_looks_at_startup_and_stops_with_bps(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        events = []
        gate = asyncio.Event()

        async def pause(seconds):
            events.append(("pause", seconds))
            if len([e for e in events if e[0] == "pause"]) > 2:
                await gate.wait()

        async def tick():
            events.append(("tick",))
            if len(events) == 2:
                raise RuntimeError("one bad look")
        env.mgr.schedule_options["pause"] = pause
        monkeypatch.setattr(env.mgr, "schedule_tick", tick)
        await survey.async_setup_survey(env.hass)
        task = env.mgr.schedule_task
        for _ in range(20):
            await asyncio.sleep(0)
        # It waits first; a look that fails doesn't end it.
        assert events[:4] == [("pause", survey.SCHEDULE_LOOK_S), ("tick",),
                              ("pause", survey.SCHEDULE_LOOK_S), ("tick",)]
        # Set up again (a reload): still one loop.
        env.mgr.start_schedule()
        assert env.mgr.schedule_task is task
        await survey.async_shutdown_survey(env.hass)
        await asyncio.sleep(0)
        assert task.cancelled() and env.mgr.schedule_task is None
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# The panel
# --------------------------------------------------------------------------- #
def test_the_panel_says_what_the_schedule_does(tmp_path):
    from test_panel_js import NODE, SCRIPT, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("surveyNum") + _fn("surveyScheduleText") + r"""
const fmt = (t) => "T" + t;
const base = { enabled: true, every_days: 7, start: "10:00", end: "16:00", look_min: 15, last: null };
console.log(JSON.stringify({
  none: surveyScheduleText(null, fmt),
  off: surveyScheduleText(Object.assign({}, base, { enabled: false }), fmt),
  on: surveyScheduleText(base, fmt),
  daily: surveyScheduleText(Object.assign({}, base, { every_days: 1 }), fmt),
  refused: surveyScheduleText(Object.assign({}, base, { last: { at: 5, run: null, why: "Not starting: the robot isn't docked." } }), fmt),
  started: surveyScheduleText(Object.assign({}, base, { last: { at: 6, run: "20261223-100000", why: null } }), fmt),
}));
""")
    out = _node(tmp_path, js)
    assert out["none"] == ""
    assert out["off"].startswith("Off.") and "bps.start_survey" in out["off"]
    assert out["on"] == ("Every 7 days, between 10:00 and 16:00 (Home Assistant's time), once the "
                         "robot is docked and charged: it looks every 15 minutes.")
    assert out["daily"].startswith("Every 1 day, ")
    assert out["refused"].endswith("Last try T5: Not starting: the robot isn't docked.")
    assert out["started"].endswith("Last started T6.")
    html = (Path(bps.__file__).parent / "frontend" / "index.html").read_text(encoding="utf-8")
    days = re.search(r'<input[^>]*id="surveySchedDays"[^>]*>', html).group(0)
    assert 'min="1"' in days and f'max="{survey.SCHEDULE_DAYS_MAX}"' in days
