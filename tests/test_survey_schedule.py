"""Runs nobody starts from the panel: Home Assistant's bps.start_survey /
bps.stop_survey actions, and the optional schedule (every N days, inside a
window of the day). Both go through the panel's own Start, with every check
it makes, and plan new spots first once a run has driven the plan."""
import asyncio
import copy
import datetime
import importlib
import math
import re
import sys
import time
from pathlib import Path

import pytest

import bps
from bps import survey
from homeassistant.exceptions import HomeAssistantError
from test_survey import ADMIN, MAP_EID, TRACKER, UPSTAIRS_EID, USER, VAC, Env, make_rooms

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


def test_a_window_stays_in_the_day():
    # Runs don't start at night (22:00 to 07:00): no window spans midnight,
    # one that reaches into the night is cut to the day, and the day part
    # holds two looks at least.
    base = survey._default_schedule()
    for start, end in (("22:30", "02:00"), ("16:00", "10:00"), ("22:00", "23:30"),
                       ("05:00", "07:20"), ("21:40", "23:00")):
        with pytest.raises(survey.SurveyError):
            survey._schedule_from({"start": start, "end": end}, base, strict=True)
    assert survey._schedule_from({"start": "06:00", "end": "07:30"}, base, strict=True)["end"] == "07:30"
    s = _sched(every_days=1, start="05:00", end="23:30")
    assert not survey.schedule_due(s, _at(6, 59), None)
    assert survey.schedule_due(s, _at(7, 0), None)
    assert survey.schedule_due(s, _at(21, 59), None)
    assert not survey.schedule_due(s, _at(22, 0), None)


def test_a_long_window_starts_once_a_day_and_never_a_day_early():
    daily = _sched(every_days=1, start="07:00", end="22:00")
    # Started at 07:05: not again that day, however long the window.
    assert not survey.schedule_due(daily, _at(20, 0), _at(7, 5).timestamp())
    assert survey.schedule_due(daily, _at(7, 0, day=24), _at(7, 5).timestamp())
    # Started late in the window: the next day still gets its run.
    assert survey.schedule_due(daily, _at(14, 0, day=24), _at(21, 50).timestamp())
    # Weekly: never on the sixth day.
    weekly = _sched(every_days=7, start="07:00", end="22:00")
    last = _at(7, 0, day=16).timestamp()
    assert not survey.schedule_due(weekly, _at(21, 59, day=22), last)
    assert survey.schedule_due(weekly, _at(7, 0, day=23), last)
    # A run started outside the window (from the panel) counts as well.
    assert not survey.schedule_due(daily, _at(12, 0), _at(6, 0).timestamp())


def test_the_schedules_settings_are_checked():
    base = survey._default_schedule()
    assert base == {"enabled": False, "every_days": 7, "start": "10:00", "end": "16:00",
                    "ignore_dock_error": False}
    ok = survey._schedule_from({"enabled": True, "every_days": 3, "start": "08:15", "end": "09:00",
                                "ignore_dock_error": True}, base, strict=True)
    assert ok == {"enabled": True, "every_days": 3, "start": "08:15", "end": "09:00",
                  "ignore_dock_error": True}
    # One change at a time keeps the rest.
    assert survey._schedule_from({"ignore_dock_error": True}, ok, strict=True) == ok
    assert survey._schedule_from({"ignore_dock_error": False}, ok, strict=True) == \
        {**ok, "ignore_dock_error": False}
    for bad in ({"enabled": "yes"}, {"every_days": 0}, {"every_days": 31}, {"every_days": 2.5},
                {"every_days": True}, {"start": "7:00"}, {"end": "24:00"}, {"start": 10},
                {"start": "16:00"}, {"ignore_dock_error": "yes"}, {"ignore_dock_error": 1},
                {"ignore_dock_error": None}):
        with pytest.raises(survey.SurveyError) as err:
            survey._schedule_from(bad, base, strict=True)
        if "ignore_dock_error" in bad:
            assert "ignore_dock_error must be true or false" in str(err.value)
    # From the Store, a bad value keeps the default instead.
    assert survey._schedule_from({"every_days": "x", "start": "16:00", "enabled": True,
                                  "ignore_dock_error": "yes"}, base,
                                 strict=False) == {**base, "enabled": True}
    state = survey._normalize_state({"schedule": None, "schedule_last": "x"})
    assert state["schedule"] == base and state["schedule_last"] is None
    # A 2.9.0 Store (no such key) doesn't ignore the dock error; a saved one is kept.
    old = {"enabled": True, "every_days": 7, "start": "10:00", "end": "16:00"}
    assert survey._normalize_state({"schedule": old})["schedule"] == {**old, "ignore_dock_error": False}
    assert survey._normalize_state({"schedule": {**old, "ignore_dock_error": True}})["schedule"][
        "ignore_dock_error"] is True


# --------------------------------------------------------------------------- #
# The panel's side
# --------------------------------------------------------------------------- #
def test_the_panel_sets_the_schedule(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        status, st = await env.get()
        assert st["schedule"] == {**survey._default_schedule(), "last": None,
                                  "look_min": 15, "days_max": survey.SCHEDULE_DAYS_MAX,
                                  "day": ["07:00", "22:00"], "tz": None}
        status, st = await env.post("schedule", enabled=True)
        assert status == 200 and st["schedule"]["enabled"] is True
        status, st = await env.post("schedule", every_days=2, start="09:00")
        assert status == 200 and st["schedule"]["every_days"] == 2 and st["schedule"]["start"] == "09:00"
        assert env.stored()["schedule"] == {"enabled": True, "every_days": 2, "start": "09:00",
                                            "end": "16:00", "ignore_dock_error": False}
        status, st = await env.post("schedule", ignore_dock_error=True)
        assert status == 200 and st["schedule"]["ignore_dock_error"] is True
        assert env.stored()["schedule"]["ignore_dock_error"] is True and st["schedule"]["every_days"] == 2
        status, res = await env.post("schedule", ignore_dock_error="yes")
        assert status == 400 and "ignore_dock_error must be true or false" in res["error"]
        status, res = await env.post("schedule", ignore_dock_error=False, user=USER)
        assert status == 400 and env.stored()["schedule"]["ignore_dock_error"] is True
        status, res = await env.post("schedule", end="09:00")
        assert status == 400 and "before Until" in res["error"]
        status, res = await env.post("schedule", start="17:00", end="12:00")
        assert status == 400 and "before Until" in res["error"]
        status, res = await env.post("schedule", start="22:15", end="23:00")
        assert status == 400 and "night" in res["error"]
        assert env.stored()["schedule"]["start"] == "09:00"
        status, res = await env.post("schedule", enabled=False, user=USER)
        assert status == 400 and env.stored()["schedule"]["enabled"] is True
        env.hass.config.time_zone = "America/Toronto"      # the card shows times in it
        status, st = await env.get()
        assert st["schedule"]["tz"] == "America/Toronto"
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


async def _service(env, name, user_id=None, **data):
    await survey.async_setup_survey(env.hass)
    services = {**getattr(env.hass.services, "handlers", {}), **env.hass.data.get("_services", {}),
                **env.hass.data.get("_admin_services", {})}
    return await services[("bps", name)](_Call(data, user_id=user_id))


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
        env.mgr.data["plan"]["old"] = True          # created alone can tie (a 15 ms clock)
        await _service(env, "start_survey", max_spots=2, dwell=60)
        assert env.mgr.active
        run = env.mgr.run
        assert len(run["targets"]) == 2       # the fields reach the panel's own Start
        assert any("started by an automation" in m["msg"] for m in run["log"])
        assert env.mgr.data["plan"].get("old") is True       # nothing drove it yet
        # A second start while it runs: refused.
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey")
        assert "already running" in str(err.value)
        await _service(env, "stop_survey")
        await env.mgr.task
        assert env.stored()["runs"][0]["ended"].startswith("stopped")
        assert any(m["msg"] == "stop asked for by an automation (bps.stop_survey)" for m in run["log"])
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
        first["old"] = True
        assert env.mgr._plan_driven()
        # new_plan false: the same plan again.
        env.world.advance(600)
        await _service(env, "start_survey", max_spots=1, dwell=60, new_plan=False)
        assert env.mgr.data["plan"].get("old") is True
        await env.mgr.task
        # By default: planned again, with the last plan's settings and new spots.
        env.world.advance(600)
        planned = []
        real_plan = survey.SurveyManager._act_plan

        async def spy(self, body, context, **kw):
            planned.append(dict(body))
            return await real_plan(self, body, context, **kw)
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
    assert re.search(r"^    ignore_dock_error:\n      name: Ignore the dock error\n", text, re.M)
    assert re.search(r"^    allow_night:\n", text, re.M)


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
        # Noon yesterday: before the run's own start (the real clock) at any
        # hour the suite runs, as a look always is.
        now = datetime.datetime.combine(datetime.date.today() - datetime.timedelta(days=1), datetime.time(12, 0))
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
        # Never while a run is on: it's in the list from its launch, and the
        # look doesn't even ask.
        assert env.mgr._last_started() == env.mgr.run["started"]
        real_last = env.mgr._last_started
        env.mgr._last_started = lambda: None
        assert await env.mgr.schedule_tick() is None
        env.mgr._last_started = real_last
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


# --------------------------------------------------------------------------- #
# What the review found
# --------------------------------------------------------------------------- #
async def _driven(env, **plan):
    """A plan a run has driven: the next unattended start plans again."""
    await env.ready(**plan)
    env.world.advance(5)
    status, body = await env.post("start", max_spots=1, dwell=60)
    assert status == 200, body
    await env.mgr.task
    assert env.mgr._plan_driven()
    env.world.advance(600)
    # Both are time.time(), a 15 ms clock on Windows: a plan made right
    # after must not tie the run's start (a tie counts as driven).
    env.mgr.data["runs"][0]["started"] -= 1
    env.mgr.data["plan"]["created"] -= 2


def test_a_stop_during_the_new_plan_calls_the_start_off(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        real_plan = survey.SurveyManager._act_plan
        for call_off in ("stop", "reload"):
            env.mgr.data["runs"][0]["started"] = env.mgr.data["plan"]["created"] + 1    # driven again
            async def plan_then(self, body, context, **kw):
                await real_plan(self, body, context, **kw)
                if call_off == "stop":
                    await _service(env, "stop_survey")
                else:
                    self._epoch += 1               # what async_shutdown does
            monkeypatch.setattr(survey.SurveyManager, "_act_plan", plan_then)
            env.mgr.data["plan"]["old"] = True         # created alone can tie (a 15 ms clock)
            calls = len(env.hass.services.calls)
            with pytest.raises(HomeAssistantError) as err:
                await _service(env, "start_survey", max_spots=1, dwell=60)
            assert "stopped while starting" in str(err.value), call_off
            sent = [c[1] for c in env.hass.services.calls[calls:]]
            assert not env.mgr.active and "set_vacuum_goto_position" not in sent, sent
            # The plan it made stays: made from the dock, it's as good as any.
            assert "old" not in env.mgr.data["plan"] and env.mgr.data["plan"]["dock_mm"]
    asyncio.run(main())


def test_a_refused_start_keeps_the_plan_it_made_from_the_dock(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        label = env.mgr.data["plan"]["targets"][0]["label"]
        status, _ = await env.post("spot", label=label, enabled=False)
        assert status == 200
        env.mgr.data["plan"]["old"] = True          # created alone can tie (a 15 ms clock)
        before = copy.deepcopy((env.mgr.data["plan"], env.mgr.data["disabled_spots"]))
        planned = []
        real_build = survey.core.build_plan

        def spy(*a, **k):                           # a planner run
            planned.append(k)
            return real_build(*a, **k)
        monkeypatch.setattr(survey.core, "build_plan", spy)
        # A bad value: nothing is planned at all.
        for bad, words in (({"dwell": 30}, "dwell must be between"),
                           ({"max_spots": 2.5}, "whole number"),
                           ({"allow_night": "yes"}, "allow_night")):
            with pytest.raises(HomeAssistantError) as err:
                await _service(env, "start_survey", **bad)
            assert words in str(err.value)
        assert planned == []
        # Off its dock: refused before any plan, look after look.
        env.world.status = "idle"
        env.world.publish_states()
        for _ in range(2):
            with pytest.raises(HomeAssistantError) as err:
                await _service(env, "start_survey", max_spots=1, dwell=60)
            assert "Not starting: the robot must start on its dock" in str(err.value)
        assert planned == [] and (env.mgr.data["plan"], env.mgr.data["disabled_spots"]) == before
        # Docked, not charged enough: planned from the dock, refused, and the
        # new plan stays; the next try doesn't plan again.
        env.world.status = "charging"
        env.world.battery = 20.0
        env.world.publish_states()
        for _ in range(2):
            with pytest.raises(HomeAssistantError) as err:
                await _service(env, "start_survey", max_spots=1, dwell=60)
            assert "Not starting" in str(err.value)
        assert len(planned) == 1 and env.mgr.data["plan"]["dock_mm"] is not None
        assert "old" not in env.mgr.data["plan"]
        # The place switched off stays off: no new spot nearer than a metre is on.
        old = next(t for t in before[0]["targets"] if t["label"] == label)
        assert env.mgr.data["off_places"] == [{"floor": env.mgr.data["plan"]["floor"], "px": old["px"]}]
        scale = bps.get_bps_data(env.hass)["floor"][0]["scale"]
        near = sorted(t["label"] for t in env.mgr.data["plan"]["targets"]
                      if math.hypot(t["px"][0] - old["px"][0], t["px"][1] - old["px"][1]) / scale < 1.0)
        assert sorted(env.mgr.data["disabled_spots"]) == near, (near, env.mgr.data["disabled_spots"])
        env.world.battery = 90.0
        env.world.publish_states()
        env.world.advance(5)
        await _service(env, "start_survey", max_spots=1, dwell=60)
        assert len(planned) == 1 and env.mgr.active
        env.mgr.link.request_stop()
        await env.mgr.task
    asyncio.run(main())


def test_unattended_refusals_point_at_what_an_automation_can_do(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        monkeypatch.setattr(survey.dt_util, "now", lambda: datetime.datetime(2026, 12, 20, 23, 0))
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert "it's night (22:00-07:00); bps.start_survey with allow_night runs anyway" in str(err.value)
        assert "tick" not in str(err.value)
        monkeypatch.setattr(survey.dt_util, "now", lambda: datetime.datetime(2026, 12, 20, 6, 30))
        with pytest.raises(HomeAssistantError) as err:            # before 07:00 too
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert "it's night" in str(err.value)
        monkeypatch.setattr(survey.dt_util, "now", lambda: datetime.datetime(2026, 12, 20, 23, 0))
        # The panel's own Start still says the panel's words.
        status, res = await env.post("start", max_spots=1, dwell=60)
        assert status == 400 and 'tick "Allow at night"' in res["error"]
        # allow_night goes through.
        await _service(env, "start_survey", max_spots=1, dwell=60, allow_night=True)
        assert env.mgr.active
        env.mgr.link.request_stop()
        await env.mgr.task
    asyncio.run(main())


def test_anyone_may_stop_but_only_an_admin_start(tmp_path, monkeypatch):
    from test_survey import USER, ADMIN

    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        env.hass.data["_users"] = {"u-user": USER, "u-admin": ADMIN}
        with pytest.raises(HomeAssistantError):
            await _service(env, "start_survey", user_id="u-user", max_spots=1, dwell=60)
        assert not env.mgr.active
        await _service(env, "start_survey", user_id="u-admin", max_spots=1, dwell=60)
        assert env.mgr.active
        run = env.mgr.run
        await _service(env, "stop_survey", user_id="u-user")
        await env.mgr.task
        assert env.stored()["runs"][0]["ended"].startswith("stopped")
        said = [m["msg"] for m in run["log"]]
        assert "started by a user (bps.start_survey)" in said and "stop asked for by a user (bps.stop_survey)" in said
    asyncio.run(main())


def test_the_plans_settings_outlive_the_plan(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready(spacing=2.5, edge_margin=0.4)
        assert env.stored()["plan_options"] == {"spacing": 2.5, "per_room": 1, "edge_margin": 0.4}
        env.mgr.data["plan"] = None                  # dropped: a pin, a map switch
        planned = []
        real_plan = survey.SurveyManager._act_plan

        async def spy(self, body, context, **kw):
            planned.append(dict(body))
            return await real_plan(self, body, context, **kw)
        monkeypatch.setattr(survey.SurveyManager, "_act_plan", spy)
        env.world.advance(5)
        await _service(env, "start_survey", max_spots=1, dwell=60)
        assert planned == [{"spacing": 2.5, "per_room": 1, "edge_margin": 0.4, "new_spots": True}]
        env.mgr.link.request_stop()
        await env.mgr.task
        assert survey._normalize_state({"plan_options": {"spacing": "x", "per_room": 2}})["plan_options"] \
            == {"per_room": 2}
    asyncio.run(main())


def test_when_a_run_has_driven_the_plan(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        mgr = env.mgr
        created = mgr.data["plan"]["created"]
        run = {"started": created + 10, "counts": {"kept": 3}}
        mgr.data["runs"] = [dict(run, counts={"kept": 0})]
        assert not mgr._plan_driven()                 # kept nothing
        mgr.data["runs"] = [dict(run, started=created - 10)]
        assert not mgr._plan_driven()                 # older than the plan
        mgr.data["runs"] = [run]
        assert mgr._plan_driven()
    asyncio.run(main())


def test_a_robot_on_another_map_is_refused_and_its_line_up_kept(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        label = env.mgr.data["plan"]["targets"][0]["label"]
        await env.post("spot", label=label, enabled=False)
        kept = copy.deepcopy({k: env.stored()[k] for k in ("registration", "plan", "pins", "off_places")})
        real_for = dict(env.mgr.data["fit_for"])
        env.mgr.data["fit_for"] = {**real_for, "map_entity": "image.another_map"}
        for _ in range(2):                          # look after look
            with pytest.raises(HomeAssistantError) as err:
                await _service(env, "start_survey")
            assert "Not starting: the robot is on another map than the one lined up" in str(err.value)
        assert {k: env.stored()[k] for k in kept} == kept
        env.mgr.data["fit_for"] = real_for          # back on its map
        env.world.advance(5)
        await _service(env, "start_survey", max_spots=1, dwell=60)
        assert env.mgr.active
    asyncio.run(main())


def test_the_same_refusal_is_saved_once(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        now = [datetime.datetime.combine(datetime.date.today(), datetime.time(12, 0))]
        env.mgr.schedule_options["now"] = lambda: now[0]
        env.mgr.data["schedule"] = {**_sched(every_days=7), **_window_around(now[0])}
        env.world.status = "idle"
        env.world.publish_states()
        saves = []
        real_save = env.mgr._save

        async def counting():
            saves.append(1)
            await real_save()
        monkeypatch.setattr(env.mgr, "_save", counting)
        first = await env.mgr.schedule_tick()
        now[0] += datetime.timedelta(minutes=15)
        second = await env.mgr.schedule_tick()
        assert first["why"] == second["why"] and len(saves) == 1
        assert env.mgr.status(True)["schedule"]["last"]["at"] == second["at"]   # the card's time
    asyncio.run(main())


def test_the_action_schemas_as_home_assistant_runs_them():
    stub = sys.modules.pop("voluptuous")
    try:
        try:
            real = importlib.import_module("voluptuous")
        except ImportError:
            pytest.skip("voluptuous not installed")
    finally:
        for name in [n for n in sys.modules if n == "voluptuous" or n.startswith("voluptuous.")]:
            sys.modules.pop(name)
        sys.modules["voluptuous"] = stub
    start, stop = survey._service_schemas(real)
    assert start({}) == {}
    assert start({"dwell": "120", "max_spots": 12, "new_plan": False, "allow_night": True,
                  "ignore_dock_error": True}) == \
        {"dwell": 120.0, "max_spots": 12.0, "new_plan": False, "allow_night": True,
         "ignore_dock_error": True}
    assert start({"max_spots": 2.5})["max_spots"] == 2.5        # _number refuses it, in its words
    assert start({"max_spots": 10 ** 400})["max_spots"] == math.inf
    for bad in ({"dwell": "x"}, {"max_spots": True}, {"new_plan": "yes"}, {"allow_night": 1},
                {"ignore_dock_error": "yes"}, {"ignore_dock_error": 1}, {"tracker": "x"}):
        with pytest.raises(real.Invalid):
            start(bad)
    assert stop({}) == {}
    with pytest.raises(real.Invalid):
        stop({"x": 1})


def test_the_schedule_card(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("surveyNum") + _fn("surveyScheduleText") + _fn("surveyScheduleWindowBody")
          + _fn("surveyScheduleLeavesPair") + _fn("surveyScheduleShown") + _fn("renderSurveySchedule") + r"""
const el = () => ({ value: "", disabled: false, checked: false, textContent: "", max: "", title: "" });
const surveySchedOn = el(), surveySchedDays = el(), surveySchedStart = el(), surveySchedEnd = el(),
      surveySchedStatus = el(), surveySchedIgnoreDock = el();
const document = { activeElement: null };
let surveyBusy = "", surveySchedPending = null;
const surveyFmtTime = (t, d, tz) => `T${t}@${tz}`;
const sc = { enabled: true, every_days: 7, start: "10:00", end: "16:00", look_min: 15, days_max: 30,
             day: ["07:00", "22:00"], tz: "America/Toronto", ignore_dock_error: false,
             last: { at: 5, run: null, why: "Not starting: the robot isn't docked." } };
const view = () => ({ on: surveySchedOn.checked, days: surveySchedDays.value, start: surveySchedStart.value,
  end: surveySchedEnd.value, dis: [surveySchedOn, surveySchedDays, surveySchedStart, surveySchedEnd].map(e => e.disabled),
  text: surveySchedStatus.textContent, max: surveySchedDays.max,
  dock: surveySchedIgnoreDock.checked, dockDis: surveySchedIgnoreDock.disabled, dockTitle: surveySchedIgnoreDock.title });
const out = {};
renderSurveySchedule({ is_admin: true, schedule: sc });
out.admin = view();
surveySchedStart.value = "11:3"; surveySchedEnd.value = "18:00"; surveySchedDays.value = "9";
document.activeElement = surveySchedStart;          // typing From, Until already changed
renderSurveySchedule({ is_admin: true, schedule: sc });
out.typing = view();
document.activeElement = null;
surveyBusy = "plan";                             // another action: the card stays open
renderSurveySchedule({ is_admin: true, schedule: sc });
out.busy = view();
surveySchedPending = { start: "08:00", end: "12:00", enabled: false, every_days: 3 };   // still on their way
renderSurveySchedule({ is_admin: true, schedule: sc });
out.sending = view();
surveySchedPending = { ignore_dock_error: true };   // the switch, on its way
renderSurveySchedule({ is_admin: true, schedule: sc });
out.dockSending = view();
surveySchedPending = null;                          // the server's, once it's there
renderSurveySchedule({ is_admin: true, schedule: Object.assign({}, sc, { ignore_dock_error: true }) });
out.dockOn = view();
surveySchedPending = { ignore_dock_error: false };  // turned off, on its way
renderSurveySchedule({ is_admin: true, schedule: Object.assign({}, sc, { ignore_dock_error: true }) });
out.dockOffSending = view();
surveySchedPending = null;
const before291 = Object.assign({}, sc);
delete before291.ignore_dock_error;                 // a BPS not restarted since the update
renderSurveySchedule({ is_admin: true, schedule: before291 });
out.before291 = view();
surveyBusy = "";
renderSurveySchedule({ is_admin: false, schedule: sc });
out.viewer = view();
renderSurveySchedule({ is_admin: true });
out.old = view();
out.night = surveyScheduleText(Object.assign({}, sc, { start: "05:00", last: null }), surveyFmtTime);
out.bodies = [surveyScheduleWindowBody("10:00", "16:00", sc), surveyScheduleWindowBody("11:00", "18:00", sc),
              surveyScheduleWindowBody("11:", "18:00", sc), surveyScheduleWindowBody("11:00", "18:00", null)];
out.leaves = [surveyScheduleLeavesPair(surveySchedEnd, surveySchedStart, surveySchedEnd),
              surveyScheduleLeavesPair(surveySchedStart, surveySchedStart, surveySchedEnd),
              surveyScheduleLeavesPair(null, surveySchedStart, surveySchedEnd),
              surveyScheduleLeavesPair(surveySchedDays, surveySchedStart, surveySchedEnd)];
console.log(JSON.stringify(out));
""")
    out = _node(tmp_path, js)
    assert out["leaves"] == [False, False, True, True]     # From to Until sends nothing yet
    admin = out["admin"]
    assert admin["on"] is True and admin["days"] == "7" and (admin["start"], admin["end"]) == ("10:00", "16:00")
    assert admin["dis"] == [False] * 4 and admin["max"] == "30"
    assert admin["dock"] is False and admin["dockDis"] is False and admin["dockTitle"] == ""
    assert "charged: it looks every 15 minutes." in admin["text"]
    # The switch shows what's on its way, then the server's; the line says so.
    for key in ("dockSending", "dockOn"):
        assert out[key]["dock"] is True and out[key]["dockDis"] is False
        assert "docked and charged, even with a dock error: it looks every 15 minutes." in out[key]["text"]
    assert out["dockOffSending"]["dock"] is False and "dock error" not in out["dockOffSending"]["text"]
    assert out["viewer"]["dockDis"] is True and out["old"]["dockDis"] is True
    assert out["viewer"]["dock"] is False
    # A BPS that doesn't know the switch yet: it's greyed out and says why,
    # and the rest of the card works as before.
    assert out["before291"]["dockDis"] is True and out["before291"]["dis"] == [False] * 4
    assert out["before291"]["dockTitle"] == "Restart Home Assistant to use this"
    assert admin["text"].endswith("Last try T5@America/Toronto: Not starting: the robot isn't docked.")
    # Both ends of the window keep what's typed while either has focus.
    assert (out["typing"]["start"], out["typing"]["end"]) == ("11:3", "18:00") and out["typing"]["days"] == "7"
    assert out["busy"]["dis"] == [False] * 4 and out["viewer"]["dis"] == [True] * 4
    sending = out["sending"]
    assert sending["dis"] == [False] * 4 and (sending["start"], sending["end"]) == ("08:00", "12:00")
    assert sending["on"] is False and sending["days"] == "3"
    assert out["old"]["dis"] == [True] * 4 and out["old"]["text"] == ""
    assert "not before 07:00 or after 22:00 as runs don't start at night" in out["night"]
    assert out["bodies"] == [None, {"action": "schedule", "start": "11:00", "end": "18:00"},
                             {"error": "From and Until need a time of day each."}, None]


def test_a_docked_robot_that_cant_be_read_plans_nothing(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        before = copy.deepcopy(env.mgr.data["plan"])
        planned, saves = [], []
        real_build, real_save = survey.core.build_plan, env.mgr._save

        def spy(*a, **k):                           # a planner run
            planned.append(k)
            return real_build(*a, **k)

        async def counting():
            saves.append(1)
            await real_save()

        async def unread(link, when, **kw):
            raise survey.core.PositionUnread("Something went wrong creating the map")
        monkeypatch.setattr(survey.core, "build_plan", spy)
        monkeypatch.setattr(env.mgr, "_save", counting)
        monkeypatch.setattr(survey.core, "_read_position", unread)
        for _ in range(3):          # look after look, through the outage
            with pytest.raises(HomeAssistantError) as err:
                await _service(env, "start_survey", max_spots=1, dwell=60)
            assert "Not starting: couldn't read where the docked robot is: Something went wrong" \
                in str(err.value)
        assert planned == [] and saves == [] and env.mgr.data["plan"] == before
    asyncio.run(main())


def test_a_robot_with_no_status_is_refused_in_preflights_words(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        status_entity = env.mgr._make_link(env.mgr.effective_settings()["vacuum"], None).entities["status"]
        env.hass.states._states.pop(status_entity)          # renamed away, or disabled
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert f"{status_entity} doesn't exist: is this a Roborock" in str(err.value)
        assert "None" not in str(err.value)
    asyncio.run(main())


def test_a_stop_while_the_schedule_starts_holds_it_until_its_next_turn(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        now = [datetime.datetime.combine(datetime.date.today(), datetime.time(12, 0))]
        env.mgr.schedule_options["now"] = lambda: now[0]
        env.mgr.data["schedule"] = {**_sched(every_days=7), **_window_around(now[0])}
        env.mgr.data["runs"] = []          # due: nothing ran yet
        env.mgr.data["plan"]["created"] = 0.0
        real_plan = survey.SurveyManager._act_plan
        calls = []

        async def plan_then_stop(self, body, context, **kw):
            await real_plan(self, body, context, **kw)
            calls.append(1)
            await self._act_stop({}, None, by="an automation (bps.stop_survey)")
        monkeypatch.setattr(survey.SurveyManager, "_act_plan", plan_then_stop)
        monkeypatch.setattr(survey.SurveyManager, "_plan_driven", lambda self: True)
        last = await env.mgr.schedule_tick()
        assert calls == [1] and last["stopped"] is True and last["run"] is None and not env.mgr.active
        assert "next turn" in last["why"]
        now[0] += datetime.timedelta(minutes=15)
        assert await env.mgr.schedule_tick() is None and not env.mgr.active
        assert env.mgr._last_started() == last["at"]
        # Stopped again its next turn: saved too (the same words), so a
        # restart doesn't make that turn due again.
        now[0] += datetime.timedelta(days=7)
        again = await env.mgr.schedule_tick()
        assert calls == [1, 1] and again["stopped"] is True and again["at"] > last["at"]
        assert env.stored()["schedule_last"]["at"] == again["at"]
    asyncio.run(main())


def test_a_schedule_change_while_it_starts_calls_its_start_off(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        now = [datetime.datetime.combine(datetime.date.today(), datetime.time(12, 0))]
        env.mgr.schedule_options["now"] = lambda: now[0]
        env.mgr.data["schedule"] = {**_sched(every_days=7), **_window_around(now[0])}
        env.mgr.data["runs"] = []
        real_plan = survey.SurveyManager._act_plan
        edit = {}

        async def plan_then_edit(self, body, context, **kw):
            await real_plan(self, body, context, **kw)
            edit["post"] = asyncio.ensure_future(env.post("schedule", enabled=False))
            for _ in range(5):
                await asyncio.sleep(0)                 # sent: waits for the start's lock
        monkeypatch.setattr(survey.SurveyManager, "_act_plan", plan_then_edit)
        monkeypatch.setattr(survey.SurveyManager, "_plan_driven", lambda self: True)
        calls = len(env.hass.services.calls)
        last = await env.mgr.schedule_tick()
        assert last["run"] is None and last["why"] == survey._SCHEDULE_CHANGED, last
        assert not last.get("stopped")
        assert (await edit["post"])[0] == 200 and env.mgr.data["schedule"]["enabled"] is False
        sent = [c[1] for c in env.hass.services.calls[calls:]]
        assert not env.mgr.active and "set_vacuum_goto_position" not in sent, sent
        now[0] += datetime.timedelta(minutes=15)
        assert await env.mgr.schedule_tick() is None              # off now: no look
        # Only the schedule's start: the panel's goes, edits or not.
        monkeypatch.setattr(survey.SurveyManager, "_act_plan", real_plan)
        status, body = await env.post("start", max_spots=1)
        assert status == 200 and env.mgr.active, body
    asyncio.run(main())


def test_a_schedule_edit_queued_ahead_of_its_look_calls_the_start_off(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        now = [datetime.datetime.combine(datetime.date.today(), datetime.time(12, 0))]
        env.mgr.schedule_options["now"] = lambda: now[0]
        env.mgr.data["schedule"] = {**_sched(every_days=7), **_window_around(now[0])}
        env.mgr.data["runs"] = []
        gate = asyncio.Event()
        real_preflight = survey.SurveyManager._act_preflight

        async def slow_preflight(self, body, context):
            await gate.wait()
            return await real_preflight(self, body, context)
        monkeypatch.setattr(survey.SurveyManager, "_act_preflight", slow_preflight)

        async def settle():
            for _ in range(10):
                await asyncio.sleep(0)
        calls = len(env.hass.services.calls)
        held = asyncio.ensure_future(env.post("preflight"))          # holds the lock
        await settle()
        edit = asyncio.ensure_future(env.post("schedule", enabled=False))
        await settle()
        assert [b.get("enabled") for b in env.mgr._schedule_queued] == [False]     # sent, not landed
        look = asyncio.ensure_future(env.mgr.schedule_tick())         # due, as the schedule still says
        await settle()
        gate.set()
        _, (status, _body), last = await asyncio.gather(held, edit, look)
        assert status == 200 and env.mgr.data["schedule"]["enabled"] is False
        assert last["run"] is None and last["why"] == survey._SCHEDULE_CHANGED, last
        sent = [c[1] for c in env.hass.services.calls[calls:]]
        assert not env.mgr.active and "set_vacuum_goto_position" not in sent, sent
        assert env.mgr._schedule_queued == []
    asyncio.run(main())


def test_a_refused_or_same_schedule_edit_calls_no_start_off(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        now = [datetime.datetime.combine(datetime.date.today(), datetime.time(12, 0))]
        env.mgr.schedule_options["now"] = lambda: now[0]
        env.mgr.data["schedule"] = {**_sched(every_days=7), **_window_around(now[0])}
        env.mgr.data["runs"] = []
        real_plan = survey.SurveyManager._act_plan
        edits = []

        async def plan_then_edit(self, body, context, **kw):
            await real_plan(self, body, context, **kw)
            for edit in ({"every_days": 31}, {"every_days": 7}, {"enabled": True}):
                edits.append(asyncio.ensure_future(env.post("schedule", **edit)))
            for _ in range(10):
                await asyncio.sleep(0)
        monkeypatch.setattr(survey.SurveyManager, "_act_plan", plan_then_edit)
        monkeypatch.setattr(survey.SurveyManager, "_plan_driven", lambda self: True)
        last = await env.mgr.schedule_tick()
        assert last["run"] and env.mgr.active, last
        assert [(await e)[0] for e in edits] == [400, 200, 200]
        assert env.mgr._schedule_change({"every_days": 6}) and not env.mgr._schedule_change({"every_days": 0})
        assert env.mgr._schedule_queued == []
        # Judged on the schedule it lands on: an edit queued ahead turns it
        # on again, so an Off is a change even with the schedule off now.
        env.mgr.data["schedule"]["enabled"] = False
        assert not env.mgr._schedule_change({"enabled": False})
        env.mgr._schedule_queued = [{"every_days": 0}, {"enabled": True}]       # (the first is refused)
        assert env.mgr._schedule_change({"enabled": False})
        assert not env.mgr._schedule_change({"every_days": 31})
        env.mgr._schedule_queued = [{"every_days": 3}]
        assert env.mgr._schedule_change({"every_days": 7}) and not env.mgr._schedule_change({"enabled": False})
        # A change of the schedule now counts even when one queued ahead
        # makes the same: that one may never land (its sender gone).
        env.mgr._schedule_queued = [{"enabled": True}]
        assert env.mgr._schedule_change({"enabled": True})
    asyncio.run(main())


def test_a_robot_whose_only_map_is_found_by_name_keeps_it_as_its_map(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        for eid in (MAP_EID, UPSTAIRS_EID):
            del env.registry.entities[eid]
        env.hass.states._states.pop(UPSTAIRS_EID, None)
        await env.setup()
        assert survey.robot_map_without_image(env.hass, VAC) is None
        status, body = await env.get()
        assert body["settings"]["map_entity"] == MAP_EID, body["settings"]
        assert (await env.post("settings", tracker=TRACKER))[0] == 200
        status, answer = await env.post("register")
        assert status == 200, answer
        # No map at all yet (its first one made after Home Assistant
        # started): the restart is what it needs.
        env.hass.states._states.pop(MAP_EID)
        env.hass.states.set("select.robo_selected_map", "Ground", options=["Ground"])
        env.mgr._candidates = None
        assert survey.robot_map_without_image(env.hass, VAC) == "Ground"
        assert not survey.robot_has_map_images(env.hass, VAC)
        status, answer = await env.post("register")
        assert status == 400 and answer["error"].startswith(
            "BPS has no image of the robot's map 'Ground': map images with rooms come from the Roborock "
            "Custom Map integration"), answer
        # Another robot named after this one (vacuum.robo_s8): its map
        # image starts with image.robo_ too, and isn't this robot's.
        from test_survey import _entry
        other = _entry("image.robo_s8_map_0_custom", "roborock_custom_map", "s8slug_custom_map_Map 0")
        env.registry.entities[other.entity_id] = other
        env.hass.states.set(other.entity_id, "x", rooms=make_rooms())
        env.mgr._candidates = None
        assert survey.vacuum_maps(env.hass, VAC) == []
        status, body = await env.get()
        assert body["settings"]["map_entity"] is None, body["settings"]
        status, answer = await env.post("register")
        assert status == 400 and "Roborock Custom Map" in answer["error"], answer
    asyncio.run(main())


def test_a_start_names_the_plan_the_panel_showed(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        plan_id = env.mgr.data["plan"]["id"]
        assert plan_id
        calls = len(env.hass.services.calls)
        status, answer = await env.post("start", max_spots=1, plan="an older plan")
        assert status == 400 and answer.get("look_again") and "plan has changed" in answer["error"], answer
        assert not env.mgr.active and "set_vacuum_goto_position" not in [c[1] for c in env.hass.services.calls[calls:]]
        status, body = await env.post("start", max_spots=1, plan=plan_id)
        assert status == 200 and env.mgr.active, body
    asyncio.run(main())


def test_a_stop_calls_off_a_start_waiting_behind_another(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        gate = asyncio.Event()
        real_read = survey._read_on_dock

        async def slow_read(link, when):
            await gate.wait()
            return await real_read(link, when)
        monkeypatch.setattr(survey, "_read_on_dock", slow_read)
        calls = len(env.hass.services.calls)
        for second in ("schedule", "panel"):
            gate.clear()
            first = asyncio.ensure_future(env.post("start", max_spots=1) if second == "schedule"
                                          else env.mgr.async_start_unattended({}, None, "the schedule"))
            for _ in range(20):
                await asyncio.sleep(0)
            assert env.mgr._lock.locked()
            queued = asyncio.ensure_future(env.mgr.async_start_unattended({}, None, "the schedule")
                                           if second == "schedule" else env.post("start", max_spots=1))
            for _ in range(5):
                await asyncio.sleep(0)
            await _service(env, "stop_survey")
            gate.set()
            done = await asyncio.gather(first, queued, return_exceptions=True)
            for d in done:
                assert isinstance(d, survey.SurveyError) or (isinstance(d, tuple) and d[0] == 400), (second, d)
            sent = [c[1] for c in env.hass.services.calls[calls:]]
            assert not env.mgr.active and "set_vacuum_goto_position" not in sent, (second, sent)
        # A Stop before a start was asked for doesn't call it off.
        status, body = await env.post("start", max_spots=1)
        assert status == 200 and env.mgr.active, body
    asyncio.run(main())


def test_the_log_says_who_called_the_action():
    ctx = survey.Context
    assert survey._by_action(ctx(), "bps.stop_survey") == "an automation (bps.stop_survey)"
    assert survey._by_action(ctx(user_id="u-1"), "bps.start_survey") == "a user (bps.start_survey)"


def test_the_week_the_clocks_go_back_is_no_day_early():
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        tz = zoneinfo.ZoneInfo("America/Toronto")
    except Exception:  # noqa: BLE001 - no time zone data here
        pytest.skip("no time zone data")
    weekly = _sched(every_days=7, start="07:00", end="22:00")
    last = datetime.datetime(2026, 10, 27, 7, 0, tzinfo=tz).timestamp()       # EDT
    assert not survey.schedule_due(weekly, datetime.datetime(2026, 11, 2, 21, 0, tzinfo=tz), last)   # EST
    assert survey.schedule_due(weekly, datetime.datetime(2026, 11, 3, 7, 0, tzinfo=tz), last)
    every2 = _sched(every_days=2, start="07:00", end="22:00")
    last = datetime.datetime(2026, 10, 31, 7, 0, tzinfo=tz).timestamp()
    assert not survey.schedule_due(every2, datetime.datetime(2026, 11, 1, 21, 0, tzinfo=tz), last)
    assert survey.schedule_due(every2, datetime.datetime(2026, 11, 2, 7, 0, tzinfo=tz), last)



def test_the_schedule_cards_sends_go_in_turn_and_show_till_the_last(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("surveyNum") + _fn("surveyScheduleText") + _fn("surveyScheduleWindowBody")
          + _fn("surveyScheduleShown") + _fn("surveyScheduleSend") + _fn("renderSurveySchedule") + r"""
const el = () => ({ value: "", disabled: false, checked: false, textContent: "", max: "" });
const surveySchedOn = el(), surveySchedDays = el(), surveySchedStart = el(), surveySchedEnd = el(),
      surveySchedStatus = el(), surveySchedIgnoreDock = el();
const document = { activeElement: null };
let surveyBusy = "plan";                    // another action out: no send of the card's is dropped
let surveySchedChain = Promise.resolve(), surveySchedPending = null, surveySchedOut = [];
const surveyFmtTime = () => "";
let server = { enabled: true, every_days: 7, start: "10:00", end: "16:00", look_min: 15, days_max: 30 };
let surveyStatus = { is_admin: true, schedule: server };
const sent = [], answers = [], toasts = [];
const surveyRequest = (body) => { sent.push(body); return new Promise((ok, no) => answers.push({ body, ok, no })); };
const surveyApply = (st) => { surveyStatus = st; };
const bpsToast = (m) => toasts.push(m);
const renderSurvey = () => renderSurveySchedule(surveyStatus);
const view = () => ({ on: surveySchedOn.checked, start: surveySchedStart.value, end: surveySchedEnd.value });
const answer = async (i, fail) => {
  const a = answers[i];
  if (fail) a.no(new Error("Robot survey: refused"));
  else { server = Object.assign({}, server, a.body); delete server.action;
         a.ok({ state: "idle", is_admin: true, schedule: server }); }
  for (let k = 0; k < 5; k++) await Promise.resolve();
  await new Promise(r => setTimeout(r, 0));
};
(async () => {
  const out = {};
  surveyScheduleSend({ action: "schedule", start: "08:00", end: "16:00" });
  surveyScheduleSend({ action: "schedule", enabled: false });
  await new Promise(r => setTimeout(r, 0));
  renderSurvey();
  out.firstOut = { sent: sent.length, view: view() };          // one out, one waiting
  // Typed back to the server's own pair while the first is out: that's a change.
  out.back = surveyScheduleWindowBody("10:00", "16:00", surveyScheduleShown(surveyStatus.schedule, surveySchedPending));
  out.same = surveyScheduleWindowBody("08:00", "16:00", surveyScheduleShown(surveyStatus.schedule, surveySchedPending));
  await answer(0);
  out.firstAnswered = { sent: sent.length, view: view(), pending: surveySchedPending };
  await answer(1, true);                                        // the last one refused
  out.lastAnswered = { view: view(), pending: surveySchedPending, toasts };
  console.log(JSON.stringify(out));
})();
""")
    out = _node(tmp_path, js)
    assert out["firstOut"]["sent"] == 1
    assert out["firstOut"]["view"] == {"on": False, "start": "08:00", "end": "16:00"}
    assert out["back"] == {"action": "schedule", "start": "10:00", "end": "16:00"} and out["same"] is None
    # The first answered: the second goes, and both still show.
    assert out["firstAnswered"]["sent"] == 2
    assert out["firstAnswered"]["view"] == {"on": False, "start": "08:00", "end": "16:00"}
    assert out["firstAnswered"]["pending"] is not None
    # The last answered (refused): the server's own values, and why.
    assert out["lastAnswered"]["pending"] is None
    assert out["lastAnswered"]["view"] == {"on": True, "start": "08:00", "end": "16:00"}
    assert out["lastAnswered"]["toasts"] == ["Robot survey: refused"]



def test_the_schedule_cards_pair_is_sent_against_whats_on_its_way(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("surveyScheduleWindowBody") + _fn("surveyScheduleShown") + _fn("surveyScheduleWindowCheck")
          + _fn("surveyScheduleWindowSend") + _fn("surveyScheduleKey") + r"""
const surveySchedStart = { value: "10:00" }, surveySchedEnd = { value: "16:00" };
let surveyStatus = { schedule: { enabled: true, every_days: 7, start: "10:00", end: "16:00" } };
let surveySchedPending = null;
const sent = [], toasts = [], renders = [], blurs = [];
const surveyScheduleSend = (b) => sent.push(b);
const bpsToast = (m) => toasts.push(m);
const renderSurvey = () => renders.push(1);
const key = (k) => { const ev = { key: k, prevented: false, preventDefault() { this.prevented = true; } };
                     surveyScheduleKey(ev, { blur: () => blurs.push(k) }); return ev.prevented; };
const out = {};
surveyScheduleWindowSend();                                  // nothing changed
out.unchanged = sent.length;
surveySchedPending = { start: "08:00" };                     // 08:00 on its way
surveyScheduleWindowSend();                                  // typed back to the saved 10:00: a change
out.back = sent.slice();
surveySchedStart.value = "08:00";
sent.length = 0;
surveyScheduleWindowSend();                                  // the pair on its way, again: no
out.again = sent.length;
surveySchedPending = null;
surveySchedEnd.value = "";
out.tabKey = key("Tab");
out.enterBroken = key("Enter");                              // not whole: stays, says why
out.afterBroken = { blurs: blurs.slice(), toasts: toasts.slice(), renders: renders.length };
surveyScheduleWindowSend();                                  // leaving with it broken: says why, puts it back
out.leaveBroken = { toasts: toasts.length, renders: renders.length };
surveySchedEnd.value = "15:00";
out.enterWhole = key("Enter");
out.blurs = blurs;
console.log(JSON.stringify(out));
""")
    out = _node(tmp_path, js)
    assert out["unchanged"] == 0
    assert out["back"] == [{"action": "schedule", "start": "10:00", "end": "16:00"}] and out["again"] == 0
    assert out["tabKey"] is False
    assert out["enterBroken"] is True and out["afterBroken"] == {
        "blurs": [], "toasts": ["From and Until need a time of day each."], "renders": 0}
    assert out["leaveBroken"] == {"toasts": 2, "renders": 1}
    assert out["enterWhole"] is True and out["blurs"] == ["Enter"]


def test_an_unattended_plan_reads_the_dock_once(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        reads = []
        real_factory = env.mgr.link_factory

        class Link(real_factory):
            async def position(self):
                reads.append(1)
                return await super().position()
        env.mgr.link_factory = Link
        env.world.battery = 20.0                    # refused once planned: no run's reads after
        env.world.publish_states()
        env.mgr.data["plan"]["old"] = True          # created alone can tie (a 15 ms clock)
        with pytest.raises(HomeAssistantError):
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert "old" not in env.mgr.data["plan"] and env.mgr.data["plan"]["dock_mm"]
        assert len(reads) == 1, reads                # the plan's own, handed to the planner
    asyncio.run(main())


def test_with_no_robot_chosen_nothing_is_planned(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        before = copy.deepcopy(env.mgr.data["plan"])
        real = env.mgr.effective_settings
        monkeypatch.setattr(env.mgr, "effective_settings", lambda *a, **k: {**real(*a, **k), "vacuum": None})
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert "Pick the robot vacuum first." in str(err.value)
        assert env.mgr.data["plan"] == before
    asyncio.run(main())



def _off_spot(env, label=None):
    plan = env.mgr.data["plan"]
    return next(t for t in plan["targets"] if label is None or t["label"] == label)


def test_the_users_places_stay_the_only_ones_off_plan_after_plan(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env, per_room=3, spacing=1.0)
        for target in env.mgr.data["plan"]["targets"][:3]:
            status, _ = await env.post("spot", label=target["label"], enabled=False)
            assert status == 200
        users = copy.deepcopy(env.mgr.data["off_places"])
        assert len(users) == 3
        scale = bps.get_bps_data(env.hass)["floor"][0]["scale"]
        for _ in range(8):                          # past the point the rooms run out of new spots
            await _service(env, "start_survey", dwell=60)
            await env.mgr.task
            env.world.advance(600)
            plan, off = env.mgr.data["plan"], set(env.mgr.data["disabled_spots"])
            assert env.mgr.data["off_places"] == users           # never grows by itself
            assert off == set() and len(plan["targets"]) == 9
            for target in plan["targets"]:
                d = min(math.hypot(target["px"][0] - p["px"][0], target["px"][1] - p["px"][1]) / scale
                        for p in users)
                assert d >= 1.0 and target["off_near"] is False, (target["label"], d)
    asyncio.run(main())


def test_a_spot_planned_near_a_place_switched_off_starts_off(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        place = env.mgr.data["plan"]["targets"][-1]        # never driven (the run took the first)
        await env.post("spot", label=place["label"], enabled=False)
        real_build = survey.core.build_plan
        calls = []
        near = {"n": 1}

        def build(*a, **k):
            calls.append(k)
            plan = real_build(*a, **k)
            for n, target in enumerate(plan["targets"]):      # the planner's verdict
                target["off_near"] = n < near["n"]
            return plan
        monkeypatch.setattr(survey.core, "build_plan", build)
        reads = []
        real_factory = env.mgr.link_factory

        class Link(real_factory):
            async def position(self):
                reads.append(1)
                return await super().position()
        env.mgr.link_factory = Link
        env.world.battery = 20.0                    # refused once planned
        env.world.publish_states()
        with pytest.raises(HomeAssistantError):
            await _service(env, "start_survey", max_spots=1, dwell=60)
        plan = env.mgr.data["plan"]
        assert calls[0]["avoid_px"] == [place["px"]] and place["px"] not in calls[0]["visited_px"]
        assert env.mgr.data["disabled_spots"] == [plan["targets"][0]["label"]]
        assert place["px"] not in plan["earlier_px"]           # drawn as earlier stops: no
        # Every spot near one: refused, and the plan stays as it was.
        env.mgr.data["runs"][-1]["started"] = plan["created"] + 1
        env.mgr.data["runs"][-1].setdefault("counts", {})["kept"] = 1
        near["n"] = 100
        before = copy.deepcopy(plan)
        del calls[:], reads[:]
        for _ in range(3):                          # look after look
            with pytest.raises(HomeAssistantError) as err:
                await _service(env, "start_survey", max_spots=1, dwell=60)
            assert "Every spot the planner found is within a metre of a place you switched off" \
                in str(err.value)
        assert env.mgr.data["plan"] == before
        assert len(calls) == 1 and len(reads) == 1             # the same inputs: not planned again
        # Calibration moves a receiver's correction: nothing the planner reads.
        layout_floor = bps.get_bps_data(env.hass)["floor"][0]
        assert layout_floor["receivers"]
        layout_floor["receivers"][0]["correction"] = 1.37
        with pytest.raises(HomeAssistantError):
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert len(calls) == 1 and len(reads) == 1
        # Something changes (another spot switched off): planned again.
        other = next(t for t in before["targets"] if t["label"] not in env.mgr.data["disabled_spots"])
        await env.post("spot", label=other["label"], enabled=False)
        near["n"] = 0
        with pytest.raises(HomeAssistantError) as err:          # battery still low
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert len(calls) == 2 and "Every spot" not in str(err.value)
    asyncio.run(main())


def test_what_needs_no_robot_is_checked_before_the_dock_is_read(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        reads = []
        real_factory = env.mgr.link_factory

        class Link(real_factory):
            async def position(self):
                reads.append(1)
                return await super().position()
        env.mgr.link_factory = Link
        monkeypatch.setattr(survey.core, "frame_drift_m", lambda reg, rooms: 1.0)    # it re-mapped
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert "rooms moved 1.00 m" in str(err.value) and reads == []
    asyncio.run(main())


def test_a_robot_that_leaves_its_dock_while_its_read_is_retried_plans_nothing(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        before = copy.deepcopy(env.mgr.data["plan"])
        real_factory = env.mgr.link_factory
        tries = []

        class Link(real_factory):
            async def position(self):
                tries.append(1)
                if len(tries) == 1:
                    env.world.status = "going_to_target"        # sent off from the app
                    env.world.publish_states()
                    raise RuntimeError("Something went wrong creating the map")
                return await super().position()
        env.mgr.link_factory = Link
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert "Not starting: the robot left its dock (it's 'going_to_target') while BPS read where it is" \
            == str(err.value).split("Robot survey: ", 1)[-1], str(err.value)
        assert tries == [1] and env.mgr.data["plan"] == before
    asyncio.run(main())


def test_a_refused_schedule_send_stops_showing_at_once(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("surveyNum") + _fn("surveyScheduleText") + _fn("surveyScheduleShown") + _fn("surveyScheduleSend")
          + _fn("renderSurveySchedule") + r"""
const el = () => ({ value: "", disabled: false, checked: false, textContent: "", max: "" });
const surveySchedOn = el(), surveySchedDays = el(), surveySchedStart = el(), surveySchedEnd = el(),
      surveySchedStatus = el(), surveySchedIgnoreDock = el();
const document = { activeElement: null };
let surveySchedChain = Promise.resolve(), surveySchedPending = null, surveySchedOut = [];
const surveyFmtTime = () => "";
let surveyStatus = { is_admin: true, schedule: { enabled: true, every_days: 7, start: "10:00", end: "16:00",
                                                 look_min: 15, days_max: 30 } };
const answers = [];
const surveyRequest = (body) => new Promise((ok, no) => answers.push({ body, ok, no }));
const surveyApply = (st) => { surveyStatus = st; };
const bpsToast = () => {};
const renderSurvey = () => renderSurveySchedule(surveyStatus);
const tick = async () => { for (let k = 0; k < 5; k++) await Promise.resolve(); await new Promise(r => setTimeout(r, 0)); };
(async () => {
  const out = {};
  surveyScheduleSend({ action: "schedule", every_days: 3 });
  surveyScheduleSend({ action: "schedule", enabled: false });
  out.both = { days: surveySchedDays.value, on: surveySchedOn.checked, text: surveySchedStatus.textContent };
  await tick();
  answers[0].no(new Error("refused"));
  await tick();
  out.firstRefused = { days: surveySchedDays.value, on: surveySchedOn.checked, pending: surveySchedPending };
  console.log(JSON.stringify(out));
})();
""")
    out = _node(tmp_path, js)
    assert out["both"]["days"] == "3" and out["both"]["on"] is False
    assert out["both"]["text"].startswith("Off.")             # the line says what the fields say
    assert out["firstRefused"] == {"days": "7", "on": False, "pending": {"enabled": False}}


def test_places_switched_off_on_another_floor_change_nothing_here(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        floor = env.mgr.data["plan"]["floor"]
        there = [t["px"] for t in env.mgr.data["plan"]["targets"]]
        env.mgr.data["off_places"] = [{"floor": "Elsewhere", "px": px} for px in there]
        real_build = survey.core.build_plan
        seen = []

        def build(*a, **k):
            seen.append([list(p) for p in k.get("visited_px") or []])
            plan = real_build(*a, **k)
            plan["targets"][0]["px"] = list(there[0])     # right on one of the other floor's
            return plan
        monkeypatch.setattr(survey.core, "build_plan", build)
        env.world.battery = 20.0                    # refused once planned
        env.world.publish_states()
        with pytest.raises(HomeAssistantError):
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert seen and all(px not in seen[0] for px in there[1:]), seen
        assert env.mgr.data["plan"]["floor"] == floor and env.mgr.data["disabled_spots"] == []
    asyncio.run(main())


def test_spots_switched_off_before_2_8_0_stay_off(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        plan = env.mgr.data["plan"]
        a, b = plan["targets"][-1], plan["targets"][-2]
        raw = copy.deepcopy(env.mgr.data)
        raw.pop("off_places")                       # a store from before 2.8.0
        raw["disabled_spots"] = [a["label"], b["label"], "gone-9"]
        state = survey._normalize_state(raw)
        assert {p["floor"] for p in state["off_places"]} == {plan["floor"]}
        assert sorted(map(tuple, (p["px"] for p in state["off_places"]))) == sorted([tuple(a["px"]), tuple(b["px"])])
        # A store that has the key keeps it as it is, empty or not.
        assert survey._normalize_state({**raw, "off_places": []})["off_places"] == []
        assert survey._normalize_state({**raw, "plan": None})["off_places"] == []
        for junk in ({"floor": "F", "targets": 3}, {"floor": "F", "targets": [{"label": ["x"], "px": [1, 2]}]},
                     {"floor": "F", "targets": ["x", None]}, {"floor": 5, "targets": [{"label": "a", "px": [1, 2]}]}):
            assert survey._normalize_state({"plan": junk, "disabled_spots": ["a"]})["off_places"] == []
        # And the next plan BPS makes by itself keeps away from them.
        env.mgr.data = state
        seen = []
        real_build = survey.core.build_plan

        def build(*args, **k):
            seen.append(k["avoid_px"])
            return real_build(*args, **k)
        monkeypatch.setattr(survey.core, "build_plan", build)
        env.world.battery = 20.0
        env.world.publish_states()
        with pytest.raises(HomeAssistantError):
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert sorted(map(tuple, seen[0])) == sorted([tuple(a["px"]), tuple(b["px"])])
    asyncio.run(main())


def test_a_spot_left_out_and_switched_back_on_is_the_users(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        place = env.mgr.data["plan"]["targets"][-1]
        await env.post("spot", label=place["label"], enabled=False)
        real_build = survey.core.build_plan

        scale = bps.get_bps_data(env.hass)["floor"][0]["scale"]

        def build(*a, **k):                         # a room with no space a metre clear
            plan = real_build(*a, **k)
            for n, target in enumerate(plan["targets"][:2]):
                target["px"] = [place["px"][0] + (0.3 + 0.3 * n) * scale, place["px"][1]]
                target["off_near"], target["new"] = True, False
            return plan
        monkeypatch.setattr(survey.core, "build_plan", build)
        env.world.battery = 20.0
        env.world.publish_states()
        with pytest.raises(HomeAssistantError):
            await _service(env, "start_survey", max_spots=1, dwell=60)
        first, second = env.mgr.data["plan"]["targets"][:2]
        assert env.mgr.data["disabled_spots"] == [first["label"], second["label"]]
        status, body = await env.post("spot", label=first["label"], enabled=True)
        assert status == 200
        shown = {t["label"]: t for t in body["plan"]["targets"]}
        assert shown[first["label"]]["off_near"] is False and shown[second["label"]]["off_near"] is True
        assert shown[first["label"]]["new"] is (first["near_m"] is None or first["near_m"] >= 1.0)
        assert env.stored()["plan"]["targets"][0]["off_near"] is False
    asyncio.run(main())


def test_a_robot_whose_status_goes_while_its_read_is_retried_plans_nothing(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        before = copy.deepcopy(env.mgr.data["plan"])
        real_factory = env.mgr.link_factory
        tries = []

        class Link(real_factory):
            async def position(self):
                tries.append(1)
                if len(tries) == 1:
                    env.world.status_override = "unknown"     # off it goes, its status gone
                    env.world.publish_states()
                    raise RuntimeError("Something went wrong creating the map")
                return await super().position()
        env.mgr.link_factory = Link
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", max_spots=1, dwell=60)
        assert "Not starting: the robot isn't on its dock any more (it's 'unknown') after BPS read" \
            in str(err.value), str(err.value)
        assert tries == [1, 1] and env.mgr.data["plan"] == before
    asyncio.run(main())


def test_the_panels_start_reads_the_robot_on_its_dock_only(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        real_factory = env.mgr.link_factory
        tries = []

        class Link(real_factory):
            async def position(self):
                tries.append(1)
                if len(tries) == 1:
                    env.world.status = "cleaning"             # sent off from the app
                    env.world.publish_states()
                    raise RuntimeError("Something went wrong creating the map")
                return await super().position()
        env.mgr.link_factory = Link
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 400 and not env.mgr.active
        assert body["error"] == "Not starting: the robot left its dock (it's 'cleaning') while BPS read where it is"
        assert "sends nothing more" not in body["error"]
    asyncio.run(main())



def test_every_plan_keeps_a_metre_clear_of_the_places_switched_off(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready(per_room=3, spacing=1.0)
        a, b = env.mgr.data["plan"]["targets"][0], env.mgr.data["plan"]["targets"][4]
        for target in (a, b):
            await env.post("spot", label=target["label"], enabled=False)
        places = copy.deepcopy(env.mgr.data["off_places"])
        scale = bps.get_bps_data(env.hass)["floor"][0]["scale"]
        for new_spots in (True, False):             # the panel's own plans too
            status, body = await env.post("plan", per_room=3, spacing=1.0, new_spots=new_spots)
            assert status == 200 and env.mgr.data["off_places"] == places
            assert body["plan"]["disabled"] == [] and body["off_places"] == [p["px"] for p in places]
            for target in body["plan"]["targets"]:
                assert min(math.hypot(target["px"][0] - p["px"][0], target["px"][1] - p["px"][1])
                           for p in places) / scale >= 1.0
        # Another map: the line-up goes, the places stay (floor-plan pixels).
        status, body = await env.post("settings", map_entity=UPSTAIRS_EID)
        assert status == 200 and body["plan"] is None
        assert env.stored()["off_places"] == places
    asyncio.run(main())


def test_a_spots_switch_sets_its_own_place_whatever_the_order(tmp_path, monkeypatch):
    import random

    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready(per_room=3, spacing=1.0)
        plan = env.mgr.data["plan"]
        floor = plan["floor"]
        older = [{"floor": floor, "px": [1.0, 2.0]}, {"floor": "Elsewhere", "px": [3.0, 4.0]}]
        env.mgr.data["off_places"] = copy.deepcopy(older)
        labels = [t["label"] for t in plan["targets"][:4]]
        where = {t["label"]: t["px"] for t in plan["targets"]}
        rng = random.Random(7)
        for _ in range(4):
            last = {}
            for _ in range(12):
                label, on = rng.choice(labels), rng.random() < 0.5
                status, _ = await env.post("spot", label=label, enabled=on)
                assert status == 200
                last[label] = on
            want = {tuple(p["px"]) for p in older} | {tuple(where[l]) for l, on in last.items() if not on}
            got = [tuple(p["px"]) for p in env.mgr.data["off_places"]]
            assert sorted(got) == sorted(want) and len(got) == len(set(got))
            for label in labels:                    # back to all on for the next round
                await env.post("spot", label=label, enabled=True)
    asyncio.run(main())


def test_forgetting_the_places_lets_plans_go_there_again(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        plan = env.mgr.data["plan"]
        floor = plan["floor"]
        mine, left_out = plan["targets"][0], plan["targets"][1]
        await env.post("spot", label=mine["label"], enabled=False)
        env.mgr.data["off_places"].append({"floor": "Elsewhere", "px": [3.0, 4.0]})
        scale = bps.get_bps_data(env.hass)["floor"][0]["scale"]
        env.mgr.data["off_places"].append({"floor": floor, "px": [left_out["px"][0] + 0.5 * scale,
                                                                  left_out["px"][1]]})
        left_out["off_near"], left_out["new"] = True, False      # what BPS left out for it
        env.mgr.data["disabled_spots"].append(left_out["label"])
        status, body = await env.post("forget_places")
        assert status == 200 and body["off_places"] == []
        assert env.stored()["off_places"] == [{"floor": "Elsewhere", "px": [3.0, 4.0]}]
        # BPS's own left-out spot is back on; the one the user switched off stays off.
        assert body["plan"]["disabled"] == [mine["label"]]
        shown = {t["label"]: t for t in body["plan"]["targets"]}
        assert shown[left_out["label"]]["off_near"] is False
        # Non-admins can't.
        status, body = await env.post("forget_places", user=USER)
        assert status == 400 and body.get("code") == "admin_required"
    asyncio.run(main())


def test_the_forget_line_counts_the_places(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = _fn("surveyOffPlacesLine") + r"""
console.log(JSON.stringify([surveyOffPlacesLine(0), surveyOffPlacesLine(1), surveyOffPlacesLine(3),
                            surveyOffPlacesLine(2, true)]));
"""
    out = _node(tmp_path, js)
    assert out[0] == ""
    assert out[1] == ("1 place you switched off is kept out of every plan on this floor, a metre clear "
                      "(the crosses on the map). Click one to forget it, or forget them all to plan "
                      "there again.")
    assert out[2].startswith("3 places you switched off are kept out of every plan")
    # During a run no cross is drawn or clicked: nothing about them.
    assert out[3] == "2 places you switched off are kept out of every plan on this floor, a metre clear."



def test_a_place_let_go_puts_back_the_spots_only_it_kept_out(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env, per_room=2)
        kept = env.mgr.data["plan"]["targets"][-1]
        await env.post("spot", label=kept["label"], enabled=False)
        x, y = kept["px"]
        scale = bps.get_bps_data(env.hass)["floor"][0]["scale"]
        gone = [x + scale, y + 0.5 * scale]          # a place a spot of the next plan sits on
        env.mgr.data["off_places"].append({"floor": env.mgr.data["plan"]["floor"], "px": list(gone)})
        where = [gone,                               # on it: switched back on below
                 [x + scale, y + scale],             # 0.5 m from it, 1.41 m from the kept one
                 [x + scale, y],                     # 0.5 m from it, exactly 1 m from the kept one
                 [x + 0.5 * scale, y]]               # 0.5 m from the kept one
        real_build = survey.core.build_plan

        def build(*a, **k):
            plan = real_build(*a, **k)
            for target, px in zip(plan["targets"], where):
                target["px"] = list(px)
                target["off_near"], target["new"] = True, False
            return plan
        monkeypatch.setattr(survey.core, "build_plan", build)
        env.world.battery = 20.0                     # refused: the plan stays as made
        env.world.publish_states()
        with pytest.raises(HomeAssistantError):
            await _service(env, "start_survey", max_spots=1, dwell=60)
        labels = [t["label"] for t in env.mgr.data["plan"]["targets"][:4]]
        assert len(labels) == 4 and set(labels) <= set(env.mgr.data["disabled_spots"])
        status, body = await env.post("spot", label=labels[0], enabled=True)
        assert status == 200
        assert [p["px"] for p in env.mgr.data["off_places"]] == [kept["px"]]
        assert [s for s in body["plan"]["disabled"] if s in labels] == [labels[3]]
        shown = {t["label"]: t["off_near"] for t in body["plan"]["targets"]}
        assert [shown[l] for l in labels] == [False, False, False, True]
    asyncio.run(main())


def test_forgetting_with_no_line_up_forgets_the_floor_in_use(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        floor = env.mgr.data["plan"]["floor"]
        await env.post("spot", label=env.mgr.data["plan"]["targets"][0]["label"], enabled=False)
        env.mgr.data["off_places"].append({"floor": "Elsewhere", "px": [3.0, 4.0]})
        env.mgr.data.update(registration=None, plan=None, disabled_spots=[])
        assert env.mgr.effective_settings()["floor"] == floor
        status, body = await env.post("forget_places")
        assert status == 200 and body["off_places"] == []
        assert env.stored()["off_places"] == [{"floor": "Elsewhere", "px": [3.0, 4.0]}]
    asyncio.run(main())


def test_a_spot_switched_with_its_floor_gone_or_its_place_junk(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        plan = env.mgr.data["plan"]
        first, second = plan["targets"][:2]
        # Junk from a hand-edited Store: no place is made of it.
        first["px"] = None
        status, _ = await env.post("spot", label=first["label"], enabled=False)
        assert status == 200 and env.mgr.data["off_places"] == []
        real_floor = plan["floor"]
        plan["floor"] = None
        status, _ = await env.post("spot", label=second["label"], enabled=False)
        assert status == 200 and env.mgr.data["off_places"] == []
        plan["floor"] = real_floor
        status, _ = await env.post("spot", label=second["label"], enabled=False)
        assert status == 200 and len(env.mgr.data["off_places"]) == 1
        # The floor's scale gone from the layout: switching on still works,
        # with a spot BPS left out to look at again and a place it'd measure.
        third = plan["targets"][2]
        third["off_near"] = True
        env.mgr.data["disabled_spots"].append(third["label"])
        env.mgr.data["off_places"].append({"floor": real_floor, "px": [1.0, 2.0]})
        for f in bps.get_bps_data(env.hass)["floor"]:
            f["scale"] = None
        status, body = await env.post("spot", label=second["label"], enabled=True)
        assert status == 200, body
        assert env.mgr.data["off_places"] == [{"floor": real_floor, "px": [1.0, 2.0]}]
        assert third["off_near"] is True                # not judged without a scale
    asyncio.run(main())


def test_the_forget_row_shows_for_admins_with_places_and_asks_first(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("surveyNum") + _fn("surveyPt") + _fn("surveyOffPlacesPx") + _fn("surveyOffPlacesShown")
          + _fn("surveyForgetPlacesClick") + _fn("surveyForgetPlace") + _fn("surveyMapClick") + r"""
let surveyStatus = null, answer = false;
const asked = [], sent = [];
async function bpsConfirm(msg, opts) { asked.push([msg, opts.confirmText]); return answer; }
async function surveyAction(body) { sent.push(body); }
(async () => {
  const two = [[1, 2], [3, 4]];
  const shown = [null, {is_admin: true}, {is_admin: true, off_places: []}, {is_admin: false, off_places: two},
                 {is_admin: true, off_places: 2}, {is_admin: true, off_places: [[1, 2], "junk", [3]]},
                 {is_admin: true, off_places: two}]
      .map(st => surveyOffPlacesShown(st));
  await surveyForgetPlacesClick();                       // nothing to forget: no question
  surveyStatus = {is_admin: true, off_places: [[1, 2]]};
  await surveyForgetPlacesClick();                       // asked, declined
  answer = true;
  surveyStatus = {is_admin: true, off_places: [[1, 2], [3, 4], [5, 6]]};
  await surveyForgetPlacesClick();                       // asked, yes
  // A click on one place on the map forgets that one, after asking.
  globalThis.surveyReady = true;
  globalThis.surveyTabShown = () => true;
  globalThis.surveyPinMode = false;
  const toggled = [];
  globalThis.surveyToggleSpot = (l, plan) => toggled.push([l, plan]);
  const ours = [surveyMapClick({place: [3, 4]}, {x: 3, y: 4}),
                surveyMapClick({label: "hall-1", plan: "p1"}, {x: 0, y: 0})];
  await new Promise(r => setTimeout(r, 0));
  answer = false;                                        // a place click declined: nothing sent
  ours.push(surveyMapClick({place: [5, 6]}, {x: 5, y: 6}));
  await new Promise(r => setTimeout(r, 0));
  console.log(JSON.stringify({shown, asked, sent, toggled, ours}));
})();
""")
    out = _node(tmp_path, js)
    assert out["shown"] == [0, 0, 0, 0, 0, 1, 2]
    assert [a[1] for a in out["asked"]] == ["Forget", "Forget", "Forget", "Forget"]
    assert out["asked"][0][0].startswith("Forget the 1 place you switched off?")
    assert out["asked"][1][0].startswith("Forget the 3 places you switched off?")
    assert out["asked"][2][0].startswith("Forget this place you switched off?")
    assert out["sent"] == [{"action": "forget_places"}, {"action": "forget_places", "px": [3, 4]}]
    assert out["toggled"] == [["hall-1", "p1"]] and out["ours"] == [True, True, True]



def test_forgetting_one_place_keeps_the_others(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready(per_room=2)
        plan = env.mgr.data["plan"]
        floor = plan["floor"]
        scale = bps.get_bps_data(env.hass)["floor"][0]["scale"]
        a, b = plan["targets"][0], plan["targets"][1]
        await env.post("spot", label=a["label"], enabled=False)
        env.mgr.data["off_places"] += [{"floor": floor, "px": [b["px"][0] + 0.5 * scale, b["px"][1]]},
                                       {"floor": "Elsewhere", "px": [3.0, 4.0]}]
        b["off_near"], b["new"] = True, False        # left out only for the second place
        env.mgr.data["disabled_spots"].append(b["label"])
        gone = env.mgr.data["off_places"][1]["px"]
        status, body = await env.post("forget_places", px=gone)
        assert status == 200 and body["off_places"] == [a["px"]]
        assert env.stored()["off_places"] == [{"floor": floor, "px": a["px"]}, {"floor": "Elsewhere", "px": [3.0, 4.0]}]
        assert body["plan"]["disabled"] == [a["label"]]       # b back on, a still the user's
        status, body = await env.post("forget_places", px=gone)          # gone already: fine
        assert status == 200 and body["off_places"] == [a["px"]]
        for junk in (None, "x", [1], [1, "y"], {"x": 1}):
            status, body = await env.post("forget_places", px=junk)
            assert status == 400 and "px must be" in body["error"]
        assert len(env.stored()["off_places"]) == 2
        # The panel's JSON writes 410.0 as 410: the same place.
        assert all(v == int(v) for v in a["px"])
        status, body = await env.post("forget_places", px=[int(v) for v in a["px"]])
        assert status == 200 and body["off_places"] == []
        assert env.stored()["off_places"] == [{"floor": "Elsewhere", "px": [3.0, 4.0]}]
    asyncio.run(main())


def test_a_spot_click_on_a_plan_since_replaced_is_refused(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        first = env.mgr.data["plan"]["id"]
        assert isinstance(first, str) and len(first) == 12
        assert env.stored()["plan"]["id"] == first
        status, body = await env.post("plan")
        assert status == 200 and body["plan"]["id"] not in (None, first)
        label = body["plan"]["targets"][0]["label"]
        status, body = await env.post("spot", label=label, enabled=False, plan=first)
        assert status == 400 and "The plan has changed since the panel showed it" in body["error"]
        assert env.mgr.data["disabled_spots"] == [] and env.mgr.data["off_places"] == []
        status, body = await env.post("spot", label=label, enabled=False, plan=env.mgr.data["plan"]["id"])
        assert status == 200 and body["plan"]["disabled"] == [label]
        # A plan from before ids (no id): a panel naming none still gets through.
        del env.mgr.data["plan"]["id"]
        status, _ = await env.post("spot", label=label, enabled=True, plan=None)
        assert status == 200
    asyncio.run(main())


def test_no_spot_is_switched_during_a_run(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        assert env.mgr.active
        label = env.mgr.data["plan"]["targets"][0]["label"]
        status, body = await env.post("spot", label=label, enabled=False)
        assert status == 400 and "Not while the robot survey is running" in body["error"]
        assert env.mgr.data["off_places"] == []
        await env.mgr.task
    asyncio.run(main())


def test_a_robot_on_another_map_with_nothing_lined_up_is_told_to_line_up(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.mgr.data.update(registration=None, plan=None, disabled_spots=[])     # a dropped fit
        env.mgr.data["fit_for"] = {**env.mgr.data["fit_for"], "map_entity": "image.another_map"}
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey")
        assert "Line the robot's map up" in str(err.value)
        assert "another map" not in str(err.value)
    asyncio.run(main())


def test_a_spot_click_names_the_plan_the_panel_shows(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = _fn("surveyToggleSpot") + r"""
let surveyStatus = {plan: {id: "abc123def456", disabled: ["hall-2"]}};
const sent = [];
let polled = 0;
function pollSurvey() { polled += 1; }
const polls = [];
function surveyAction(body, opts) { sent.push(body); polls.push(opts.polls); opts.onError(new Error("changed")); }
surveyToggleSpot("hall-1");
surveyToggleSpot("hall-2");
surveyStatus = {plan: {disabled: []}};
surveyToggleSpot("hall-1");
surveyStatus = {plan: {id: "newer", disabled: []}};
surveyToggleSpot("hall-1", "abc123def456");      // pressed on the older plan
surveyToggleSpot("hall-1", null);                // pressed on one from before ids
console.log(JSON.stringify({sent, polled, polls}));
"""
    out = _node(tmp_path, js)
    assert out["sent"] == [
        {"action": "spot", "label": "hall-1", "enabled": False, "plan": "abc123def456"},
        {"action": "spot", "label": "hall-2", "enabled": True, "plan": "abc123def456"},
        {"action": "spot", "label": "hall-1", "enabled": False, "plan": None},
        {"action": "spot", "label": "hall-1", "enabled": False, "plan": "abc123def456"},
        {"action": "spot", "label": "hall-1", "enabled": False, "plan": None}]
    # Its onError polls: surveyAction mustn't poll again for a look_again.
    assert out["polled"] == 5 and out["polls"] == [True] * 5



def test_a_click_finds_the_spot_first_then_a_place_switched_off(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = _fn("surveyPt") + _fn("surveyOffPlacesPx") + _fn("surveyHitSpot") + r"""
function surveyNum(v) { return typeof v === "number" && Number.isFinite(v); }
let surveyReady = true, surveyBusy = "", surveyPinMode = false, admin = true, running = false;
const SelMapName = "Home", view = {zoom: 2};
function surveyTabShown() { return true; }
function surveyRunActive() { return running; }
function surveyFloorName() { return "Home"; }
function sameFloorName(a, b) { return a === b; }
let surveyStatus = {is_admin: true, off_places: [[100, 100], [300, 100], [520, 100]],
                    plan: {id: "p1"}};
function surveyTargets() {
  return [{t: {label: "hall-1", px: [100, 100]}}, {t: {label: "hall-2", px: [200, 300]}},
          {t: {label: "hall-3", px: [510, 100]}}];
}
const out = [
  surveyHitSpot({x: 104, y: 100}),     // a spot sitting on its own place: the spot
  surveyHitSpot({x: 304, y: 100}),     // a place: 4 px off, inside 14 / zoom
  surveyHitSpot({x: 308, y: 100}),     // 8 px off: outside
  surveyHitSpot({x: 200, y: 290}),     // a spot: 10 px off, inside 24 / zoom
  surveyHitSpot({x: 520, y: 100}),     // a cross 10 px from a spot: on the cross, the cross
  surveyHitSpot({x: 514, y: 100}),     // nearer the spot: the spot
];
view.zoom = 1;
out.push(surveyHitSpot({x: 520, y: 100}));    // zoomed out: still the cross under it
surveyStatus = {is_admin: true, off_places: [], plan: {}};
out.push(surveyHitSpot({x: 100, y: 100}));    // a plan from before ids: no id
surveyStatus = {is_admin: false, off_places: [[300, 100]], plan: {id: "p1"}};
out.push(surveyHitSpot({x: 300, y: 100}));    // not an admin: nothing
surveyStatus = {is_admin: true, off_places: [[300, 100]], plan: {id: "p1"}};
running = true;
out.push(surveyHitSpot({x: 300, y: 100}));    // during a run: nothing
console.log(JSON.stringify(out));
"""
    out = _node(tmp_path, js)
    spot = lambda label, plan="p1": {"label": label, "plan": plan}
    assert out == [spot("hall-1"), {"place": [300, 100]}, None, spot("hall-2"), {"place": [520, 100]},
                   spot("hall-3"), {"place": [520, 100]}, spot("hall-1", None), None, None]



def test_clicks_on_a_set_aside_line_up_keep_it_for_the_robot_coming_back(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        env.hass.states.set(UPSTAIRS_EID, "x", rooms=make_rooms(), friendly_name="Upstairs")
        await env.ready()
        assert (await env.post("pin", px=[280, 480]))[0] == 200
        status, body = await env.post("register")
        assert status == 200
        await env.post("plan")
        plan = env.mgr.data["plan"]
        kept = copy.deepcopy({k: env.stored()[k] for k in ("registration", "plan", "pins", "fit", "off_places")})
        env.hass.states.set("select.robo_selected_map", "Upstairs")
        env.mgr._candidates = None
        label = plan["targets"][0]["label"]
        for action, body in (("spot", {"label": label, "enabled": False, "plan": plan["id"]}),
                             ("unpin", {"index": 0}), ("plan", {"per_room": 1, "new_spots": True}),
                             ("preflight", {}), ("start", {"max_spots": 1})):
            status, answer = await env.post(action, **body)
            assert status == 400 and "The robot is on another map than the one lined up" in answer["error"], action
            assert answer.get("look_again") is True, action
        assert {k: env.stored()[k] for k in kept} == kept
        env.hass.states.set("select.robo_selected_map", "Map 0")
        env.mgr._candidates = None
        status, body = await env.get()
        assert body["registration"] and body["plan"] and body["pins"]
        status, _ = await env.post("spot", label=label, enabled=False, plan=plan["id"])
        assert status == 200
    asyncio.run(main())



def test_the_places_row_and_the_hover_follow_the_click(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = (_fn("surveyNum") + _fn("surveyPt") + _fn("surveyOffPlacesPx") + _fn("surveyOffPlacesShown") + _fn("surveyOffPlacesLine")
          + _fn("renderSurveyOffPlaces") + _fn("mapHoverTargets") + r"""
const el = () => ({style: {display: ""}, textContent: "", disabled: false});
const surveyOffPlaces = el(), surveyOffPlacesText = el(), surveyForgetPlaces = el();
let running = false;
function surveyRunActive(st) { return running; }
let armed = false;
function surveyPinArmed() { return armed; }
const rows = [];
const st = {is_admin: true, off_places: [[1, 2]]};
renderSurveyOffPlaces(st, false);
rows.push([surveyOffPlaces.style.display, surveyOffPlacesText.textContent, surveyForgetPlaces.disabled]);
running = true;
renderSurveyOffPlaces(st, true);
rows.push([surveyOffPlaces.style.display, surveyOffPlacesText.textContent, surveyForgetPlaces.disabled]);
renderSurveyOffPlaces({is_admin: false, off_places: [[1, 2]]}, false);
rows.push([surveyOffPlaces.style.display]);
// Hover: a survey mark first, then a receiver, then a link.
let spot = null, rec = null, link = null;
function surveyHitSpot() { return spot; }
function hitReceiverAt() { return rec; }
function hitRecDistLinkAt() { return link; }
const hovers = [];
spot = {place: [1, 2]}; rec = {entity_id: "r1"}; link = "l1";
hovers.push(mapHoverTargets({x: 1, y: 2}));
spot = null;
hovers.push(mapHoverTargets({x: 1, y: 2}));
rec = null;
hovers.push(mapHoverTargets({x: 1, y: 2}));
hovers.push(mapHoverTargets(null));
// An armed pin takes the click first: nothing hovers (the crosshair).
armed = true; spot = {place: [1, 2]}; rec = {entity_id: "r1"}; link = "l1";
hovers.push(mapHoverTargets({x: 1, y: 2}));
console.log(JSON.stringify({rows, hovers}));
""")
    out = _node(tmp_path, js)
    assert out["rows"][0][0] == "" and "(the crosses on the map)" in out["rows"][0][1] and out["rows"][0][2] is False
    assert out["rows"][1] == ["", "1 place you switched off is kept out of every plan on this floor, a metre clear.", True]
    assert out["rows"][2] == ["none"]
    assert out["hovers"] == [
        {"overSpot": {"place": [1, 2]}, "next": None, "overLink": None},
        {"overSpot": None, "next": "r1", "overLink": None},
        {"overSpot": None, "next": None, "overLink": "l1"},
        {"overSpot": None, "next": None, "overLink": None},
        {"overSpot": None, "next": None, "overLink": None}]



def test_a_refusal_for_a_set_aside_line_up_looks_again(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = _fn("surveyShown") + _fn("surveyAction") + r"""
const SURVEY_SHOWN_ACTIONS = new Set(["settings", "register", "pin"]);
let surveyStatus = null, requests = [];
let surveyStopping = false, surveyBusy = "", polled = 0, toasts = [], answer = null;
function renderSurvey() {}
function surveyApply() {}
function pollSurvey() { polled++; }
function bpsToast(m) { toasts.push(m); }
async function surveyRequest(body) { requests.push(body); const e = new Error("refused"); e.data = answer; throw e; }
(async () => {
  const counts = [];
  for (const a of [{error: "x", look_again: true}, {error: "x"}, null]) {
    polled = 0; answer = a;
    await surveyAction({action: "preflight"});
    counts.push(polled);
  }
  // An onError that polls anyway (the spot click's): once, not twice.
  polled = 0; answer = {error: "x", look_again: true};
  await surveyAction({action: "spot"}, {onError: () => pollSurvey(), polls: true});
  counts.push(polled);
  // A set-up action goes out naming the pair the panel shows.
  surveyStatus = {settings: {vacuum: "vacuum.robo", map_entity: "image.m0", floor: "F"}};
  await surveyAction({action: "pin", px: [1, 2]});
  console.log(JSON.stringify({counts, toasts, last: requests[requests.length - 1]}));
})();
"""
    out = _node(tmp_path, js)
    assert out["counts"] == [1, 0, 0, 1] and out["toasts"] == ["refused"] * 5
    assert out["last"] == {"action": "pin", "px": [1, 2],
                           "shown": {"vacuum": "vacuum.robo", "map_entity": "image.m0", "floor": "F"}}


@pytest.mark.parametrize("action", ["pin", "register"])
def test_a_pin_or_line_up_on_the_new_map_lets_the_old_one_go(tmp_path, monkeypatch, action):
    # Set-up on the map the robot switched to starts afresh: nothing of the
    # old map's pins or holds goes into it.
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        env.hass.states.set(UPSTAIRS_EID, "x", rooms=make_rooms(), friendly_name="Upstairs")
        await env.ready()
        assert (await env.post("pin", px=[280, 480]))[0] == 200
        holds = {"rotation_deg": 2.0, "scale": 1.01}
        assert (await env.post("register", **holds))[0] == 200
        env.hass.states.set("select.robo_selected_map", "Upstairs")
        env.mgr._candidates = None
        body = {"px": [300, 100]} if action == "pin" else {}
        status, answer = await env.post(action, **body)
        assert status == 200, answer
        stored = env.stored()
        assert stored["fit"]["rotation_deg"] is None and stored["fit"]["scale"] is None
        assert len(stored["pins"]) == (1 if action == "pin" else 0)
    asyncio.run(main())


async def _lined_up_then_switched(env):
    """Lined up and planned on Map 0, with a pin and a rotation held; then the
    robot switched to Upstairs by itself. Returns the stored line-up."""
    await env.setup()
    env.hass.states.set(UPSTAIRS_EID, "x", rooms=make_rooms(), friendly_name="Upstairs")
    await env.ready()
    assert (await env.post("pin", px=[280, 480]))[0] == 200
    assert (await env.post("register", rotation_deg=0.5))[0] == 200
    assert (await env.post("plan"))[0] == 200
    kept = copy.deepcopy({k: env.stored()[k] for k in survey._LINE_UP_KEYS})
    env.hass.states.set("select.robo_selected_map", "Upstairs")
    env.mgr._candidates = None
    return kept


def test_a_refused_set_up_action_keeps_the_set_aside_line_up(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _lined_up_then_switched(env)
        line_up = lambda: {k: env.stored()[k] for k in survey._LINE_UP_KEYS}
        # A pin while the robot is out cleaning: refused before anything goes.
        env.world.status_override = "cleaning"
        env.world.publish_states()
        status, answer = await env.post("pin", px=[300, 100])
        assert status == 400 and "has to stand still" in answer["error"], answer
        env.world.status_override = None
        env.world.publish_states()
        assert line_up() == kept
        # A pick that isn't one, a Line up with a hold that isn't one.
        assert (await env.post("settings", tracker="no_such_tag"))[0] == 400
        assert line_up() == kept
        assert (await env.post("register", rotation_deg="abc"))[0] == 400
        assert line_up() == kept
        # A Line up the new map's rooms refuse: the old one back, the aliases
        # as typed (they're the house's, not the map's).
        env.hass.states.set(UPSTAIRS_EID, "x", rooms={}, friendly_name="Upstairs")
        status, answer = await env.post("register", aliases={"Den": "Hall"})
        assert status == 400 and "has no rooms" in answer["error"], answer
        assert line_up() == kept and env.stored()["aliases"] == {"Den": "Hall"}
        # The robot back on Map 0: all of it there.
        env.hass.states.set("select.robo_selected_map", "Map 0")
        env.mgr._candidates = None
        status, body = await env.get()
        assert body["registration"] and body["plan"] and body["pins"] and body["fit"]["rotation_deg"] == 0.5
    asyncio.run(main())


def test_picking_the_pair_a_line_up_was_made_for_keeps_it(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _lined_up_then_switched(env)
        line_up = lambda: {k: env.stored()[k] for k in survey._LINE_UP_KEYS}
        # The map the robot left, picked in the panel: back, as it was. The
        # robot is still on Upstairs, though: no pin, plan from its dock or
        # run goes by Map 0 until it's on Map 0.
        status, body = await env.post("settings", map_entity=MAP_EID)
        assert status == 200 and body["registration"] and body["plan"] and body["pins"]
        assert line_up() == kept
        elsewhere = f"The robot is on {UPSTAIRS_EID}, not on {MAP_EID}, the map picked here"
        status, answer = await env.post("pin", px=[300, 100])
        assert status == 400 and answer["error"].startswith(elsewhere), answer
        status, answer = await env.post("preflight")
        assert any(p.startswith(elsewhere) for p in answer["problems"]), answer
        status, answer = await env.post("start", max_spots=1)
        assert status == 400 and elsewhere in answer["error"]
        env.mgr.data["plan"]["created"] -= 10
        env.mgr.data["runs"] = [{"started": env.mgr.data["plan"]["created"] + 1, "counts": {"kept": 1}}]
        before = copy.deepcopy(env.mgr.data["plan"])
        with pytest.raises(survey.SurveyError) as err:
            await env.mgr.async_start_unattended({}, survey.Context(user_id=None), "schedule")
        assert elsewhere in str(err.value)
        assert env.mgr.data["plan"] == before          # not planned from the other map's dock
        env.mgr.data["runs"] = []
        env.mgr.data["plan"] = copy.deepcopy(kept["plan"])
        status, body = await env.post("plan")           # ordered from its first spot, no dock read
        assert status == 200 and env.stored()["plan"]["dock_mm"] is None, body
        env.mgr.data["plan"] = copy.deepcopy(kept["plan"])
        await env.mgr._save()
        assert line_up() == kept
        # The robot's map not known just now (its select unavailable): back
        # to following it shows the line-up still, and a pick of that map
        # keeps it.
        env.hass.states.set("select.robo_selected_map", "unavailable")
        env.mgr._candidates = None
        status, body = await env.post("settings", map_entity=None)
        assert status == 200, body
        status, body = await env.get()
        assert body["settings"]["map_entity"] is None and body["registration"], body["settings"]
        status, body = await env.post("settings", map_entity=MAP_EID)
        assert status == 200 and body["registration"] and line_up() == kept
        # The panel showed a map BPS doesn't know just now: no change either.
        env.hass.states.set("select.robo_selected_map", "unavailable")
        status, body = await env.post("settings", map_entity=None)
        status, answer = await env.post("settings", shown={"vacuum": VAC, "map_entity": MAP_EID, "floor": "F"},
                                        tracker="phone")
        assert status == 200 and line_up() == kept, answer
        status, body = await env.post("settings", map_entity=MAP_EID)
        # Another map picked lets go of it.
        status, body = await env.post("settings", map_entity=UPSTAIRS_EID)
        assert status == 200 and body["registration"] is None and env.stored()["pins"] == []
    asyncio.run(main())


def test_a_line_up_value_not_known_is_another_than_any_pick(tmp_path, monkeypatch):
    # A refused Line up while the map isn't known keeps the map the line-up
    # was made for; and a line-up whose robot isn't known (a store from
    # before fit_for) goes with a pick of a robot, map or floor.
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        env.hass.states.set(UPSTAIRS_EID, "x", rooms=make_rooms(), friendly_name="Upstairs")
        await env.ready()
        assert (await env.post("pin", px=[280, 480]))[0] == 200
        assert (await env.post("register", rotation_deg=0.5))[0] == 200
        env.hass.states.set("select.robo_selected_map", "unavailable")
        env.mgr._candidates = None
        status, answer = await env.post("register")
        assert status == 400 and answer["error"] == "Pick the robot's map first."
        assert env.stored()["fit_for"]["map_entity"] == MAP_EID
        env.hass.states.set("select.robo_selected_map", "Upstairs")
        env.mgr._candidates = None
        status, body = await env.get()
        assert body["registration"] is None and body["pins"] == []       # set aside, not hidden
        env.mgr.data["fit_for"]["map_entity"] = None                    # not known
        status, body = await env.post("settings", map_entity=MAP_EID)    # even the one it was for
        assert status == 200 and env.stored()["registration"] is None and env.stored()["pins"] == []
    asyncio.run(main())


def test_the_moved_checks_read_the_robots_map_now_not_the_cache(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        env.hass.states.set(UPSTAIRS_EID, "x", rooms=make_rooms(), friendly_name="Upstairs")
        await _driven(env)
        plan = copy.deepcopy(env.stored()["plan"])
        await env.get()                                   # the status fills the cache
        env.hass.states.set("select.robo_selected_map", "Upstairs")   # seconds later
        with pytest.raises(survey.SurveyError) as err:
            await env.mgr.async_start_unattended({}, survey.Context(user_id=None), "schedule")
        assert "the robot is on another map than the one lined up" in str(err.value)
        assert env.stored()["plan"] == plan               # not planned again on the old map
        await env.get()
        env.hass.states.set("select.robo_selected_map", "Map 0")
        status, answer = await env.post("spot", label=plan["targets"][0]["label"], enabled=False,
                                        plan=plan["id"])
        assert status == 200, answer                      # back on its map: the cache isn't asked
    asyncio.run(main())


def test_a_set_up_action_from_a_panel_showing_another_pair_looks_again(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _lined_up_then_switched(env)
        line_up = lambda: {k: env.stored()[k] for k in survey._LINE_UP_KEYS}
        old = {"vacuum": VAC, "map_entity": MAP_EID, "floor": "F"}
        for action, body in (("register", {"rotation_deg": 0.7}), ("pin", {"px": [300, 100]}),
                             ("settings", {"tracker": "phone"})):
            status, answer = await env.post(action, shown=old, **body)
            assert status == 400 and answer.get("look_again") is True, (action, answer)
            assert "has changed since the panel showed it" in answer["error"]
            assert line_up() == kept, action
        # A value the panel didn't know (None) that now sets the line-up it
        # showed aside: refused too. Junk isn't a pair.
        status, answer = await env.post("settings", shown={"map_entity": None}, tracker="phone")
        assert status == 400 and answer.get("look_again") is True and line_up() == kept
        assert (await env.post("settings", shown="junk", tracker="phone"))[0] == 200
        for junk in ([1], 5, {"map_entity": [1]}, {"map_entity": {"a": 1}}):
            assert (await env.post("settings", shown=junk, tracker="phone"))[0] in (200, 400), junk
        # Shown as it is now: a pin on the new map lets the old one go, and
        # starts afresh, with no hold.
        now = {"vacuum": VAC, "map_entity": UPSTAIRS_EID, "floor": "F"}
        status, answer = await env.post("pin", shown=now, px=[300, 100])
        stored = env.stored()
        assert len(stored["pins"]) == 1 and stored["fit"]["rotation_deg"] is None
        assert stored["fit_for"]["map_entity"] == UPSTAIRS_EID
    asyncio.run(main())


def test_the_panel_names_the_pair_it_showed(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = _fn("surveyShown") + r"""
const SURVEY_SHOWN_ACTIONS = new Set(["settings", "register", "pin"]);
let surveyStatus = {settings: {vacuum: "vacuum.robo", map_entity: "image.m0", floor: "F", tracker: "t"}};
const out = [surveyShown({action: "pin", px: [1, 2]}), surveyShown({action: "spot", label: "a"}),
             surveyShown({action: "register", shown: "kept"})];
surveyStatus = {settings: {vacuum: "vacuum.robo", map_entity: "", floor: null}};
out.push(surveyShown({action: "settings", floor: "G"}));
surveyStatus = null;
out.push(surveyShown({action: "settings", floor: "G"}));
console.log(JSON.stringify(out));
"""
    out = _node(tmp_path, js)
    assert out == [
        {"action": "pin", "px": [1, 2], "shown": {"vacuum": "vacuum.robo", "map_entity": "image.m0", "floor": "F"}},
        {"action": "spot", "label": "a"},
        {"action": "register", "shown": "kept"},
        {"action": "settings", "floor": "G", "shown": {"vacuum": "vacuum.robo", "map_entity": None, "floor": None}},
        {"action": "settings", "floor": "G"}]


@pytest.mark.parametrize("how", ["error", "cancelled", "holds"])
def test_a_line_up_cut_short_puts_the_set_aside_one_back(tmp_path, monkeypatch, how):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _lined_up_then_switched(env)

        def boom(*a, **k):
            raise RuntimeError("a bug in the fit")
        if how == "error":
            monkeypatch.setattr(survey.core, "register_floor", boom)
            with pytest.raises(RuntimeError):
                await env.post("register")
        elif how == "holds":
            monkeypatch.setattr(survey.SurveyManager, "_fit_holds", lambda self, body: boom())
            with pytest.raises(RuntimeError):
                await env.post("register")
        else:
            gate = asyncio.Event()
            real = env.hass.async_add_executor_job

            async def held(job, *a):
                await gate.wait()
                return await real(job, *a)
            env.hass.async_add_executor_job = held
            task = asyncio.ensure_future(env.post("register"))
            for _ in range(20):
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            env.hass.async_add_executor_job = real
        # In memory as in the Store: the old line-up, for the robot coming back.
        assert {k: env.mgr.data[k] for k in survey._LINE_UP_KEYS} == kept
        assert {k: env.stored()[k] for k in survey._LINE_UP_KEYS} == kept
    asyncio.run(main())


def test_a_hold_typed_names_the_pair_shown_when_it_was_typed(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    fns = ("surveyShown", "surveyRegister", "surveyFitChanged", "surveyFitFlush", "surveyFitPairDone")
    js = "".join(_fn(f) for f in fns) + r"""
const SURVEY_SHOWN_ACTIONS = new Set(["settings", "register", "pin"]);
const SURVEY_FIT_DEBOUNCE_MS = 400;
let surveyStatus = {settings: {vacuum: "vacuum.robo", map_entity: "image.m0", floor: "F"}};
let surveyBusy = "", surveyFitTimer = null, surveyFitShownAt = null, surveyFitError = null;
let surveyFitSending = false, surveyFitKeep = false, surveyRegError = "", surveyRegFail = null;
const surveyFitDraft = new Map([["el", {}]]), surveyFitTyping = new Set();
const surveyRendered = {regTable: "x"};
const sent = [], noted = [];
let refuse = null, during = null;
function surveyFitCommit() {}
function surveyRunActive() { return false; }
function surveyFitTyped() { return {rotation_deg: 0.9, scale: null}; }
function surveyAliases() { return {}; }
function surveyNoteFitFailure(e) { noted.push(e.message); surveyRegError = e.message; }
function renderSurvey() {}
function pollSurvey() {}
async function surveyAction(body, opts) {
  sent.push(body);
  if (during) { during(); during = null; }                // a commit while it's out
  if (refuse) { const e = new Error("refused"); e.data = refuse; opts.onError(e); return null; }
  return {state: "idle"};
}
(async () => {
  surveyFitChanged("el");                                 // typed on Map 0
  surveyStatus = {settings: {vacuum: "vacuum.robo", map_entity: "image.up", floor: "F"}};  // a poll since
  surveyFitChanged("el");                                 // typed again before it went: still Map 0's
  clearTimeout(surveyFitTimer); surveyFitTimer = null;
  surveyFitKeep = true;                                   // kept from an earlier refusal
  refuse = {look_again: true};
  during = () => surveyFitChanged("el");                  // another nudge while it's out
  await surveyRegister();
  const timerAfterRefusal = surveyFitTimer;
  const afterRefusal = {shownAt: surveyFitShownAt, drafts: surveyFitDraft.size, keep: surveyFitKeep,
                        regError: surveyRegError, noted: noted.length, timer: timerAfterRefusal};
  refuse = null;
  await surveyRegister();                                 // the button, nothing typed: no shown of its own
  surveyFitChanged("el");
  clearTimeout(surveyFitTimer); surveyFitTimer = null;
  await surveyRegister();                                 // typed on Upstairs, sent: cleared
  const shownAt = surveyFitShownAt;
  // A newer entry while one is out, and it goes through: the pair stays for it.
  surveyFitChanged("el");
  clearTimeout(surveyFitTimer); surveyFitTimer = null;
  during = () => surveyFitChanged("el");
  await surveyRegister();
  const keptForNewer = surveyFitShownAt;
  clearTimeout(surveyFitTimer); surveyFitTimer = null;
  surveyFitDraft.clear();
  surveyFitPairDone();
  // Typed, then the status says no admin: the fields go back, the pair with them.
  surveyFitChanged("el");
  clearTimeout(surveyFitTimer);
  surveyStatus = {is_admin: false, settings: {vacuum: "vacuum.robo", map_entity: "image.up", floor: "F"}};
  surveyFitFlush();
  const flushed = surveyFitShownAt;
  // Refused to look again while the other field is still typed in: its
  // typing keeps the pair it started under.
  surveyStatus = {is_admin: true, settings: {vacuum: "vacuum.robo", map_entity: "image.m0", floor: "F"}};
  surveyFitChanged("el");
  clearTimeout(surveyFitTimer); surveyFitTimer = null;
  surveyFitTyping.add("other");
  refuse = {look_again: true};
  await surveyRegister();
  const keptForTyping = surveyFitShownAt;
  console.log(JSON.stringify({sent, afterRefusal, shownAt, keptForNewer, flushed, keptForTyping, n: sent.length}));
})();
"""
    out = _node(tmp_path, js)
    m0 = {"vacuum": "vacuum.robo", "map_entity": "image.m0", "floor": "F"}
    up = {"vacuum": "vacuum.robo", "map_entity": "image.up", "floor": "F"}
    assert out["sent"][0]["shown"] == m0 and out["sent"][0]["rotation_deg"] == 0.9
    # Refused to look again: the hold typed for Map 0 goes, not shown as a line-up error.
    assert out["afterRefusal"] == {"shownAt": None, "drafts": 0, "keep": False, "regError": "", "noted": 0,
                                   "timer": None}
    assert "shown" not in out["sent"][1]
    assert out["sent"][2]["shown"] == up and out["shownAt"] is None
    assert out["keptForNewer"] == up
    assert out["flushed"] is None
    assert out["keptForTyping"] == m0 and out["n"] == 5



def test_a_fit_while_the_robot_is_not_known_keeps_the_robot_it_was_for(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        assert (await env.post("pin", px=[280, 480]))[0] == 200
        assert (await env.post("pin", px=[300, 100]))[0] == 200
        # The map picked, the robot left to its default (the only one).
        assert (await env.post("settings", vacuum=None, map_entity=MAP_EID))[0] == 200
        assert env.stored()["settings"]["vacuum"] is None
        real = survey.discover_vacuums
        monkeypatch.setattr(survey, "discover_vacuums", lambda hass: [])   # gone for a moment
        env.mgr._candidates = None
        status, answer = await env.post("unpin", index=1)                 # fits again, no robot known
        assert status == 200, answer
        assert env.stored()["fit_for"] == {"vacuum": VAC, "map_entity": MAP_EID, "floor": "F"}
        monkeypatch.setattr(survey, "discover_vacuums", real)
    asyncio.run(main())


def test_a_pin_needs_the_map_and_floor_known_before_the_robot_is_read(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        env.hass.states.set(UPSTAIRS_EID, "x", rooms=make_rooms(), friendly_name="Upstairs")
        await env.ready()
        assert (await env.post("pin", px=[280, 480]))[0] == 200
        kept = copy.deepcopy({k: env.stored()[k] for k in survey._LINE_UP_KEYS})
        layout = copy.deepcopy(bps.get_bps_data(env.hass))
        two = copy.deepcopy(layout)
        two["floor"].append({**copy.deepcopy(two["floor"][0]), "name": "G"})
        await bps.save_bps_data(env.hass, two)                 # the floor isn't known now
        env.hass.states.set("select.robo_selected_map", "Upstairs")
        env.mgr._candidates = None
        reads = len([c for c in env.world.commands if c[1] == "position"])
        status, answer = await env.post("pin", px=[300, 100])
        assert status == 400 and answer["error"] == "Pick the floor first."
        assert len([c for c in env.world.commands if c[1] == "position"]) == reads   # not read
        assert {k: env.stored()[k] for k in survey._LINE_UP_KEYS} == kept
        # Back on Map 0 with one floor: Map 0's own pin, nothing of Upstairs'.
        await bps.save_bps_data(env.hass, layout)
        env.hass.states.set("select.robo_selected_map", "Map 0")
        env.mgr._candidates = None
        status, body = await env.get()
        assert body["pins"] == kept["pins"]
    asyncio.run(main())


def test_a_robot_on_a_map_bps_has_no_image_of_is_elsewhere(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        assert (await env.post("settings", map_entity=MAP_EID))[0] == 200
        assert survey.robot_on_another_map(env.hass, VAC, MAP_EID) is None
        maps = ["Map 0", "Upstairs", "Basement"]
        env.hass.states.set("select.robo_selected_map", "Basement", options=maps)   # no image of it
        env.mgr._candidates = None
        elsewhere = f"The robot is on its 'Basement' map, not on {MAP_EID}, the map picked here"
        status, answer = await env.post("pin", px=[300, 100])
        assert status == 400 and answer["error"].startswith(elsewhere), answer
        status, answer = await env.post("preflight")
        assert any(p.startswith(elsewhere) for p in answer["problems"]), answer
        # Map 0 still among its maps: no rename to hint at.
        assert "Renamed" not in answer["problems"][[p.startswith(elsewhere) for p in answer["problems"]].index(True)]
        # Not known (unavailable), or a map found by name: nothing to say.
        env.hass.states.set("select.robo_selected_map", "unavailable", options=maps)
        assert survey.robot_on_another_map(env.hass, VAC, MAP_EID) is None
        assert survey.robot_map_without_image(env.hass, VAC) is None
        env.hass.states.set("select.robo_selected_map", "Basement")      # its maps not known: still
        assert survey.robot_on_another_map(env.hass, VAC, MAP_EID) == "its 'Basement' map"
        assert survey.robot_map_without_image(env.hass, VAC) == "Basement"
        assert not survey.map_name_gone(env.hass, VAC, MAP_EID)
        env.hass.states.set("select.robo_selected_map", "Basement", options=maps)
        assert survey.robot_on_another_map(env.hass, VAC, "image.robo_by_name") is None
        assert survey.robot_on_another_map(env.hass, VAC, None) is None
        assert survey.robot_on_another_map(env.hass, None, MAP_EID) is None
        assert survey.robot_on_another_map(env.hass, VAC, "image.other_map_0_custom") is None
        env.hass.states.set("select.robo_selected_map", "Upstairs")      # one it has: by its image
        assert survey.robot_on_another_map(env.hass, VAC, MAP_EID) == UPSTAIRS_EID
        assert survey.robot_map_without_image(env.hass, VAC) is None
        assert survey.robot_map_without_image(env.hass, None) is None
        assert not survey.map_name_gone(env.hass, VAC, "image.robo_by_name")
        assert not survey.map_name_gone(env.hass, VAC, None)
        env.hass.states.set("select.robo_selected_map", "Basement", options=["Upstairs", "Basement"])
        assert survey.map_name_gone(env.hass, VAC, MAP_EID)
        assert not survey.map_name_gone(env.hass, VAC, "image.other_map_0_custom")   # another robot's
    asyncio.run(main())


def test_the_typed_holds_pair_lives_as_long_as_the_typed_hold(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = _fn("surveyFitPairDone") + r"""
const surveyFitTyping = new Set(); let surveyFitTimer = null, surveyFitSending = false, surveyFitKeep = false, surveyFitShownAt = null;
const surveyFitDraft = new Map();
const out = [];
for (const [timer, sending, keep, drafts] of [[null, false, false, 0], [1, false, false, 0],
                                              [null, true, false, 0], [null, false, true, 0],
                                              [null, false, false, 1]]) {
  surveyFitTimer = timer; surveyFitSending = sending; surveyFitKeep = keep;
  surveyFitDraft.clear(); if (drafts) surveyFitDraft.set("el", {});
  surveyFitShownAt = {map_entity: "image.m0"};
  surveyFitPairDone();
  out.push(surveyFitShownAt === null);
}
console.log(JSON.stringify(out));
"""
    assert _node(tmp_path, js) == [True, False, False, False, False]



def test_a_pin_with_the_map_not_known_is_refused_before_the_robot_is_read(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        kept = copy.deepcopy({k: env.stored()[k] for k in survey._LINE_UP_KEYS})
        env.hass.states.set("select.robo_selected_map", "unavailable")   # two maps, none known
        env.mgr._candidates = None
        reads = len([c for c in env.world.commands if c[1] == "position"])
        status, answer = await env.post("pin", px=[300, 100])
        assert status == 400 and answer["error"] == "Pick the robot's map first."
        assert len([c for c in env.world.commands if c[1] == "position"]) == reads
        assert {k: env.stored()[k] for k in survey._LINE_UP_KEYS} == kept
    asyncio.run(main())


def test_the_fields_showing_the_stored_holds_let_the_typed_pair_go(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = _fn("surveyFitPairDone") + _fn("surveyFitShowStored") + r"""
const rot = {value: "0.9"}, scale = {value: "5"};
const surveyFitFields = new Map([[rot, {key: "rotation_deg"}], [scale, {key: "scale"}]]);
const surveyFitLastText = new Map(), surveyFitDraft = new Map([[rot, {}], [scale, {}]]);
const surveyFitTyping = new Set(); let surveyFitTimer = null, surveyFitSending = false, surveyFitKeep = false;
let surveyFitShownAt = {map_entity: "image.m0"}, surveyFitError = {el: scale, text: "Scale must be..."};
const document = {activeElement: null};
function surveyFitText(v) { return v == null ? "" : String(v); }
const out = [];
document.activeElement = rot;                           // still typing in Rotation
surveyFitShowStored({rotation_deg: 0.5, scale: null});
out.push([rot.value, scale.value, surveyFitDraft.size, surveyFitError, surveyFitShownAt]);
document.activeElement = null;
surveyFitShowStored({rotation_deg: 0.5, scale: null});
out.push([rot.value, scale.value, surveyFitDraft.size, surveyFitError, surveyFitShownAt]);
console.log(JSON.stringify(out));
"""
    out = _node(tmp_path, js)
    assert out[0] == ["0.9", "", 1, None, {"map_entity": "image.m0"}]   # Rotation's draft keeps its pair
    assert out[1] == ["0.5", "", 0, None, None]



# --------------------------------------------------------------------------- #
# Fourteenth round: the robot's own map, the pair a pick or a Line up is for
# --------------------------------------------------------------------------- #
def _line_up_of(env):
    return {k: copy.deepcopy(env.stored()[k]) for k in survey._LINE_UP_KEYS}


async def _robot_on(env, name, **attrs):
    env.hass.states.set("select.robo_selected_map", name, **attrs)
    env.mgr._candidates = None
    return (await env.get())[1]


def _shown(body):
    return {k: body["settings"].get(k) for k in ("vacuum", "map_entity", "floor")}


async def _following(env):
    """Lined up, pinned, held and planned on Map 0 with the tag the only
    pick: the robot and its map follow their defaults."""
    await env.setup()
    env.hass.states.set(UPSTAIRS_EID, "x", rooms=make_rooms(), friendly_name="Upstairs")
    assert (await env.post("settings", tracker=TRACKER))[0] == 200
    assert (await env.post("register"))[0] == 200
    assert (await env.post("pin", px=[280, 480]))[0] == 200
    assert (await env.post("register", rotation_deg=0.5))[0] == 200
    assert (await env.post("plan", per_room=1))[0] == 200
    assert env.stored()["settings"]["vacuum"] is None and env.stored()["settings"]["map_entity"] is None
    kept = _line_up_of(env)
    assert kept["registration"] and kept["pins"] and kept["plan"] and kept["fit"]["rotation_deg"] == 0.5
    return kept


def test_a_map_renamed_in_the_roborock_app_waits_for_a_restart(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        assert (await env.post("settings", map_entity=MAP_EID))[0] == 200
        assert (await env.post("pin", px=[280, 480]))[0] == 200
        assert (await env.post("plan", per_room=1))[0] == 200
        kept = _line_up_of(env)
        # 'Map 0' renamed: the select says so at once, its image keeps its
        # old name. As a map deleted for a new one would read: another map.
        await _robot_on(env, "Ground floor", options=["Ground floor", "Upstairs"])
        assert survey.robot_on_another_map(env.hass, VAC, MAP_EID) == "its 'Ground floor' map"
        assert survey.map_name_gone(env.hass, VAC, MAP_EID)
        status, answer = await env.post("pin", px=[300, 100])
        assert status == 400 and answer["error"].startswith(
            f"The robot is on its 'Ground floor' map, not on {MAP_EID}"), answer
        assert f"(Renamed {MAP_EID}'s map in the Roborock app? Restart Home Assistant" in answer["error"]
        status, answer = await env.post("preflight")
        assert any("Restart Home Assistant" in p for p in answer["problems"]), answer
        assert _line_up_of(env) == kept
        # Another map renamed while the robot is on it: no hint about Map 0.
        await _robot_on(env, "Second", options=["Map 0", "Second"])
        status, answer = await env.post("pin", px=[300, 100])
        assert status == 400 and "its 'Second' map" in answer["error"] and "Renamed" not in answer["error"]
        # Map 0 renamed, the robot on Upstairs (an image): switching back
        # can't help till a restart either, so the hint stays.
        await _robot_on(env, "Upstairs", options=["Ground floor", "Upstairs"])
        status, answer = await env.post("pin", px=[300, 100])
        assert status == 400 and answer["error"].startswith(f"The robot is on {UPSTAIRS_EID}"), answer
        assert "Restart Home Assistant" in answer["error"]
    asyncio.run(main())


def test_following_the_robot_onto_a_map_bps_has_no_image_of_sets_the_line_up_aside(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        maps = ["Map 0", "Upstairs", "Basement"]
        body = await _robot_on(env, "Basement", options=maps)
        assert body["settings"]["map_entity"] is None
        assert body["registration"] is None and body["pins"] == [] and body["plan"] is None
        assert env.mgr._robot_elsewhere(body["settings"]) == "its 'Basement' map"
        assert env.mgr._elsewhere_text(body["settings"]).startswith(
            f"The robot is on its 'Basement' map, not on {MAP_EID}, the map picked here")
        for action in ("plan", "preflight", "start"):
            status, answer = await env.post(action)
            assert status == 400 and answer.get("look_again"), (action, answer)
        with pytest.raises(survey.SurveyError, match="another map than the one lined up"):
            await env.mgr.async_start_unattended({}, None, "the schedule")
        assert _line_up_of(env) == kept
        # Following, its map not known (unavailable): nothing moved, as before.
        body = await _robot_on(env, "unavailable", options=maps)
        assert body["registration"] is not None
        body = await _robot_on(env, "Map 0", options=maps)
        assert body["registration"] is not None and _line_up_of(env) == kept
    asyncio.run(main())


def test_a_line_up_with_the_map_or_floor_not_known_changes_nothing(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        body = await _robot_on(env, "Upstairs")                    # set aside
        shown = _shown(body)
        await _robot_on(env, "unavailable")                        # and then not known
        for extra in ({"rotation_deg": 3.0}, {}, {"aliases": {"Kitchen": "Cuisine"}}):
            status, answer = await env.post("register", shown=shown, **extra)
            assert status == 400 and answer["error"] == "Pick the robot's map first.", answer
            assert _line_up_of(env) == kept
        assert env.stored()["aliases"] == {}
        # The floor not known (a second one, none picked): the same.
        await _robot_on(env, "Map 0")
        layout = copy.deepcopy(bps.get_bps_data(env.hass))
        layout["floor"].append({**copy.deepcopy(layout["floor"][0]), "name": "G"})
        await bps.save_bps_data(env.hass, layout)
        env.mgr._candidates = None
        status, answer = await env.post("register", rotation_deg=3.0)
        assert status == 400 and answer["error"] == "Pick the floor first."
        assert _line_up_of(env) == kept
    asyncio.run(main())


def _second_robot(env):
    from test_survey import _entry
    for e in (_entry("vacuum.robo2", "roborock", "duid456"),
              _entry("select.robo2_selected_map", "roborock", "selected_map_duid456"),
              _entry("image.robo2_map", "roborock_custom_map", "duid456_custom_map_Home")):
        env.registry.entities[e.entity_id] = e
    env.hass.states.set("vacuum.robo2", "docked")
    env.hass.states.set("select.robo2_selected_map", "Home")
    env.hass.states.set("image.robo2_map", "x", rooms=make_rooms())
    env.mgr._candidates = None


def test_picking_the_line_ups_own_robot_among_two_keeps_it(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        _second_robot(env)
        body = await _robot_on(env, "Upstairs")
        assert body["settings"]["vacuum"] is None and body["registration"] is not None
        status, body = await env.post("settings", vacuum=VAC, shown=_shown(body))
        assert status == 200 and body["settings"]["map_entity"] == UPSTAIRS_EID
        assert body["registration"] is None                       # set aside, not let go
        assert _line_up_of(env) == kept
        body = await _robot_on(env, "Map 0")
        assert body["registration"] is not None and _line_up_of(env) == kept
        # The other robot is another pick: it goes.
        status, body = await env.post("settings", vacuum="vacuum.robo2", shown=_shown(body))
        assert status == 200 and env.stored()["registration"] is None and env.stored()["pins"] == []
    asyncio.run(main())


def test_a_map_picked_while_no_robot_was_known_stays_for_its_robot(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        _second_robot(env)
        await env.mgr.async_ensure_loaded()
        env.mgr.data["settings"].update(tracker=TRACKER, vacuum=None, map_entity=MAP_EID)
        assert (await env.post("settings", vacuum=VAC))[0] == 200
        assert env.stored()["settings"]["map_entity"] == MAP_EID          # Map 0 is this robot's
        env.mgr.data["settings"].update(vacuum=None, map_entity=MAP_EID)
        assert (await env.post("settings", vacuum="vacuum.robo2"))[0] == 200
        assert env.stored()["settings"]["map_entity"] is None             # not robo2's
        env.mgr.data["settings"].update(vacuum=None, map_entity=None)
        assert (await env.post("settings", vacuum=VAC))[0] == 200
        assert env.stored()["settings"]["map_entity"] is None             # follows
        env.mgr.data["settings"].update(vacuum=VAC, map_entity="image.robo2_map")
        assert (await env.post("settings", vacuum="vacuum.robo2"))[0] == 200
        assert env.stored()["settings"]["map_entity"] is None             # the old robot's pick goes
    asyncio.run(main())


def test_pins_from_before_fit_for_with_no_line_up(tmp_path):
    pin = {"mm": [16000.0, 19000.0], "px": [280.0, 480.0]}
    state = survey._normalize_state({"settings": {"tracker": TRACKER}, "pins": [pin]})
    assert state["pins"] == [] and state["fit_for"] is None              # no map says where
    state = survey._normalize_state({"settings": {"tracker": TRACKER, "map_entity": MAP_EID},
                                     "pins": [pin]})
    assert state["pins"] == [] and state["fit_for"] is None              # nor a floor
    state = survey._normalize_state({"settings": {"tracker": TRACKER, "vacuum": VAC, "map_entity": MAP_EID,
                                                  "floor": "F"}, "pins": [pin]})
    assert state["pins"] == [pin] and state["fit_for"] == {"vacuum": VAC, "map_entity": MAP_EID, "floor": "F"}
    state = survey._normalize_state({"settings": {}, "pins": [pin],
                                     "registration": {"map_entity": MAP_EID, "floor": "F"}})
    assert state["pins"] == [pin] and state["fit_for"] == {"vacuum": None, "map_entity": MAP_EID, "floor": "F"}
    state = survey._normalize_state({"settings": {"map_entity": MAP_EID, "floor": "F"}, "pins": [pin],
                                     "fit_for": {"vacuum": VAC, "map_entity": UPSTAIRS_EID, "floor": "F"}})
    assert state["fit_for"]["map_entity"] == UPSTAIRS_EID                # its own, when it has one



def test_a_pin_is_armed_for_the_floor_picked_not_the_one_drawn(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    js = _fn("surveyPinFloor") + _fn("surveyPinModeClick") + r"""
let surveyStatus = null, surveyPinMode = false, SelMapName = "F";
const toasts = [], armed = [];
function surveyFloorName() { return "F"; }                // the floor drawn on
function sameFloorName(a, b) { return a === b; }
function bpsToast(t) { toasts.push(t); }
function surveySetPinMode(on) { armed.push(on); surveyPinMode = on; }
const out = [surveyPinFloor()];
surveyStatus = {settings: {floor: null}, registration: {floor: "F"}, candidates: {floors: ["F", "G"]}};
out.push(surveyPinFloor());
surveyPinModeClick();                                     // no floor picked: not armed
surveyStatus = {settings: {floor: "G"}, registration: {floor: "F"}};
out.push(surveyPinFloor());
surveyPinModeClick();                                     // picked G, F shown: not armed
surveyStatus = {settings: {floor: "F"}};
surveyPinModeClick();                                     // armed
surveyPinModeClick();                                     // and cancelled
console.log(JSON.stringify({out, toasts, armed}));
"""
    res = _node(tmp_path, js)
    assert res["out"] == [None, None, "G"]
    assert res["armed"] == [True, False]
    assert [x.startswith("Pick the robot's floor first") for x in res["toasts"][:2]] == [True, True]
    assert res["toasts"][2].startswith("Click where the robot is")



def test_picking_the_line_ups_robot_after_another_robots_map_keeps_it(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        _second_robot(env)
        await _robot_on(env, "Upstairs")
        env.mgr.data["settings"]["map_entity"] = "image.robo2_map"        # robo2's, no robot known
        status, body = await env.post("settings", vacuum=VAC)
        assert status == 200 and env.stored()["settings"]["map_entity"] is None
        assert body["registration"] is None and _line_up_of(env) == kept   # set aside
        body = await _robot_on(env, "Map 0")
        assert body["registration"] is not None and _line_up_of(env) == kept
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# Fifteenth round
# --------------------------------------------------------------------------- #
def test_a_map_renamed_or_deleted_while_following_sets_the_line_up_aside(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        body = await _robot_on(env, "Ground floor", options=["Ground floor", "Upstairs"])
        assert body["settings"]["map_entity"] is None and body["registration"] is None
        assert not any(m["selected"] for v in body["candidates"]["vacuums"] for m in v["maps"])
        for action in ("plan", "preflight", "start"):
            status, answer = await env.post(action)
            assert status == 400 and answer.get("look_again"), (action, answer)
            assert "Restart Home Assistant" in answer["error"], answer
        with pytest.raises(survey.SurveyError, match="Restart Home Assistant"):
            await env.mgr.async_start_unattended({}, None, "the schedule")
        for action in ("register", "pin"):
            status, answer = await env.post(action, **({"px": [300, 100]} if action == "pin" else {}))
            assert status == 400 and answer["error"].startswith(
                "BPS has no image of the robot's map 'Ground floor'"), (action, answer)
        assert _line_up_of(env) == kept
        # A new map made, then the lined-up one deleted: the same, never the
        # deleted map's image taken for the robot's.
        body = await _robot_on(env, "Basement", options=["Upstairs", "Basement"])
        assert body["settings"]["map_entity"] is None and body["registration"] is None
        status, answer = await env.post("start")
        assert status == 400 and answer.get("look_again")
        body = await _robot_on(env, "Map 0", options=["Map 0", "Upstairs"])
        assert body["registration"] is not None and _line_up_of(env) == kept
    asyncio.run(main())


def test_the_set_aside_refusal_asks_about_the_lined_up_maps_rename(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await _following(env)
        # Map 0 renamed while the robot is on Upstairs (an image): the
        # refusals ask about Map 0, the line-up's map, not Upstairs.
        await _robot_on(env, "Upstairs", options=["Ground floor", "Upstairs"])
        for action in ("plan", "preflight", "start"):
            status, answer = await env.post(action)
            assert status == 400 and answer.get("look_again"), (action, answer)
            assert f"(Renamed {MAP_EID}'s map in the Roborock app? Restart Home Assistant" in answer["error"]
        with pytest.raises(survey.SurveyError, match="Restart Home Assistant"):
            await env.mgr.async_start_unattended({}, None, "the schedule")
        # After the restart: 'Ground floor' has its image, Map 0's is
        # orphaned. No restart to ask for: the map is gone.
        from test_survey import _entry
        e = _entry("image.robo_ground_floor_custom", "roborock_custom_map", f"{survey_slug(env)}_custom_map_Ground floor")
        env.registry.entities[e.entity_id] = e
        env.hass.states.set(e.entity_id, "x", rooms=make_rooms(), friendly_name="Ground floor")
        env.mgr._candidates = None
        assert survey.maps_without_image(env.hass, VAC) == []
        status, answer = await env.post("start")
        assert status == 400 and "Restart" not in answer["error"], answer
        assert f"({MAP_EID}'s map is no longer among the robot's maps" in answer["error"], answer
        # Picked by hand, the same.
        assert (await env.post("settings", map_entity=MAP_EID))[0] == 200
        status, answer = await env.post("preflight")
        assert any("is no longer among the robot's maps" in p and "Restart" not in p
                   for p in answer["problems"]), answer
    asyncio.run(main())


def survey_slug(env):
    return env.registry.async_get(VAC).unique_id


def test_a_disabled_image_with_one_other_map_says_enable_it_too(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        env.registry.entities[MAP_EID].disabled_by = "user"
        # Upstairs is its only map with an image now, but not the one it's on.
        body = await _robot_on(env, "Map 0", options=["Map 0", "Upstairs"])
        assert body["settings"]["map_entity"] is None, body["settings"]
        for action in ("register", "pin"):
            status, answer = await env.post(action, **({"px": [300, 100]} if action == "pin" else {}))
            assert status == 400 and answer["error"].startswith(
                "BPS's image of the robot's map 'Map 0' is disabled in Home Assistant: enable it"), answer
        status, answer = await env.post("preflight")
        assert any("is disabled in Home Assistant" in p for p in answer["problems"]), answer
        assert _line_up_of(env) == kept
        # Its select not known: its only map, as before.
        body = await _robot_on(env, "unavailable")
        assert body["settings"]["map_entity"] == UPSTAIRS_EID
        # Enabled again: back as it was.
        env.registry.entities[MAP_EID].disabled_by = None
        body = await _robot_on(env, "Map 0", options=["Map 0", "Upstairs"])
        assert body["settings"]["map_entity"] == MAP_EID and body["registration"] and _line_up_of(env) == kept
    asyncio.run(main())


def test_a_disabled_image_of_the_robots_map_says_enable_it(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await _following(env)
        from test_survey import _entry
        e = _entry("image.robo_basement_custom", "roborock_custom_map", f"{survey_slug(env)}_custom_map_Basement")
        env.registry.entities[e.entity_id] = e          # two images left: no default map
        env.hass.states.set(e.entity_id, "x", rooms=make_rooms(), friendly_name="Basement")
        env.registry.entities[MAP_EID].disabled_by = "user"
        body = await _robot_on(env, "Map 0", options=["Map 0", "Upstairs", "Basement"])
        assert body["settings"]["map_entity"] is None
        assert survey.robot_map_image_disabled(env.hass, VAC) and survey.robot_map_without_image(env.hass, VAC) == "Map 0"
        assert "Map 0" not in survey.maps_without_image(env.hass, VAC)
        for action in ("register", "pin"):
            status, answer = await env.post(action, **({"px": [300, 100]} if action == "pin" else {}))
            assert status == 400 and answer["error"].startswith(
                "BPS's image of the robot's map 'Map 0' is disabled in Home Assistant: enable it"), answer
        env.registry.entities[MAP_EID].disabled_by = None
        await _robot_on(env, "Map 0", options=["Map 0", "Upstairs", "Basement"])
        assert not survey.robot_map_image_disabled(env.hass, VAC) and not survey.robot_map_without_image(env.hass, VAC)
        # Only the map integration's images count: another entity with
        # their unique-id shape isn't an image of 'Cellar'.
        stray = _entry("sensor.robo_cellar_size", "other", f"{survey_slug(env)}_custom_map_Cellar")
        env.registry.entities[stray.entity_id] = stray
        await _robot_on(env, "Cellar", options=["Map 0", "Upstairs", "Basement", "Cellar"])
        assert not survey.robot_map_image_disabled(env.hass, VAC)
        assert survey.maps_without_image(env.hass, VAC) == ["Cellar"]
        status, answer = await env.post("register")
        assert answer["error"].startswith("BPS has no image of the robot's map 'Cellar'"), answer
    asyncio.run(main())


def test_a_line_up_shown_set_aside_and_back_in_force_refuses_a_line_up(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        body = await _robot_on(env, "Basement", options=["Map 0", "Upstairs", "Basement"])
        assert body["settings"]["map_entity"] is None and body["fit"] in (None, {}) or body["registration"] is None
        shown = _shown(body)
        env.hass.states.set("select.robo_selected_map", "Map 0", options=["Map 0", "Upstairs", "Basement"])
        env.mgr._candidates = None
        # The panel hadn't caught up: its empty Rotation isn't the line-up's.
        status, answer = await env.post("register", shown=shown, rotation_deg=None, scale=None)
        assert status == 400 and answer.get("look_again"), answer
        assert _line_up_of(env) == kept
        status, body = await env.get()
        status, answer = await env.post("register", shown=_shown(body))
        assert status == 200, answer
    asyncio.run(main())


def test_a_beta_line_up_record_with_its_map_not_known_takes_the_line_ups(tmp_path):
    pin = {"mm": [16000.0, 19000.0], "px": [280.0, 480.0]}
    reg = {"map_entity": MAP_EID, "floor": "F"}
    state = survey._normalize_state({"fit_for": {"vacuum": VAC, "map_entity": None, "floor": "F"},
                                     "registration": reg, "pins": [pin]})
    assert state["fit_for"] == {"vacuum": VAC, "map_entity": MAP_EID, "floor": "F"} and state["pins"] == [pin]
    state = survey._normalize_state({"fit_for": {"vacuum": VAC, "map_entity": MAP_EID, "floor": None},
                                     "registration": reg, "pins": [pin]})
    assert state["fit_for"]["floor"] == "F" and state["pins"] == [pin]
    # No line-up to say: the pins name no map.
    state = survey._normalize_state({"fit_for": {"vacuum": VAC, "map_entity": None, "floor": "F"},
                                     "pins": [pin]})
    assert state["fit_for"]["map_entity"] is None and state["pins"] == []
    state = survey._normalize_state({"fit_for": {"vacuum": VAC, "map_entity": MAP_EID, "floor": None},
                                     "pins": [pin]})
    assert state["pins"] == []
    # A line-up for another map doesn't fill it.
    state = survey._normalize_state({"fit_for": {"vacuum": VAC, "map_entity": UPSTAIRS_EID, "floor": None},
                                     "registration": reg, "pins": [pin]})
    assert state["fit_for"]["floor"] is None and state["pins"] == []


def test_a_pin_read_while_the_robot_switched_maps_changes_nothing(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        switch = {"to": None}
        real = env.mgr._make_link

        def make(vacuum, context, entities=None):
            link = real(vacuum, context, entities)
            position = link.position

            async def read():
                mm = await position()
                if switch["to"]:
                    env.hass.states.set("select.robo_selected_map", switch["to"], **switch.get("attrs", {}))
                return mm
            link.position = read
            return link
        env.mgr._make_link = make
        cases = (("Upstairs", {}), ("unavailable", {}),
                 ("Basement", {"options": ["Map 0", "Upstairs", "Basement"]}))
        for to, attrs in cases:
            env.hass.states.set("select.robo_selected_map", "Map 0")
            env.mgr._candidates = None
            switch.update(to=to, attrs=attrs)
            status, answer = await env.post("pin", px=[300, 100])
            assert status == 400 and answer.get("look_again"), (to, answer)
            assert _line_up_of(env) == kept, to
        # Map 0 picked by hand: the robot switching meanwhile changes no
        # setting, but it was read on Upstairs.
        env.hass.states.set("select.robo_selected_map", "Map 0")
        env.mgr._candidates = None
        assert (await env.post("settings", map_entity=MAP_EID))[0] == 200
        kept = _line_up_of(env)
        switch.update(to="Upstairs", attrs={})
        status, answer = await env.post("pin", px=[300, 100])
        assert status == 400 and answer.get("look_again") and _line_up_of(env) == kept, answer
        # The robot's map unchanged by the read: pinned.
        env.hass.states.set("select.robo_selected_map", "Map 0")
        switch.update(to=None)
        assert (await env.post("pin", px=[300, 100]))[0] == 200
    asyncio.run(main())


def test_a_hold_names_the_pair_shown_when_typing_started(tmp_path):
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    fns = ("surveyShown", "surveyFitCommit", "surveyFitTypingStarts", "surveyFitChanged",
           "surveyFitPairDone", "surveyFitShowStored")
    js = "".join(_fn(f) for f in fns) + r"""
const SURVEY_SHOWN_ACTIONS = new Set(["settings", "register", "pin"]);
const SURVEY_FIT_DEBOUNCE_MS = 400;
const rot = {value: "0.5"}, scale = {value: ""};
const surveyFitFields = new Map([[rot, {key: "rotation_deg"}], [scale, {key: "scale"}]]);
const surveyFitLastText = new Map(), surveyFitDraft = new Map(), surveyFitTyping = new Set();
let surveyFitTimer = null, surveyFitSending = false, surveyFitKeep = false, surveyFitShownAt = null;
let surveyFitError = null;
const document = {activeElement: null};
function surveyFitText(v) { return v == null ? "" : String(v); }
function surveyFitFlush() {}
const m0 = {settings: {vacuum: "vacuum.robo", map_entity: "image.m0", floor: "F"}};
const up = {settings: {vacuum: "vacuum.robo", map_entity: "image.up", floor: "F"}};
const out = {};
let surveyStatus = m0;
document.activeElement = rot;
rot.value = "1.2"; surveyFitTypingStarts(rot);            // typing under Map 0
surveyStatus = up;                                          // a poll shows the switch
surveyFitShowStored({rotation_deg: null, scale: null});     // the field being typed in is left be
out.whileTyping = [rot.value, surveyFitShownAt && surveyFitShownAt.map_entity];
surveyFitChanged(rot);                                      // Enter
out.committed = surveyFitShownAt && surveyFitShownAt.map_entity;
out.typingAfterCommit = surveyFitTyping.size;
clearTimeout(surveyFitTimer); surveyFitTimer = null;
// Typing given up (left the field, no change): the pair goes with it.
surveyFitDraft.clear(); surveyFitShownAt = null; surveyStatus = m0;
surveyFitTypingStarts(scale);
out.started = surveyFitShownAt && surveyFitShownAt.map_entity;
surveyFitTyping.delete(scale); document.activeElement = null;
surveyFitShowStored({rotation_deg: null, scale: null});
out.leftAlone = surveyFitShownAt;
// A field shown from the status again isn't being typed in any more.
surveyFitTyping.add(scale);
surveyFitShowStored({rotation_deg: null, scale: null});
out.typingAfter = surveyFitTyping.size;
console.log(JSON.stringify(out));
"""
    out = _node(tmp_path, js)
    assert out["whileTyping"] == ["1.2", "image.m0"]
    assert out["committed"] == "image.m0" and out["typingAfterCommit"] == 0
    assert out["started"] == "image.m0" and out["leftAlone"] is None
    assert out["typingAfter"] == 0



# --------------------------------------------------------------------------- #
# Sixteenth round: a robot read, then the pair again; what Start says
# --------------------------------------------------------------------------- #
def _switch_during_reads(env, to, **attrs):
    """The robot's map switches while its position is read (once)."""
    real = env.mgr.link_factory
    flips = []

    class Link(real):
        async def position(self):
            pos = await super().position()
            if not flips:
                flips.append(True)
                env.hass.states.set("select.robo_selected_map", to, **attrs)
            return pos
    env.mgr.link_factory = Link
    return flips


def test_a_start_whose_dock_read_saw_the_robot_switch_maps_launches_nothing(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        for to, attrs in (("Upstairs", {}), ("Basement", {"options": ["Map 0", "Upstairs", "Basement"]})):
            await _robot_on(env, "Map 0")
            flips = _switch_during_reads(env, to, **attrs)
            status, answer = await env.post("start", max_spots=1, dwell=60)
            assert flips and status == 400 and answer.get("look_again"), answer
            assert "changed while its dock was read" in answer["error"]
            assert env.mgr.run is None and env.mgr.task is None and "goto" not in env.world.names()
            assert _line_up_of(env) == kept
        # Picked by hand: no setting changes, but the robot was read elsewhere.
        await _robot_on(env, "Map 0")
        assert (await env.post("settings", map_entity=MAP_EID))[0] == 200
        kept = _line_up_of(env)
        flips = _switch_during_reads(env, "Upstairs")
        status, answer = await env.post("start", max_spots=1, dwell=60)
        assert flips and status == 400 and "changed while its dock was read" in answer["error"]
        assert env.mgr.run is None and _line_up_of(env) == kept
    asyncio.run(main())


def test_a_plan_whose_dock_read_saw_the_robot_switch_maps_keeps_the_old_plan(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        kept = await _following(env)
        await _robot_on(env, "Map 0")
        flips = _switch_during_reads(env, "Upstairs")
        status, answer = await env.post("plan", per_room=1)
        assert flips and status == 400 and answer.get("look_again"), answer
        assert "changed while its dock was read" in answer["error"]
        assert _line_up_of(env) == kept
    asyncio.run(main())


def test_a_schedule_plan_whose_dock_read_saw_the_robot_switch_keeps_the_old_plan(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await _driven(env)
        plan = copy.deepcopy(env.stored()["plan"])
        flips = _switch_during_reads(env, "Upstairs")
        with pytest.raises(survey.SurveyError, match="changed while its dock was read"):
            await env.mgr.async_start_unattended({}, None, "the schedule")
        assert flips and env.stored()["plan"] == plan and not env.mgr.active
    asyncio.run(main())


def test_start_says_what_to_pick_when_the_floor_or_map_is_not_known(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await _following(env)
        layout = copy.deepcopy(bps.get_bps_data(env.hass))
        two = copy.deepcopy(layout)
        two["floor"].append({**copy.deepcopy(two["floor"][0]), "name": "G"})
        await bps.save_bps_data(env.hass, two)
        env.mgr._candidates = None
        status, answer = await env.post("preflight")
        assert "Pick the floor first." in answer["problems"], answer
        assert not any("another map or floor is picked now" in p for p in answer["problems"])
        status, answer = await env.post("start")
        assert status == 400 and answer["error"].startswith("Not starting: Pick the floor first."), answer
        await bps.save_bps_data(env.hass, layout)
        await _robot_on(env, "unavailable")                       # two maps, none known
        status, answer = await env.post("preflight")
        assert "Pick the robot's map first." in answer["problems"], answer
        assert not any("another map or floor is picked now" in p for p in answer["problems"])
    asyncio.run(main())


def test_the_places_switched_off_and_earlier_stops_go_by_bps_floor_names(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        assert (await env.post("plan", per_room=1))[0] == 200
        plan = env.mgr.data["plan"]
        target = plan["targets"][0]
        env.mgr.data["off_places"] = [{"floor": " f ", "px": list(target["px"])}]
        body = (await env.get())[1]
        assert body["off_places"] == [list(target["px"])]                 # 'F' and ' f ': one floor
        env.mgr._note_off_place(plan, target["label"], True)              # switched back on
        assert env.mgr.data["off_places"] == []
        env.mgr.data["off_places"] = [{"floor": "f", "px": list(target["px"])}]
        env.mgr._note_off_place(plan, target["label"], False)             # already off: not twice
        assert len(env.mgr.data["off_places"]) == 1
        env.mgr.data["runs"] = [{"id": "r1", "floor": "f", "stops": [{"valid": True, "truth_px": [1.0, 2.0]}]},
                                {"id": "r2", "floor": "G", "stops": [{"valid": True, "truth_px": [3.0, 4.0]}]}]
        assert env.mgr._earlier_stops("F") == [[1.0, 2.0]]
        assert survey._same_floor("F", " f ") and not survey._same_floor("F", "G")
        assert not survey._same_floor(None, None) and not survey._same_floor("F", None)
        # A spot left out for a place under another spelling stays out when
        # another place goes; one left out for no place left goes back on.
        scale = survey.core.layout_snapshot(survey._layout(env.hass))["floors"]["F"]["scale"]
        near, far = plan["targets"][0], plan["targets"][-1]
        assert math.hypot(near["px"][0] - far["px"][0], near["px"][1] - far["px"][1]) / scale > 1.5
        near["off_near"] = far["off_near"] = True
        env.mgr.data["off_places"] = [{"floor": "f", "px": list(near["px"])}]
        env.mgr._recheck_left_out(plan)
        assert near["off_near"] is True and far["off_near"] is False
        # A plan keeps a metre clear of a place switched off under another spelling.
        env.mgr.data["off_places"] = [{"floor": "f", "px": list(target["px"])}]
        assert (await env.post("plan", per_room=1))[0] == 200
        assert not any(t["px"] == target["px"] and t.get("enabled", True) is not False
                       and not t.get("off_near") for t in env.mgr.data["plan"]["targets"]), "kept clear"
        # And Forget lets them go, one or all, as it does the ones it shows.
        env.mgr.data["off_places"] = [{"floor": "f", "px": [10.0, 20.0]}, {"floor": " F", "px": [30.0, 40.0]},
                                      {"floor": "G", "px": [10.0, 20.0]}]
        assert (await env.post("forget_places", px=[10.0, 20.0]))[0] == 200
        assert env.mgr.data["off_places"] == [{"floor": " F", "px": [30.0, 40.0]}, {"floor": "G", "px": [10.0, 20.0]}]
        assert (await env.post("forget_places"))[0] == 200
        assert env.mgr.data["off_places"] == [{"floor": "G", "px": [10.0, 20.0]}]
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# A dock error, for runs nobody watches
# --------------------------------------------------------------------------- #
def test_an_automation_may_ignore_the_dock_error_but_not_the_robots(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        env.world.dock_error = "water_empty"          # mine, every day
        env.world.publish_states()
        # Not told to: refused, and the refusal says what an automation can do.
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", max_spots=1, dwell=60)
        why = str(err.value)
        assert "the dock reports water_empty" in why and "give bps.start_survey ignore_dock_error" in why
        assert '"Start despite a dock error" in the Run by itself card' in why and "tick" not in why
        assert not env.mgr.active
        # The panel's own Start still points at its own box, and says where it is.
        status, res = await env.post("start", max_spots=1, dwell=60)
        assert status == 400 and 'tick "Ignore the dock error" under Drive' in res["error"]
        assert "Run by itself" not in res["error"]
        # A bad value starts nothing.
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", max_spots=1, dwell=60, ignore_dock_error="yes")
        assert "ignore_dock_error must be true or false" in str(err.value) and not env.mgr.active
        # An error on the robot itself still refuses, told to or not.
        env.world.robot_error = "main_brush_jammed"
        env.world.publish_states()
        with pytest.raises(HomeAssistantError) as err:
            await _service(env, "start_survey", max_spots=1, dwell=60, ignore_dock_error=True)
        assert "the robot reports an error: main_brush_jammed" in str(err.value)
        assert "the dock reports" not in str(err.value) and not env.mgr.active
        env.world.robot_error = "none"
        env.world.publish_states()
        # Told to: it starts, and its log says what it let go.
        await _service(env, "start_survey", max_spots=1, dwell=60, ignore_dock_error=True)
        assert env.mgr.active
        said = [e["msg"] for e in env.mgr.run["log"]]
        assert ("heads-up: the dock reports water_empty, and this run started all the same "
                "(the dock error is ignored)") in said
        env.mgr.link.request_stop()
        await env.mgr.task
        # With nothing to let go, nothing is said, whatever else Check would note.
        env.world.dock_error = "ok"
        env.world.publish_states()
        env.world.advance(5)
        preflight = survey.core.survey_preflight

        async def with_a_note(*args, **kwargs):
            found, said = await preflight(*args, **kwargs)
            return found, said + ["the cleaning sensor doesn't exist; can't check for an open cleaning job"]
        monkeypatch.setattr(survey.core, "survey_preflight", with_a_note)
        await _service(env, "start_survey", max_spots=1, dwell=60, ignore_dock_error=True)
        assert not any("dock" in e["msg"] or "cleaning sensor" in e["msg"] for e in env.mgr.run["log"])
        env.mgr.link.request_stop()
        await env.mgr.task
    asyncio.run(main())


def test_the_schedule_ignores_the_dock_error_only_with_its_switch_on(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        now = datetime.datetime.combine(datetime.date.today() - datetime.timedelta(days=1), datetime.time(12, 0))
        env.mgr.schedule_options["now"] = lambda: now
        status, _ = await env.post("schedule", enabled=True, **_window_around(now))
        assert status == 200
        env.world.dock_error = "water_empty"
        env.world.publish_states()
        # Off (the default): refused look after look, and the card says how to let it.
        for _ in range(2):
            last = await env.mgr.schedule_tick()
            assert last["run"] is None and not env.mgr.active
            assert "the dock reports water_empty" in last["why"]
            assert '"Start despite a dock error" in the Run by itself card' in last["why"]
        # A dock error isn't the only reason: the switch lets that one go, not the robot's.
        # The refusal that said to turn it on goes with it: the card stops saying so.
        status, st = await env.post("schedule", ignore_dock_error=True)
        assert status == 200 and st["schedule"]["ignore_dock_error"] is True
        assert st["schedule"]["last"] is None
        env.world.robot_error = "main_brush_jammed"
        env.world.publish_states()
        last = await env.mgr.schedule_tick()
        assert last["run"] is None and "the robot reports an error: main_brush_jammed" in last["why"]
        assert "the dock reports" not in last["why"]
        env.world.robot_error = "none"
        env.world.publish_states()
        env.world.advance(5)
        last = await env.mgr.schedule_tick()
        assert last["why"] is None and last["run"] == env.mgr.run["id"] and env.mgr.active
        assert any(e["msg"].startswith("heads-up: the dock reports water_empty") for e in env.mgr.run["log"])
        env.mgr.link.request_stop()
        await env.mgr.task
    asyncio.run(main())


def test_turning_the_switch_on_forgets_only_a_dock_refusal(tmp_path, monkeypatch):
    # Only the refusal the switch answers goes: any other reason stays on the
    # card, and so does a last start or a stopped start (both count as the
    # turn's run), and turning the switch off forgets nothing.
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        cases = [
            ({"at": 5.0, "run": None, "why": "Not starting: the robot isn't docked."}, False),
            ({"at": 5.0, "run": "r1", "why": None}, False),
            ({"at": 5.0, "run": "r1", "why": "Not starting: the dock reports x"}, False),   # hand-edited
            ({"at": 5.0, "run": None, "stopped": True, "why": "Not starting: the dock reports x"}, False),
            ({"at": 5.0, "run": None, "why": "Not starting: the dock reports water_empty (sort it out)"}, True),
        ]
        for last, forgotten in cases:
            env.mgr.data["schedule"] = _sched()
            env.mgr.data["schedule_last"] = dict(last)
            assert (await env.post("schedule", ignore_dock_error=True))[0] == 200
            assert env.mgr.data["schedule_last"] == (None if forgotten else last)
        env.mgr.data["schedule_last"] = dict(cases[-1][0])
        assert (await env.post("schedule", ignore_dock_error=False))[0] == 200
        assert env.mgr.data["schedule_last"] == cases[-1][0]
        # Already on, another edit: kept.
        env.mgr.data["schedule"] = dict(_sched(), ignore_dock_error=True)
        assert (await env.post("schedule", every_days=3))[0] == 200
        assert env.mgr.data["schedule_last"] == cases[-1][0]
    asyncio.run(main())


def test_the_panel_wires_the_schedules_dock_switch():
    html = (Path(bps.__file__).parent / "frontend" / "index.html").read_text(encoding="utf-8")
    script = (Path(bps.__file__).parent / "frontend" / "script.js").read_text(encoding="utf-8")
    assert re.search(r'<input type="checkbox" id="surveySchedIgnoreDock">\s*<span class="bps-slider"></span>\s*'
                     r'<span>Start despite a dock error</span>', html)
    assert "document.getElementById('surveySchedIgnoreDock')" in script
    assert re.search(r'surveySchedIgnoreDock\.addEventListener\("change", \(\) => \{\s*surveyScheduleSend\('
                     r'\{ action: "schedule", ignore_dock_error: surveySchedIgnoreDock\.checked \}\);', script)


def test_the_schedules_switch_counts_as_a_schedule_edit(tmp_path, monkeypatch):
    # Turning the switch while a look is starting is a schedule edit like any
    # other: the start is called off rather than run on the old settings
    # (test_a_schedule_change_while_it_starts_calls_its_start_off drives that).
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.mgr.data["schedule"] = _sched()
        assert env.mgr._schedule_change({"ignore_dock_error": True})
        assert not env.mgr._schedule_change({"ignore_dock_error": False})
        assert not env.mgr._schedule_change({"ignore_dock_error": "yes"})   # refused: changes nothing
    asyncio.run(main())
