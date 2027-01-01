"""The robot survey inside BPS (custom_components/bps/survey.py).

A fake Home Assistant (state machine, entity registry, services, background
tasks, shutdown jobs) drives a simulated Roborock on a simulated clock, so a
whole two-spot survey - drive, listen, score, persist - runs in milliseconds.
The robot moves only when the run's link sleeps; BPS's tag fix follows it at
a fixed 8 px (0.1 m at 80 px/m) offset, once per simulated second.
"""
import asyncio
import copy
import dataclasses
import gc
import datetime
import json
import math
import os
import re
import types
import weakref
from pathlib import Path

import pytest

import bps
from bps import calibration as cal_mod
from bps.const import SURVEY_CAPTURE_KEY
from bps import survey
from bps import survey_core as core
from bps import links as links_mod
from conftest import make_hass
from homeassistant.helpers import entity_registry as er


VAC = "vacuum.robo"
SLUG = "duid123"
STATUS_EID = "sensor.robo_state_renamed"      # renamed by the user: not sensor.robo_status
MAP_EID = "image.robo_map_0_custom"
UPSTAIRS_EID = "image.robo_upstairs_custom"
TRACKER = "tag"
SCALE = 80.0
QUARTER = 0.25
# Robot mm (y up) -> floor-plan px (y down): px = 0.08 * (x, -y) + (-1000, 2000).
REG_TRUE = {"a": [0.08, 0.0], "b": [-1000.0, 2000.0], "flip": True}
ZONES_PX = {"Kitchen": (0, 0, 480, 320), "Salon": (480, 0, 960, 320), "Hall": (0, 320, 480, 560)}
RECEIVERS_PX = {"probe_a": (0.0, 0.0), "probe_b": (960.0, 0.0)}
DOCK = (16000.0, 19000.0)                      # px (280, 480): in the Hall
NOON = datetime.datetime(2026, 12, 20, 12, 0, 0)


@dataclasses.dataclass
class Room:
    """vacuum_map_parser's Room: what roborock_custom_map puts in `rooms`."""
    x0: float
    y0: float
    x1: float
    y1: float
    number: int
    name: str
    pos_x: float = 0.0
    pos_y: float = 0.0


def _box_mm(box):
    a = core.robot_mm_for_px(REG_TRUE, (box[0], box[1]))
    b = core.robot_mm_for_px(REG_TRUE, (box[2], box[3]))
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))


def make_rooms():
    return {16 + i: Room(*_box_mm(box), number=16 + i, name=name)
            for i, (name, box) in enumerate(ZONES_PX.items())}


def make_layout():
    return {
        "floor": [{
            "name": "F", "scale": SCALE,
            "zones": [{"entity_id": name, "zone_id": name.lower(), "poly": True,
                       "cords": [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1},
                                 {"x": x0, "y": y1}]}
                      for name, (x0, y0, x1, y1) in ZONES_PX.items()],
            "receivers": [{"entity_id": rx, "cords": {"x": x, "y": y}, "height": 2.0, "correction": 1.0}
                          for rx, (x, y) in RECEIVERS_PX.items()],
        }],
        "tracker_heights": {TRACKER: 0.1},
        "auto_calibration": True,
    }


def _zone_at(px):
    for name, (x0, y0, x1, y1) in ZONES_PX.items():
        if x0 <= px[0] <= x1 and y0 <= px[1] <= y1:
            return name
    return "unknown"


# --------------------------------------------------------------------------- #
# Fake Home Assistant
# --------------------------------------------------------------------------- #
def _entry(eid, platform, uid, disabled_by=None):
    return types.SimpleNamespace(entity_id=eid, platform=platform, unique_id=uid,
                                 disabled_by=disabled_by, name=None, original_name=None)


def registry_entries():
    return [
        _entry(VAC, "roborock", SLUG),
        _entry(STATUS_EID, "roborock", f"status_{SLUG}"),
        _entry("sensor.robo_battery", "roborock", f"battery_{SLUG}"),
        _entry("sensor.robo_vacuum_error", "roborock", f"vacuum_error_{SLUG}"),
        _entry("sensor.robo_dock_dock_error", "roborock", f"dock_error_{SLUG}"),
        _entry("binary_sensor.robo_cleaning", "roborock", f"in_cleaning_{SLUG}"),
        # no dry_status entry: that role falls back to the name guess
        _entry("select.robo_selected_map", "roborock", f"selected_map_{SLUG}"),
        _entry(MAP_EID, "roborock_custom_map", f"{SLUG}_custom_map_Map 0"),
        _entry(UPSTAIRS_EID, "roborock_custom_map", f"{SLUG}_custom_map_Upstairs"),
        _entry("image.other_map_0_custom", "roborock_custom_map", "otherslug_custom_map_Map 0"),
        _entry("vacuum.other_brand", "ecovacs", "eco1"),
        _entry("sensor.tag_distance_to_probe_a", "bermuda", "tag-a"),
        _entry("sensor.tag_distance_to_probe_b", "bermuda", "tag-b"),
        _entry("sensor.phone_distance_to_probe_a", "bermuda", "phone-a"),
        _entry("sensor.mmwave_distance_to_detection_object", "esphome", "mmw"),
    ]


class FakeEntityRegistry:
    def __init__(self, entries):
        self.entities = {e.entity_id: e for e in entries}

    def async_get(self, entity_id):
        return self.entities.get(entity_id)

    def async_get_entity_id(self, domain, platform, unique_id):
        for e in self.entities.values():
            if e.entity_id.split(".")[0] == domain and e.platform == platform \
                    and e.unique_id == unique_id:
                return e.entity_id
        return None


class FakeStates:
    def __init__(self):
        self._states = {}

    def set(self, entity_id, state, **attributes):
        self._states[entity_id] = types.SimpleNamespace(entity_id=entity_id, state=state,
                                                        attributes=attributes)

    def get(self, entity_id):
        return self._states.get(entity_id)

    def async_all(self, domain=None):
        return [s for eid, s in self._states.items() if domain is None or eid.split(".")[0] == domain]


class World:
    """The simulated house: a Roborock (the FakeRobot model of test_eval) and
    BPS's fix for the tag riding on it."""

    def __init__(self, hass, dock=DOCK, speed=300.0, depart_s=6.0, battery=90.0):
        self.hass = hass
        self.t = 0.0
        self.epoch = 1.7e9
        self.dock = tuple(dock)
        self.pos = list(dock)
        self.speed, self.depart_s, self.battery = speed, depart_s, battery
        self.status = "charging"
        self.robot_error, self.dock_error = "none", "ok"
        self.target = None
        self.sent_at = None
        self.commands = []              # (t, name, args)
        self.vacuum_state = None        # None: follows the robot; "unavailable" forces it
        self.status_override = None     # what the status sensor reads instead ("unknown")
        self.tag_live = True
        self.noise = (8.0, 0.0)         # BPS puts the tag 0.1 m east of the truth
        self.publish()

    # clock
    def now(self):
        return self.t

    def ha_now(self):
        return self.epoch + self.t

    async def pause(self, seconds):
        self.advance(seconds)
        await asyncio.sleep(0)

    def advance(self, seconds):
        # Whole quarters, rounded up: exact in floating point, and always
        # moving, so a sleep's "time left" can't get stuck at 1e-15.
        for _ in range(max(1, math.ceil(seconds / QUARTER - 1e-9))):
            self.t += QUARTER
            self._robot(QUARTER)
            if self.t == int(self.t):
                self._fix()
        self.publish_states()

    def _robot(self, step):
        if self.target is not None and self.status in ("charging", "going_to_target", "idle",
                                                        "charger_disconnected"):
            if self.t - self.sent_at >= self.depart_s:
                dx, dy = self.target[0] - self.pos[0], self.target[1] - self.pos[1]
                dist = math.hypot(dx, dy)
                if dist <= self.speed * step:
                    self.pos, self.target, self.status = list(self.target), None, "idle"
                else:
                    self.pos[0] += dx / dist * self.speed * step
                    self.pos[1] += dy / dist * self.speed * step
                    self.status = "going_to_target"
        if self.status == "returning_home" and self.t - self.sent_at >= 20:
            self.status, self.pos = "charging", list(self.dock)

    def px(self):
        return core.apply_registration(REG_TRUE, self.pos)

    def _fix(self):
        bucket = self.hass.data.setdefault("bps", {})
        if not self.tag_live:
            bucket["apitricords"] = []
            return
        tx, ty = self.px()
        cords = [tx + self.noise[0], ty + self.noise[1]]
        # A new list each time, as BPS swaps them.
        bucket["apitricords"] = [{
            "ent": TRACKER, "cords": cords, "raw": [tx + 2 * self.noise[0], ty], "zone": _zone_at(cords),
            "floor": "F", "radii": [], "floors": {"F": 1.0}, "rms_m": 0.3, "conf": 0.9,
            "updated": self.ha_now()}]

    def publish(self):
        self._fix()
        self.publish_states()

    def publish_states(self):
        st = self.hass.states
        st.set(STATUS_EID, self.status_override or self.status)
        st.set("sensor.robo_battery", str(self.battery))
        st.set("sensor.robo_vacuum_error", self.robot_error)
        st.set("sensor.robo_dock_dock_error", self.dock_error)
        st.set("binary_sensor.robo_cleaning", "off")
        st.set("binary_sensor.robo_dock_mop_drying", "off")
        vac = self.vacuum_state or ("docked" if self.status == "charging" else "cleaning")
        st.set(VAC, vac, friendly_name="Robo")
        tx, ty = self.px()
        for rx, (x, y) in RECEIVERS_PX.items():
            horizontal = math.hypot(tx - x, ty - y) / SCALE
            st.set(f"sensor.{TRACKER}_distance_to_{rx}", f"{math.hypot(horizontal, 1.9):.2f}",
                   unit_of_measurement="m")

    # robot commands
    def goto(self, mm):
        self.commands.append((self.t, "goto", tuple(mm)))
        self.target, self.sent_at = tuple(float(v) for v in mm), self.t

    def stop(self):
        self.commands.append((self.t, "stop", None))
        self.target, self.status = None, "idle"

    def go_home(self):
        self.commands.append((self.t, "go_home", None))
        self.target, self.sent_at, self.status = None, self.t, "returning_home"

    def names(self):
        return [c[1] for c in self.commands]


class FakeServices:
    """HA's service registry, just enough for Roborock and vacuum, with HA's
    rules: a response-only action needs return_response, the others refuse
    it, and an unavailable entity is skipped (silently, without a response)."""

    def __init__(self, world):
        self.world = world
        self.registered = {("roborock", "set_vacuum_goto_position"),
                           ("roborock", "get_vacuum_current_position"),
                           ("vacuum", "stop"), ("vacuum", "return_to_base")}
        self.calls = []
        self.hang = False

    def has_service(self, domain, service):
        return (domain, service) in self.registered

    def async_register(self, domain, service, service_func, schema=None):
        """BPS's own actions (bps.stop_survey): kept for the tests to call."""
        self.handlers = getattr(self, "handlers", {})
        self.handlers[(domain, service)] = service_func

    async def async_call(self, domain, service, service_data=None, blocking=False, context=None,
                         target=None, return_response=False):
        data = service_data
        self.calls.append((domain, service, dict(data), context, return_response, data))
        # HA merges the target into the dict it is given: a link reusing one
        # dict would carry this into its next call.
        data["merged_by_ha"] = True
        if self.hang:
            await asyncio.Event().wait()
        await asyncio.sleep(0)
        w = self.world
        if (domain, service) == ("roborock", "get_vacuum_current_position"):
            assert blocking and return_response, "a response-only action"
            if w.vacuum_state == "unavailable":
                raise RuntimeError("Service call requested response data but did not match any entities")
            w.commands.append((w.t, "position", None))
            return {data["entity_id"]: {"x": int(round(w.pos[0])), "y": int(round(w.pos[1]))}}
        assert not return_response, f"{domain}.{service} returns nothing"
        if w.vacuum_state == "unavailable":
            return None
        if (domain, service) == ("roborock", "set_vacuum_goto_position"):
            w.goto((data["x"], data["y"]))
        elif (domain, service) == ("vacuum", "stop"):
            w.stop()
        elif (domain, service) == ("vacuum", "return_to_base"):
            w.go_home()
        w.publish_states()
        return None


ADMIN = types.SimpleNamespace(id="admin-user", is_admin=True)
USER = types.SimpleNamespace(id="plain-user", is_admin=False)
_BAD_JSON = object()


class Req:
    """aiohttp request stand-in: app["hass"], json(), query, request["hass_user"]."""

    def __init__(self, hass, body=None, user=ADMIN, query=None):
        self.app = {"hass": hass}
        self._body = body
        self._user = user
        self.query = query or {}

    async def json(self):
        if self._body is _BAD_JSON:
            raise ValueError("bad json")
        return self._body

    def get(self, key, default=None):
        return self._user if key == "hass_user" else default


async def _yield(_seconds):
    await asyncio.sleep(0)


class Env:
    def __init__(self, tmp_path, monkeypatch, **world_kw):
        self.tmp_path = tmp_path
        hass = self.hass = make_hass(tmp_path)
        hass.data["bps_initialized"] = True
        hass.states = FakeStates()
        self.registry = FakeEntityRegistry(registry_entries())
        monkeypatch.setattr(er, "async_get", lambda h: self.registry, raising=False)
        # Daytime, whatever the clock says: the preflight refuses nights.
        monkeypatch.setattr(survey.dt_util, "now", lambda: NOON)
        self.world = World(hass, **world_kw)
        hass.services = FakeServices(self.world)
        hass.bus = types.SimpleNamespace(async_listen_once=lambda *a, **k: (lambda: None))
        hass.shutdown_jobs = []

        def add_shutdown_job(job, *args):
            hass.shutdown_jobs.append(job)
            return lambda: hass.shutdown_jobs.remove(job)
        hass.async_add_shutdown_job = add_shutdown_job

        def background(coro, name, eager_start=True):
            # Eager, as Home Assistant starts them: the task runs up to its
            # first wait inside this call.
            return asyncio.Task(coro, loop=asyncio.get_running_loop(), name=name,
                                eager_start=eager_start)
        hass.async_create_background_task = background
        hass.states.set("select.robo_selected_map", "Map 0")
        hass.states.set(MAP_EID, "2026-12-20T10:00:00", rooms=make_rooms(), friendly_name="Robo map")
        hass.states.set(UPSTAIRS_EID, "2026-12-20T10:00:00", rooms={}, friendly_name="Upstairs")
        hass.states.set("sensor.phone_distance_to_probe_a", "3.0", unit_of_measurement="m")
        hass.states.set("sensor.mmwave_distance_to_detection_object", "1.0")
        self.mgr = survey.get_survey_manager(hass)
        self.mgr.link_options = {"clock": self.world.now, "wall": self.world.ha_now,
                                 "pause": self.world.pause}
        self.mgr.recorder_options = {"wall": self.world.ha_now, "pause": _yield}

    async def setup(self):
        await bps.save_bps_data(self.hass, make_layout())

    async def post(self, action, user=ADMIN, **body):
        res = await survey.BPSSurveyAPI().post(Req(self.hass, {"action": action, **body}, user))
        return res.status, res.json_body

    async def get(self, user=ADMIN, **query):
        res = await survey.BPSSurveyAPI().get(Req(self.hass, None, user, query))
        if not hasattr(res, "json_body"):        # a file served as it is on disk
            assert res.content_type == "application/json" and isinstance(res.body, bytes)
            return res.status, json.loads(res.body)
        return res.status, res.json_body

    async def ready(self, **plan):
        """Robot and tag picked, map lined up, spots planned."""
        for action, body in (("settings", {"vacuum": VAC, "tracker": TRACKER}), ("register", {}),
                             ("plan", {"per_room": 1, **plan})):
            status, res = await self.post(action, **body)
            assert status == 200, (action, res)
        return res

    def stored(self):
        return self.hass._store_backing.get("bps_survey")


async def run_until(cond, limit=500000):
    for _ in range(limit):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError("never happened")


# --------------------------------------------------------------------------- #
# Discovery and rooms
# --------------------------------------------------------------------------- #
def test_discovery_goes_through_the_registry_and_falls_back_to_names(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    hass = env.hass
    roles = survey.robot_entities_for(hass, VAC)
    assert roles["status"] == STATUS_EID                        # renamed, found by unique id
    assert roles["battery"] == "sensor.robo_battery"
    assert roles["mop_drying"] == "binary_sensor.robo_dock_mop_drying"   # not registered: name guess
    # A vacuum the registry doesn't know: every role by name, like the CLI.
    assert survey.robot_entities_for(hass, "vacuum.ghost") == core.robot_entities("vacuum.ghost")

    vacuums = survey.discover_vacuums(hass)
    assert [v["entity_id"] for v in vacuums] == [VAC]           # not the ecovacs one
    vac = vacuums[0]
    assert vac["name"] == "Robo" and vac["status"] == "charging" and vac["battery"] == 90.0
    assert vac["entities"] == roles
    # Its own maps only (not another robot's), the select's current one selected.
    assert [(m["entity_id"], m["selected"]) for m in vac["maps"]] == [(MAP_EID, True),
                                                                       (UPSTAIRS_EID, False)]
    # Bermuda's distance sensors only: the mmWave look-alike is not a tracker.
    assert sorted({t for t, _rx in survey.bermuda_distance_sensors(hass).values()}) == ["phone", "tag"]
    assert survey.bermuda_distance_sensors(hass, "tag") == {
        "sensor.tag_distance_to_probe_a": ("tag", "probe_a"),
        "sensor.tag_distance_to_probe_b": ("tag", "probe_b")}

    # No go-to/position actions (Roborock not loaded, or too old): no candidates.
    hass.services.registered.discard(("roborock", "get_vacuum_current_position"))
    assert survey.discover_vacuums(hass) == []


def test_maps_fall_back_to_image_entities_named_after_the_vacuum(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    for eid in (MAP_EID, UPSTAIRS_EID):
        del env.registry.entities[eid]
    env.hass.states.set("image.robo_kitchen_photo", "x")      # no rooms: not a map
    maps = survey.vacuum_maps(env.hass, VAC)
    assert [m["entity_id"] for m in maps] == [MAP_EID, UPSTAIRS_EID]


def test_rooms_from_dataclass_objects_become_plain_dicts(tmp_path, monkeypatch):
    rooms = make_rooms()                                        # {int: Room}, as in-process
    as_json = {str(k): dataclasses.asdict(v) for k, v in rooms.items()}
    out = survey.normalize_rooms(rooms)
    assert set(out) == {"16", "17", "18"}
    assert out["16"] == {"x0": 12500.0, "y0": 21000.0, "x1": 18500.0, "y1": 25000.0,
                         "name": "Kitchen", "number": 16}
    assert core.robot_rooms(out) == core.robot_rooms(as_json)
    # Copies: the live objects change under us (the entity renames rooms on
    # every attribute read), the normalised rooms don't.
    rooms[16].name = "Unknown"
    rooms[16].x0 = 0.0
    assert out["16"]["name"] == "Kitchen" and out["16"]["x0"] == 12500.0
    assert survey.normalize_rooms(list(rooms.values()))["0"]["name"] == "Unknown"
    assert survey.normalize_rooms(None) == {} and survey.normalize_rooms("rooms") == {}
    odd = survey.normalize_rooms({1: types.SimpleNamespace(x0=object(), name=5)})
    assert odd["1"] == {"x0": None, "y0": None, "x1": None, "y1": None, "name": None, "number": None}

    env = Env(tmp_path, monkeypatch)
    assert survey.map_rooms(env.hass, MAP_EID) == survey.normalize_rooms(make_rooms())
    assert survey.map_rooms(env.hass, UPSTAIRS_EID) is None    # no rooms
    assert survey.map_rooms(env.hass, "image.nothing") is None


# --------------------------------------------------------------------------- #
# The endpoint: status shape, admin gating, settings
# --------------------------------------------------------------------------- #
STATUS_KEYS = {"state", "is_admin", "settings", "candidates", "registration", "pins", "aliases",
               "fit", "plan", "calibration_hold", "interrupted", "run", "runs", "robot_calibration",
               "schedule", "off_places"}


def test_status_payload_shape(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        status, body = await env.get()
        assert status == 200 and set(body) == STATUS_KEYS
        json.dumps(body, allow_nan=False)
        assert body["state"] == "idle" and body["is_admin"] is True
        # Defaults: the only vacuum, its selected map, the only floor; no tag.
        assert body["settings"] == {"vacuum": VAC, "map_entity": MAP_EID, "tracker": None, "floor": "F"}
        cand = body["candidates"]
        assert set(cand) == {"vacuums", "trackers", "floors"}
        assert set(cand["vacuums"][0]) == {"entity_id", "name", "status", "battery", "maps", "entities"}
        assert set(cand["vacuums"][0]["maps"][0]) == {"entity_id", "name", "selected"}
        assert cand["trackers"] == [{"ent": "phone", "height": None}, {"ent": "tag", "height": 0.1}]
        assert cand["floors"] == ["F"]
        assert body["registration"] is None and body["plan"] is None and body["run"] is None
        assert body["pins"] == [] and body["aliases"] == {} and body["runs"] == []
        assert body["fit"] == {"rotation_deg": None, "scale": None}
        assert body["calibration_hold"] is False and body["interrupted"] is None

        body = await env.ready()
        assert set(body) == STATUS_KEYS
        json.dumps(body, allow_nan=False)
        reg = body["registration"]
        assert reg["problems"] == [] and reg["rms_m"] < 0.01
        assert sorted(r["name"] for r in reg["rooms_px"]) == ["Hall", "Kitchen", "Salon"]
        kitchen = next(r for r in reg["rooms_px"] if r["name"] == "Kitchen")
        assert set(kitchen) == {"name", "zone", "poly", "matched"}
        assert kitchen["matched"] is True and kitchen["zone"] == "Kitchen"
        corners = [v for xy in kitchen["poly"] for v in xy]
        # Robot corners in robot order; y flips on the way to the plan.
        assert corners == pytest.approx([0, 320, 480, 320, 480, 0, 0, 0], abs=0.5)
        plan = body["plan"]
        assert plan["disabled"] == [] and len(plan["targets"]) == 3 and plan["tour_m"] > 0
        assert plan["dock_mm"] == list(DOCK)                    # read: the robot was docked
        assert plan["dock_px"] == pytest.approx([280, 480], abs=0.5)
        assert [t["label"] for t in plan["targets"]] == ["hall-1", "kitchen-1", "salon-1"]

        # Switching a spot off and on again.
        status, body = await env.post("spot", label="kitchen-1", enabled=False)
        assert status == 200 and body["plan"]["disabled"] == ["kitchen-1"]
        status, body = await env.post("spot", label="kitchen-1", enabled=True)
        assert body["plan"]["disabled"] == []
        assert (await env.post("spot", label="nowhere", enabled=False))[0] == 400
    asyncio.run(main())


def test_admin_gating(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        admin_actions = [a for a in survey.ACTIONS if a not in survey.ANYONE_ACTIONS]
        assert set(admin_actions) == {"settings", "register", "pin", "unpin", "plan", "spot",
                                      "preflight", "start", "dismiss", "delete_run",
                                      "calibrate_check", "calibrate_undo", "calibrate_enable",
                                      "schedule", "forget_places"}
        for action in admin_actions:
            for user in (USER, None):
                status, body = await env.post(action, user=user)
                # 400 with code admin_required (a plain 401/403 makes bpsFetch back off).
                assert status == 400, action
                assert body == {"error": "Only an administrator can drive the robot.",
                                "code": "admin_required"}
        # Stop and send-home are for anyone.
        status, body = await env.post("stop", user=USER)
        assert status == 200 and body["is_admin"] is False and body["state"] == "idle"
        status, body = await env.post("home", user=USER)
        assert status == 200
        assert env.hass.services.calls[-1][:2] == ("vacuum", "return_to_base")
        assert env.hass.services.calls[-1][3].user_id == "plain-user"   # their context
        status, body = await env.get(user=USER)
        assert status == 200 and body["is_admin"] is False

        # Malformed requests.
        res = await survey.BPSSurveyAPI().post(Req(env.hass, _BAD_JSON))
        assert res.status == 400
        for bad in ([], None, 5, "x"):
            assert (await survey.BPSSurveyAPI().post(Req(env.hass, bad))).status == 400
        assert (await env.post("explode"))[0] == 400
        # Views outlive an unload: then they say BPS isn't running.
        env.hass.data.pop("bps_initialized")
        assert (await env.get())[0] == 503
        assert (await env.post("stop"))[0] == 503
    asyncio.run(main())


def test_settings_are_validated_and_a_new_frame_clears_the_fit(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        for body in ({"vacuum": "vacuum.other_brand"}, {"tracker": "nobody"}, {"floor": "Attic"},
                     {"map_entity": "image.other_map_0_custom"}, {"vacuum": 5}):
            status, res = await env.post("settings", **body)
            assert status == 400, body
        await env.ready()
        assert env.mgr.data["registration"] and env.mgr.data["plan"]
        # Another tag: the fit and the plan still hold.
        status, body = await env.post("settings", tracker="phone")
        assert status == 200 and body["registration"] and body["plan"]
        # Another map: robot mm on that map are not these; it all goes.
        status, body = await env.post("settings", map_entity=UPSTAIRS_EID)
        assert status == 200 and body["settings"]["map_entity"] == UPSTAIRS_EID
        assert body["registration"] is None and body["plan"] is None and body["pins"] == []
        assert env.stored()["settings"]["tracker"] == "phone"
    asyncio.run(main())


def test_register_reports_unmatched_rooms_and_pins_refit(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.post("settings", vacuum=VAC, tracker=TRACKER)
        # Only one robot room shares a name with a zone: nothing to fit.
        env.hass.states.set(MAP_EID, "x", rooms={1: Room(*_box_mm(ZONES_PX["Kitchen"]), 1, "Kitchen"),
                                                 2: Room(*_box_mm(ZONES_PX["Salon"]), 2, "Lounge")})
        status, body = await env.post("register")
        assert status == 400 and body["matched"] == 1 and body["unmatched"] == ["Lounge"]
        assert body["rooms"] == ["Kitchen", "Lounge"] and "Salon" in body["unmatched_zones"]
        # An alias fixes it, and is kept.
        status, body = await env.post("register", aliases={"Lounge": "Salon"})
        assert status == 200 and body["aliases"] == {"Lounge": "Salon"}
        assert sorted(p["name"] for p in body["registration"]["pairs"]) == ["Kitchen", "Salon"]

        # A pin: where the (docked, standing) robot is, clicked on the map.
        status, body = await env.post("pin", px=[280, 480])
        assert status == 200, body
        assert body["pins"] == [{"mm": list(DOCK), "px": [280.0, 480.0]}]
        assert "pin 1" in [p["name"] for p in body["registration"]["pairs"]]
        assert (await env.post("pin", px=["a", 1]))[0] == 400
        env.world.status = "going_to_target"
        env.world.publish_states()
        status, body = await env.post("pin", px=[100, 100])
        assert status == 400 and "stand still" in body["error"]
        env.world.status = "charging"
        env.world.publish_states()
        assert (await env.post("unpin", index=3))[0] == 400
        status, body = await env.post("unpin", index=0)
        assert status == 200 and body["pins"] == [] and body["registration"]
    asyncio.run(main())


def test_an_unpin_that_leaves_too_little_to_fit_says_which_rooms_matched(tmp_path, monkeypatch):
    # The panel builds its alias table from a refused fit's room match, after
    # a pin or unpin as after Line up: that refusal must carry it as well.
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.post("settings", vacuum=VAC, tracker=TRACKER)
        env.hass.states.set(MAP_EID, "x", rooms={1: Room(*_box_mm(ZONES_PX["Kitchen"]), 1, "Kitchen"),
                                                 2: Room(*_box_mm(ZONES_PX["Salon"]), 2, "Lounge")})
        assert (await env.post("register"))[0] == 400
        status, body = await env.post("pin", px=[280, 480])   # one room and a pin: a fit
        assert status == 200 and body["registration"], body
        status, body = await env.post("unpin", index=0)
        assert status == 400 and body["matched"] == 1 and body["unmatched"] == ["Lounge"], body
        assert body["rooms"] == ["Kitchen", "Lounge"] and "Salon" in body["unmatched_zones"]
        status, body = await env.get()
        assert body["registration"] is None and body["pins"] == []
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# Holding the line-up's rotation and scale
# --------------------------------------------------------------------------- #
NO_HOLDS = {"rotation_deg": None, "scale": None}


def test_register_holds_a_number_keeps_what_is_absent_and_null_lets_go(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        assert env.mgr.data["fit"] == NO_HOLDS and env.stored()["fit"] == NO_HOLDS
        reg = env.mgr.data["registration"]
        assert reg["rotation_set"] is False and reg["scale_set"] is False
        assert reg["rotation_deg"] == pytest.approx(0.0, abs=1e-9)

        # A number holds it; the rest is fitted around it.
        status, body = await env.post("register", rotation_deg=3)
        assert status == 200, body
        body = panel_status(body, "idle")
        assert body["fit"] == {"rotation_deg": 3.0, "scale": None}
        assert env.stored()["fit"] == {"rotation_deg": 3.0, "scale": None}
        reg = body["registration"]
        assert reg["rotation_set"] is True and reg["scale_set"] is False
        assert reg["rotation_deg"] == pytest.approx(3.0, abs=1e-9)
        assert reg["fit_free"]["rotation_deg"] == pytest.approx(0.0, abs=1e-6)
        assert reg["fit_free"]["rms_m"] < 1e-6 < reg["rms_m"]
        assert body["plan"] is None, "spots planned through the old fit go with it"

        # Absent keeps what is held; a scale joins it.
        status, body = await env.post("register", scale=1.02)
        assert status == 200 and body["fit"] == {"rotation_deg": 3.0, "scale": 1.02}
        reg = body["registration"]
        assert reg["scale_ratio"] == pytest.approx(1.02) and reg["rotation_deg"] == pytest.approx(3.0)
        assert reg["rotation_set"] is True and reg["scale_set"] is True and reg["fixed_scale"] is True
        status, body = await env.post("register")
        assert status == 200 and body["fit"] == {"rotation_deg": 3.0, "scale": 1.02}
        assert body["registration"]["rotation_deg"] == pytest.approx(3.0)

        # null lets the rooms decide again.
        status, body = await env.post("register", rotation_deg=None)
        assert status == 200 and body["fit"] == {"rotation_deg": None, "scale": 1.02}
        assert body["registration"]["rotation_set"] is False
        assert body["registration"]["rotation_deg"] == pytest.approx(0.0, abs=1e-6)
        # Degrees come back as the panel shows them: 363 is 3.
        status, body = await env.post("register", rotation_deg=363, scale=None)
        assert status == 200 and body["fit"] == {"rotation_deg": 3.0, "scale": None}
        assert env.stored()["fit"] == {"rotation_deg": 3.0, "scale": None}
    asyncio.run(main())


def test_the_older_fix_scale_flag_maps_onto_the_scale_hold(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()

        async def register(**body):
            status, res = await env.post("register", **body)
            assert status == 200, (body, res)
            return res["fit"]["scale"]
        assert await register(fix_scale=True) == 1.0
        assert env.mgr.data["registration"]["scale_set"] is True
        assert await register(fix_scale=False) is None
        # Off lets go of the floor's own scale only, not a ratio someone typed.
        assert await register(scale=1.02) == 1.02
        assert await register(fix_scale=False) == 1.02
        assert await register(fix_scale=True) == 1.0
        # "scale" wins whenever it is there.
        assert await register(fix_scale=True, scale=None) is None
        assert await register(fix_scale=False, scale=1.03) == 1.03
        assert await register(fix_scale=None) == 1.03
        for bad in ({"fix_scale": "yes"}, {"fix_scale": "yes", "scale": 1.0}):
            status, res = await env.post("register", **bad)
            assert status == 400 and "fix_scale" in res["error"], bad
            assert env.mgr.data["fit"]["scale"] == 1.03
    asyncio.run(main())


def test_an_invalid_hold_is_refused_and_nothing_is_kept(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        assert (await env.post("register", rotation_deg=2, scale=1.01))[0] == 200
        held = {"rotation_deg": 2.0, "scale": 1.01}
        before, saves = copy.deepcopy(env.stored()), len(env.hass._store_saves)
        for body, message in (
                ({"rotation_deg": "5"}, "must be a number"),
                ({"rotation_deg": True}, "must be a number"),
                ({"rotation_deg": [1]}, "must be a number"),
                ({"rotation_deg": float("nan")}, "finite"),
                ({"rotation_deg": float("inf")}, "finite"),
                ({"rotation_deg": 10 ** 400}, "finite"),
                ({"scale": 0.4}, "between 0.5 and 2"),
                ({"scale": 2.5}, "between 0.5 and 2"),
                ({"scale": float("nan")}, "between 0.5 and 2"),
                ({"scale": False}, "must be a number"),
                ({"scale": "1"}, "must be a number"),
                # One bad field refuses the lot: the good ones aren't kept either.
                ({"rotation_deg": 1, "scale": 9, "aliases": {"Lounge": "Salon"}}, "between"),
                ({"rotation_deg": 1, "aliases": 5}, "aliases")):
            status, res = await env.post("register", **body)
            assert status == 400 and message in res["error"], (body, res)
            assert env.mgr.data["fit"] == held and env.mgr.data["aliases"] == {}, body
        assert env.stored() == before and len(env.hass._store_saves) == saves
    asyncio.run(main())


def test_holds_are_kept_when_the_fit_then_fails(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.post("settings", vacuum=VAC, tracker=TRACKER)
        # Too few rooms match: refused, but the hold is the user's input.
        env.hass.states.set(MAP_EID, "x", rooms={1: Room(*_box_mm(ZONES_PX["Kitchen"]), 1, "Kitchen"),
                                                 2: Room(*_box_mm(ZONES_PX["Salon"]), 2, "Lounge")})
        status, body = await env.post("register", rotation_deg=2, aliases={"Nope": "Hall"})
        assert status == 400 and body["matched"] == 1, body
        assert env.stored()["fit"] == {"rotation_deg": 2.0, "scale": None}
        assert env.stored()["aliases"] == {"Nope": "Hall"}
        # A rotation the rooms can't take: the error says what they say.
        env.hass.states.set(MAP_EID, "x", rooms=make_rooms())
        status, body = await env.post("register", rotation_deg=180)
        assert status == 400, body
        assert body["error"] == ("the rotation you set turns the map the wrong way round: "
                                 "the rooms say about 0.0 deg")
        assert env.stored()["fit"] == {"rotation_deg": 180.0, "scale": None}
        assert env.mgr.data["registration"] is None
        status, body = await env.get()
        assert panel_status(body, "idle")["fit"] == {"rotation_deg": 180.0, "scale": None}
        # Letting go of it fits.
        status, body = await env.post("register", rotation_deg=None)
        assert status == 200 and body["registration"]["problems"] == [], body
    asyncio.run(main())


def test_a_hold_the_rooms_cannot_take_drops_the_fit_and_its_plan(tmp_path, monkeypatch):
    # The hold is kept (it is the user's input); the fit made without it is
    # not, nor the plan made through that: Plan and Start wait for a fit that
    # holds what the status says is held.
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        assert env.mgr.data["registration"] and env.mgr.data["plan"]
        status, body = await env.post("register", rotation_deg=180)
        assert status == 400 and "wrong way round" in body["error"], body
        assert body["fit_dropped"] is True
        assert env.stored()["fit"] == {"rotation_deg": 180.0, "scale": None}
        assert env.stored()["registration"] is None and env.stored()["plan"] is None
        status, body = await env.get()
        assert body["registration"] is None and body["plan"] is None
        status, body = await env.post("plan", per_room=1)
        assert status == 400 and "Line the robot's map up" in body["error"], body
        status, body = await env.post("preflight")
        assert status == 200 and body["ok"] is False
        assert any("Line the robot's map up" in p for p in body["problems"]), body
        status, body = await env.post("start")
        assert status == 400 and "Line the robot's map up" in body["error"], body

        # A pin whose refit can't take the held rotation: the pin stays, the
        # fit without it goes.
        status, body = await env.post("register", rotation_deg=80)
        assert status == 200 and body["registration"]["rotation_set"] is True, body
        status, body = await env.post("pin", px=[960, 0])
        assert status == 400 and "wrong way round" in body["error"], body
        assert body["fit_dropped"] is True
        assert env.stored()["pins"] == [{"mm": list(DOCK), "px": [960.0, 0.0]}]
        assert env.stored()["registration"] is None
        assert (await env.post("plan", per_room=1))[0] == 400
    asyncio.run(main())


def test_a_changed_hold_that_cannot_be_fitted_just_now_drops_the_fit(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        assert (await env.post("register", rotation_deg=1))[0] == 200
        assert (await env.post("plan", per_room=1))[0] == 200
        reg = env.mgr.data["registration"]
        env.hass.states.set(MAP_EID, "x", rooms={})   # the robot's map has no rooms just now
        # The same holds again: the fit in use still holds them, and stays.
        status, body = await env.post("register", rotation_deg=1)
        assert status == 400 and "has no rooms" in body["error"] and "fit_dropped" not in body
        assert env.mgr.data["registration"] is reg and env.mgr.data["plan"]
        # Another hold: the fit in use doesn't hold it, so it goes.
        status, body = await env.post("register", rotation_deg=2)
        assert status == 400 and "has no rooms" in body["error"] and body["fit_dropped"] is True
        assert env.stored()["fit"] == {"rotation_deg": 2.0, "scale": None}
        assert env.stored()["registration"] is None and env.stored()["plan"] is None
        # A pin the refit can't take in: the fit without it goes as well.
        env.hass.states.set(MAP_EID, "x", rooms=make_rooms())
        assert (await env.post("register"))[0] == 200
        env.hass.states.set(MAP_EID, "x", rooms={})
        status, body = await env.post("pin", px=[280, 480])
        assert status == 400 and body["fit_dropped"] is True, body
        assert env.stored()["pins"] and env.stored()["registration"] is None
    asyncio.run(main())


def test_a_pin_refits_with_the_holds(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.post("settings", vacuum=VAC, tracker=TRACKER)
        assert (await env.post("register", rotation_deg=2, scale=1.01))[0] == 200
        for action, body in (("pin", {"px": [280, 480]}), ("unpin", {"index": 0})):
            status, res = await env.post(action, **body)
            assert status == 200, res
            reg = res["registration"]
            assert ("pin 1" in [p["name"] for p in reg["pairs"]]) == (action == "pin")
            assert res["fit"] == {"rotation_deg": 2.0, "scale": 1.01}
            assert reg["rotation_set"] is True and reg["scale_set"] is True, action
            assert reg["rotation_deg"] == pytest.approx(2.0) and reg["scale_ratio"] == pytest.approx(1.01)
    asyncio.run(main())


def test_another_map_or_floor_lets_go_of_the_holds(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        layout = make_layout()
        layout["floor"].append({**copy.deepcopy(layout["floor"][0]), "name": "G"})
        await bps.save_bps_data(env.hass, layout)
        await env.post("settings", vacuum=VAC, tracker=TRACKER, floor="F")
        holds = {"rotation_deg": 2.0, "scale": 1.01}
        for change in ({"floor": "G"}, {"map_entity": UPSTAIRS_EID}):
            await env.post("settings", floor="F", map_entity=MAP_EID)
            status, body = await env.post("register", rotation_deg=2, scale=1.01)
            assert status == 200 and body["fit"] == holds, body
            # Another tag keeps them: the frame is the same.
            status, body = await env.post("settings", tracker="phone")
            assert status == 200 and body["fit"] == holds
            status, body = await env.post("settings", **change)
            assert status == 200 and body["fit"] == NO_HOLDS, change
            assert body["registration"] is None and env.stored()["fit"] == NO_HOLDS
    asyncio.run(main())


def test_a_robot_that_switches_maps_by_itself_leaves_the_old_maps_line_up_behind(
        tmp_path, monkeypatch):
    # No map saved: the survey follows the robot's selected one. When the
    # robot switches by itself, no settings change says so; the pins (Map 0's
    # mm), the holds and the fit made from them must not carry over anyway.
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        env.hass.states.set(UPSTAIRS_EID, "x", rooms=make_rooms(), friendly_name="Upstairs")
        await env.ready()
        assert (await env.post("pin", px=[280, 480]))[0] == 200
        holds = {"rotation_deg": 2.0, "scale": 1.01}
        status, body = await env.post("register", **holds)
        assert status == 200 and body["fit"] == holds and body["pins"]
        assert env.stored()["settings"]["map_entity"] is None

        async def robot_on(map_name):
            env.hass.states.set("select.robo_selected_map", map_name)
            env.mgr._candidates = None
            return (await env.get())[1]
        # Shown gone at once, and nothing used from it; kept until a set-up
        # action on the other map, so the robot switching back brings it back.
        body = await robot_on("Upstairs")
        assert body["settings"]["map_entity"] == UPSTAIRS_EID
        assert (body["fit"], body["pins"], body["registration"], body["plan"]) == (NO_HOLDS, [], None, None)
        assert env.stored()["fit"] == holds and env.stored()["pins"]
        body = await robot_on("unavailable")         # no map known just now: no move
        assert body["settings"]["map_entity"] is None and body["fit"] == holds and body["registration"]
        body = await robot_on("Something unknown")   # one BPS has no image of: another map
        assert body["settings"]["map_entity"] is None and body["fit"] == NO_HOLDS
        assert body["registration"] is None and env.stored()["fit"] == holds
        body = await robot_on("Map 0")
        assert body["fit"] == holds and body["pins"] and body["registration"]["map_entity"] == MAP_EID

        await robot_on("Upstairs")
        # A pick that makes no line-up for another pair (another tag) keeps it.
        status, body = await env.post("settings", tracker="phone")
        assert status == 200 and body["fit"] == NO_HOLDS and body["pins"] == [], body
        assert body["registration"] is None and body["plan"] is None
        assert env.stored()["fit"] == holds and env.stored()["pins"] and env.stored()["registration"]
        # A Line up there lets go of it for good, and fits Upstairs alone,
        # with nothing of Map 0's.
        status, body = await env.post("register")
        reg = body["registration"]
        assert status == 200 and reg["map_entity"] == UPSTAIRS_EID, body
        assert (reg["rotation_set"], reg["scale_set"]) == (False, False)
        assert all(p.get("room") for p in reg["pairs"]), "no pin from Map 0"
        # Back on Map 0, Map 0's line-up is gone for good.
        body = await robot_on("Map 0")
        assert body["registration"] is None and body["pins"] == [] and body["fit"] == NO_HOLDS
    asyncio.run(main())


def test_old_stores_load_without_holds(tmp_path, monkeypatch):
    norm = survey._normalize_state
    assert norm({})["fit"] == NO_HOLDS and norm(None)["fit"] == NO_HOLDS
    assert norm({"registration": {"fixed_scale": False}})["fit"] == NO_HOLDS
    # Before the holds, "Keep the floor's scale" lived on the fit: kept on.
    assert norm({"registration": {"fixed_scale": True}})["fit"] == {"rotation_deg": None, "scale": 1.0}
    # A stored hold is checked like a typed one; one that isn't one lets go.
    assert norm({"fit": {"rotation_deg": 370, "scale": 7}})["fit"] == {"rotation_deg": 10.0,
                                                                       "scale": None}
    assert norm({"fit": {"rotation_deg": True, "scale": 1.1}, "registration": {"fixed_scale": True}}
                )["fit"] == {"rotation_deg": None, "scale": 1.1}
    assert norm({"fit": "x"})["fit"] == NO_HOLDS
    # The pair the line-up is for: a store from before it has the fit's own.
    assert norm({})["fit_for"] is None and norm({"fit_for": "x"})["fit_for"] is None
    assert norm({"registration": {"map_entity": MAP_EID, "floor": "F"}})["fit_for"] == {
        "vacuum": None, "map_entity": MAP_EID, "floor": "F"}
    assert norm({"fit_for": {"vacuum": 5, "map_entity": MAP_EID, "floor": ""},
                 "registration": {"map_entity": "image.other", "floor": "G"}})["fit_for"] == {
        "vacuum": None, "map_entity": MAP_EID, "floor": None}

    async def main():
        # A fit saved before the holds still reads as the panel expects.
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.mgr.data["registration"]
        for key in ("rotation_set", "scale_set", "fit_free"):
            del reg[key]
        reg["fixed_scale"] = True
        body = panel_status((await env.get())[1], "idle")
        reg = body["registration"]
        assert (reg["rotation_set"], reg["scale_set"], reg["fit_free"]) == (False, True, None)
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# Start refusals
# --------------------------------------------------------------------------- #
def test_start_refusals(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.post("settings", vacuum=VAC, tracker=TRACKER)
        await env.post("register")

        async def refused(fragment, **body):
            status, res = await env.post("start", **body)
            assert status == 400, res
            assert any(fragment in p for p in res["problems"]), res
            return res

        await refused("Plan the spots first.")
        await env.post("plan", per_room=1)

        plan = env.mgr.data["plan"]
        good = plan["registration"]
        plan["registration"] = "0" * 12
        await refused("the plan was made with another registration")
        plan["registration"] = good

        env.world.tag_live = False
        env.world.advance(1)
        await refused("BPS has no position for 'tag'")
        env.world.tag_live = True
        env.world.advance(1)

        env.world.status = "idle"
        env.world.publish_states()
        await refused("the robot must start on its dock")
        env.world.status = "charging"
        env.world.publish_states()

        # Preflight says the same things without starting anything.
        status, res = await env.post("preflight")
        assert status == 200 and res["ok"] is True and res["problems"] == []
        assert any("3 spot(s), about" in n for n in res["notes"])

        # Docked, but a metre from where the plan has the dock.
        env.world.pos[0] += 1000.0
        res = await refused("the dock isn't where the plan has it")
        assert res["error"].startswith("Not starting:")
        env.world.pos[0] -= 1000.0

        status, res = await env.post("start", dwell=30)
        assert status == 400 and "dwell" in res["error"]
        assert (await env.post("start", max_spots=0))[0] == 400
        assert (await env.post("start", allow_night="yes"))[0] == 400

        # None of it started anything.
        assert env.mgr.task is None
        assert cal_mod.calibration_hold(env.hass) is None
        assert env.stored()["active_run"] is None and env.stored()["runs"] == []
        assert "goto" not in env.world.names()
    asyncio.run(main())


def test_a_line_up_that_fails_its_own_checks_plans_and_drives_nothing(tmp_path, monkeypatch):
    # The CLI won't write such a fit without --force; the panel keeps it on
    # show, but nothing is planned or driven from it.
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.mgr.data["registration"]
        reg["problems"] = ["a MIRRORED fit matches far better: is the floor plan image flipped?"]

        status, res = await env.post("start")
        assert status == 400, res
        assert any("doesn't hold up" in p and "MIRRORED" in p for p in res["problems"]), res
        status, res = await env.post("preflight")
        assert status == 200 and res["ok"] is False, res

        status, res = await env.post("plan", per_room=1)
        assert status == 400, res
        assert "doesn't hold up" in res["error"] and res["problems"] == reg["problems"], res
        assert env.mgr.data["plan"] is not None, "a refused plan leaves the old one alone"
        assert env.mgr.task is None and "goto" not in env.world.names()

        reg["problems"] = []
        assert (await env.post("plan", per_room=1))[0] == 200
    asyncio.run(main())


def test_spot_selection_for_a_run(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    plan = {"targets": [{"label": label, "mm": [i, i]} for i, label in enumerate("abcd")]}
    env.mgr.data["disabled_spots"] = ["b"]
    assert [t["label"] for t in env.mgr._targets(plan, None, False)] == ["a", "c", "d"]
    assert [t["label"] for t in env.mgr._targets(plan, 2, False)] == ["a", "c"]
    revisit = env.mgr._targets(plan, 2, True)
    assert [t["label"] for t in revisit] == ["a", "c", "a-again"] and revisit[2]["mm"] == [0, 0]


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #
def _bermuda(eid, uid, original_name=None, disabled_by=None):
    return types.SimpleNamespace(entity_id=eid, platform="bermuda", unique_id=uid,
                                 disabled_by=disabled_by, name=None, original_name=original_name)


def test_check_and_start_say_which_receivers_bps_cant_hear_the_tag_through(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        status, res = await env.post("preflight", tracker=TRACKER)
        assert status == 200 and res["warnings"] == []      # every receiver linked
        reg = env.registry.entities
        # probe_a: the tag's sensor is disabled. probe_b: the tag's sensor
        # kept the scanner's old name (same scanner as the phone's, by its
        # unique id), while the phone's carries the new one.
        reg["sensor.tag_distance_to_probe_a"] = _bermuda(
            "sensor.tag_distance_to_probe_a", "tagdev_aa:bb:cc:00:00:01_range", "Distance to probe a",
            disabled_by=types.SimpleNamespace(value="integration"))
        del reg["sensor.tag_distance_to_probe_b"]
        reg["sensor.tag_distance_to_old_b"] = _bermuda(
            "sensor.tag_distance_to_old_b", "tagdev_aa:bb:cc:00:00:02_range", "Distance to probe b")
        reg["sensor.phone_distance_to_probe_b"] = _bermuda(
            "sensor.phone_distance_to_probe_b", "phonedev_AA:BB:CC:00:00:02_range", "Distance to probe b")
        status, res = await env.post("preflight", tracker=TRACKER)
        assert status == 200 and res["ok"] is True          # a heads-up, not a refusal
        conforms(wire(res), {"ok": "bool", "problems": ["str"], "warnings": ["str"],
                             "notes": ["str"]})
        warnings = res["warnings"]
        assert len(warnings) == 2, warnings
        assert warnings[0].startswith("probe_a: BPS reads sensor.tag_distance_to_probe_a, which is "
                                      "disabled (integration)")
        assert warnings[1].startswith("probe_b: BPS reads sensor.tag_distance_to_probe_b") \
            and "sensor.tag_distance_to_old_b" in warnings[1] and "Rename" in warnings[1]
        assert "aa:bb" not in json.dumps(res).lower()        # never a scanner address

        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        said = [line["msg"] for line in body["run"]["log"]]
        assert any(m.startswith("heads-up: BPS can't hear the tag through 2 receiver(s)")
                   and "probe_a, probe_b" in m for m in said), said
        await env.mgr.task
        summary = env.stored()["runs"][0]
        assert summary["unlinked"] == ["probe_a", "probe_b"] and summary["misread"] == []
        raw = await env.mgr.async_read_raw(summary["id"])
        assert raw["header"]["unlinked"] == [
            {"receiver": "probe_a", "kind": "disabled", "sensor": "sensor.tag_distance_to_probe_a",
             "live": False},
            {"receiver": "probe_b", "kind": "renamed", "sensor": "sensor.tag_distance_to_old_b",
             "live": False}]
        status, st = await env.get()
        assert status == 200 and st["runs"][0]["id"] == summary["id"]
    asyncio.run(main())


def test_a_refused_start_still_lists_the_receivers(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        del env.registry.entities["sensor.tag_distance_to_probe_b"]
        env.world.status = "idle"                   # off its dock: refused
        env.world.publish_states()
        status, res = await env.post("start", max_spots=1, dwell=60)
        assert status == 400 and res["problems"]
        assert [w.split(":")[0] for w in res["warnings"]] == ["probe_b"]
    asyncio.run(main())


@pytest.mark.parametrize("phone_linked", [True, False])
def test_check_lists_a_receiver_the_trackers_disagree_on_as_a_note(tmp_path, monkeypatch,
                                                                    phone_linked):
    """The README's story, the survey's tag the newer tracker: its probe_b
    sensor is board B's, the probe called probe b now; the phone's is board
    A's, called garage now. BPS reads the tag at probe_b: never "can't hear",
    a hedged note, whether the loop reads the phone through B too (Bermuda's
    names say so, and they can be frozen) or can't (its sensor for B is
    disabled)."""
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        reg["sensor.tag_distance_to_probe_b"] = _bermuda(
            "sensor.tag_distance_to_probe_b", "tagdev_aa:bb:cc:00:00:02_range", "Distance to probe b")
        reg["sensor.tag_distance_to_garage"] = _bermuda(
            "sensor.tag_distance_to_garage", "tagdev_aa:bb:cc:00:00:09_range", "Distance to garage")
        reg["sensor.phone_distance_to_probe_b"] = _bermuda(
            "sensor.phone_distance_to_probe_b", "phonedev_aa:bb:cc:00:00:09_range", "Distance to garage")
        reg["sensor.phone_distance_to_esp32_b"] = _bermuda(
            "sensor.phone_distance_to_esp32_b", "phonedev_aa:bb:cc:00:00:02_range", "Distance to probe b",
            disabled_by=None if phone_linked else "user")
        live = ["sensor.tag_distance_to_garage", "sensor.phone_distance_to_probe_b"]
        if phone_linked:
            live.append("sensor.phone_distance_to_esp32_b")
        for e in live:
            env.hass.states.set(e, "4.0", unit_of_measurement="m")
        status, res = await env.post("preflight", tracker=TRACKER)
        assert status == 200 and res["ok"] and res["warnings"] == [], res
        [note] = [n for n in res["notes"] if n.startswith("probe_b:")]
        assert "is the right one" in note and "Receiver linking" in note
        assert env.hass.data["bps"]["identity_links"] == (
            {"phone": {"probe_b": "sensor.phone_distance_to_esp32_b"}} if phone_linked else {})
        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        await env.mgr.task
        summary = env.stored()["runs"][0]
        assert summary["unlinked"] == [] and summary["misread"] == []
    asyncio.run(main())


def test_check_weighs_names_against_every_floors_receivers(tmp_path, monkeypatch):
    """The Check reads the scaled floors' receivers, and weighs the probes'
    names against every floor's, as the tracking loop does."""
    snap = {"floors": {"a": {"scale": 0.05, "receivers": {"x": {}}},
                       "b": {"scale": None, "receivers": {"y": {}}}}}
    assert survey.placed_receivers(snap) == ["x"]
    assert survey.every_placed_receiver(snap) == ["x", "y"]

    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        seen = []
        real = survey.core.receiver_links

        def spy(tracker, receivers, sensors, also_placed=()):
            seen.append((list(receivers), list(also_placed)))
            return real(tracker, receivers, sensors, also_placed=also_placed)
        monkeypatch.setattr(survey.core, "receiver_links", spy)
        status, res = await env.post("preflight", tracker=TRACKER)
        assert status == 200 and seen, res
        receivers, also = seen[-1]
        assert receivers and set(receivers) <= set(also)
    asyncio.run(main())


def test_a_renamed_probe_counts_and_the_run_reads_its_old_name_sensor(tmp_path, monkeypatch):
    """probe_b was renamed after the tag's sensors were made: BPS reads the
    tag's old-name sensor for it (links.py), so Check says so as a note, not a
    warning, and the run records it and samples that sensor as probe_b."""
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        del reg["sensor.tag_distance_to_probe_b"]
        reg["sensor.tag_distance_to_old_b"] = _bermuda(
            "sensor.tag_distance_to_old_b", "tagdev_aa:bb:cc:00:00:02_range", "Distance to old b")
        reg["sensor.phone_distance_to_probe_b"] = _bermuda(
            "sensor.phone_distance_to_probe_b", "phonedev_AA:BB:CC:00:00:02_range", "Distance to probe b")
        env.hass.states.set("sensor.tag_distance_to_old_b", "2.0", unit_of_measurement="m")
        env.hass.states.set("sensor.phone_distance_to_probe_b", "4.0", unit_of_measurement="m")
        status, res = await env.post("preflight", tracker=TRACKER)
        assert status == 200 and res["ok"] is True
        assert res["warnings"] == [], res["warnings"]
        [note] = [n for n in res["notes"] if n.startswith("probe_b:")]
        assert "sensor.tag_distance_to_old_b" in note \
            and f"sensor.{TRACKER}_distance_to_probe_b" in note, note
        # Compared as Home Assistant slugs the names (the stub's slugify
        # keeps them as they are).
        slugs = {e["entity_id"]: e["label_slug"] for e in survey.bermuda_distance_entries(env.hass)}
        assert slugs["sensor.tag_distance_to_old_b"] == "old b"
        assert "aa:bb" not in json.dumps(res).lower()        # never a scanner address
        # The tracking loop has the same link from now on.
        assert env.hass.data["bps"]["identity_links"][TRACKER] == {
            "probe_b": "sensor.tag_distance_to_old_b"}

        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        assert env.mgr.run["recorder"].sensor_ids.get("sensor.tag_distance_to_old_b") == "probe_b"
        await env.mgr.task
        summary = env.stored()["runs"][0]
        assert summary["unlinked"] == [] and summary["misread"] == []
        raw = await env.mgr.async_read_raw(summary["id"])
        assert raw["header"]["relinked"] == {"probe_b": "sensor.tag_distance_to_old_b"}
        assert raw["header"]["unlinked"] == []
        assert "aa:bb" not in json.dumps(raw).lower()
    asyncio.run(main())


def test_a_replaced_board_counts_and_the_note_says_how_to_tidy_up(tmp_path, monkeypatch):
    """probe_b got a new board: the tag's probe_b sensor is the old board's,
    still answering under another name now, and probe_b_2 is the new one's.
    BPS reads probe_b_2; the run samples it as probe_b and never the old
    board's; the note says the old sensor has to go before the rename. Only
    the run's tracker's links count (the phone's are its own)."""
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        reg["sensor.tag_distance_to_probe_b"] = _bermuda(
            "sensor.tag_distance_to_probe_b", "tagdev_aa:bb:cc:00:00:09_range", "Distance to spare")
        reg["sensor.tag_distance_to_probe_b_2"] = _bermuda(
            "sensor.tag_distance_to_probe_b_2", "tagdev_aa:bb:cc:00:00:02_range", "Distance to probe b")
        reg["sensor.phone_distance_to_probe_b"] = _bermuda(
            "sensor.phone_distance_to_probe_b", "phonedev_aa:bb:cc:00:00:02_range", "Distance to probe b")
        env.hass.states.set("sensor.tag_distance_to_probe_b", "7.0", unit_of_measurement="m")
        env.hass.states.set("sensor.tag_distance_to_probe_b_2", "2.0", unit_of_measurement="m")
        env.hass.states.set("sensor.phone_distance_to_probe_b", "4.0", unit_of_measurement="m")
        real = links_mod.compute_identity_links

        def with_the_phones(layout, sensors):
            return {**real(layout, sensors), "phone": {"probe_a": "sensor.phone_distance_to_x"}}
        monkeypatch.setattr(links_mod, "compute_identity_links", with_the_phones)
        status, res = await env.post("preflight", tracker=TRACKER)
        assert status == 200 and res["ok"] is True and res["warnings"] == [], res
        [note] = [n for n in res["notes"] if n.startswith("probe_b:")]
        assert f"delete or rename sensor.{TRACKER}_distance_to_probe_b in Settings > Entities " \
            f"first, then rename sensor.{TRACKER}_distance_to_probe_b_2" in note, note
        assert "is a newer board under the same name" in note, note
        assert not [n for n in res["notes"] if n.startswith("probe_a:")]

        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        sensor_ids = env.mgr.run["recorder"].sensor_ids
        assert sensor_ids.get(f"sensor.{TRACKER}_distance_to_probe_b_2") == "probe_b"
        assert f"sensor.{TRACKER}_distance_to_probe_b" not in sensor_ids
        await env.mgr.task
        raw = await env.mgr.async_read_raw(env.stored()["runs"][0]["id"])
        assert raw["header"]["relinked"] == {"probe_b": f"sensor.{TRACKER}_distance_to_probe_b_2"}
        assert "aa:bb" not in json.dumps(raw).lower()
    asyncio.run(main())


async def _warnings(env):
    status, res = await env.post("preflight", tracker=TRACKER)
    assert status == 200 and res["ok"] is True, res
    return res["warnings"]


def test_an_old_name_sensor_is_found_without_a_scanner_to_match(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        del reg["sensor.tag_distance_to_probe_b"]
        # Disabled, so no state: only the registry's own name says which scanner.
        reg["sensor.tag_distance_to_old_b"] = _bermuda(
            "sensor.tag_distance_to_old_b", "tagdev_k2_range", "Distance to probe b",
            disabled_by=types.SimpleNamespace(value="user"))
        [w] = await _warnings(env)
        assert w.startswith("probe_b:") and "sensor.tag_distance_to_old_b" in w \
            and "disabled too" in w, w
        # Enabled, no registry name: the state's friendly name says it.
        reg["sensor.tag_distance_to_old_b"] = _bermuda(
            "sensor.tag_distance_to_old_b", "tagdev_k2_range", None)
        env.hass.states.set("sensor.tag_distance_to_old_b", "2.0",
                            friendly_name="Tag Distance to probe b")
        [w] = await _warnings(env)
        assert "sensor.tag_distance_to_old_b" in w and "disabled" not in w, w
    asyncio.run(main())


def test_only_bermudas_sensors_count_as_links(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        # A look-alike from another integration: BPS doesn't solve with it.
        reg["sensor.tag_distance_to_probe_b"] = _entry("sensor.tag_distance_to_probe_b",
                                                       "template", "tpl-b")
        [w] = await _warnings(env)
        assert w.startswith("probe_b:"), w
    asyncio.run(main())


def test_the_panel_says_why_a_receiver_has_no_sensor(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        # probe_a: the phone hears it, the tag has nothing for it yet.
        del reg["sensor.tag_distance_to_probe_a"]
        # probe_b: no tracker has a sensor named after it.
        del reg["sensor.tag_distance_to_probe_b"]
        a, b = await _warnings(env)
        assert a.startswith("probe_a: Bermuda has no sensor.tag_distance_to_probe_a") \
            and "Reloading Bermuda may add it" in a, a
        assert b.startswith("probe_b: no tracker has a Bermuda sensor named after this receiver") \
            and "Debugging tab's Receiver linking" in b, b
        # probe_a again, but the phone's sensor is a restored placeholder: no
        # integration provides it, the probe is offline, a reload adds nothing.
        env.hass.states.set("sensor.phone_distance_to_probe_a", "unavailable", restored=True)
        a, _b = await _warnings(env)
        assert "Is the probe online?" in a and "Reloading" not in a, a
        # The phone's is disabled instead: no state, but that says nothing
        # about the probe.
        env.hass.states._states.pop("sensor.phone_distance_to_probe_a")
        reg["sensor.phone_distance_to_probe_a"].disabled_by = types.SimpleNamespace(value="user")
        a, _b = await _warnings(env)
        assert "Reloading Bermuda may add it" in a and "online" not in a, a
    asyncio.run(main())


def test_a_sensor_left_over_from_a_replaced_probe_is_called_out(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        # probe_a got a new board: the tag's probe_a sensor is the old one's,
        # the new board's is probe_a_2; the phone (newer) has the new one.
        reg["sensor.tag_distance_to_probe_a"] = _bermuda(
            "sensor.tag_distance_to_probe_a", "tagdev_aa:bb:cc:00:00:01_range", "Distance to probe a")
        reg["sensor.tag_distance_to_probe_a_2"] = _bermuda(
            "sensor.tag_distance_to_probe_a_2", "tagdev_aa:bb:cc:00:00:09_range", "Distance to probe a")
        reg["sensor.phone_distance_to_probe_a"] = _bermuda(
            "sensor.phone_distance_to_probe_a", "phonedev_aa:bb:cc:00:00:09_range",
            "Distance to probe a")
        [w] = await _warnings(env)
        assert w.startswith("probe_a: BPS reads sensor.tag_distance_to_probe_a, but that sensor is "
                            "another scanner's") and "rename sensor.tag_distance_to_probe_a_2" in w, w
        assert "aa:bb" not in w.lower()
    asyncio.run(main())


def test_a_swapped_board_or_an_offline_probe_behind_a_dead_sensor(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        # probe_a got a new board (k9) after every tracker was made: the old
        # board's sensors are restored placeholders, the new one's is
        # probe_a_2 and disabled, as Bermuda makes them.
        reg["sensor.tag_distance_to_probe_a"] = _bermuda(
            "sensor.tag_distance_to_probe_a", "tagdev_k1_range", "Distance to probe a")
        reg["sensor.tag_distance_to_probe_a_2"] = _bermuda(
            "sensor.tag_distance_to_probe_a_2", "tagdev_k9_range", "Distance to probe a",
            disabled_by=types.SimpleNamespace(value="integration"))
        reg["sensor.phone_distance_to_probe_a"] = _bermuda(
            "sensor.phone_distance_to_probe_a", "phonedev_k1_range", "Distance to probe a")
        reg["sensor.tag_distance_to_probe_b"] = _bermuda(
            "sensor.tag_distance_to_probe_b", "tagdev_k2_range", "Distance to probe b")
        env.hass.states.set("sensor.tag_distance_to_probe_a", "unavailable", restored=True)
        env.hass.states.set("sensor.phone_distance_to_probe_a", "unavailable", restored=True)
        env.hass.states.set("sensor.tag_distance_to_probe_b", "2.0")      # the tag is around
        [w] = await _warnings(env)
        assert "Is the probe online?" in w and "If this probe's board was replaced" in w \
            and "rename sensor.tag_distance_to_probe_a_2" in w and "disabled too" in w \
            and "delete" not in w, w
        # No new board: the probe is offline, every probe_a sensor a placeholder.
        del reg["sensor.tag_distance_to_probe_a_2"]
        [w] = await _warnings(env)
        assert "none of the Bermuda sensors for this receiver is working" in w \
            and "Is the probe online?" in w, w
        # The phone still hears it: only the tag's is gone.
        env.hass.states.set("sensor.phone_distance_to_probe_a", "3.0")
        [w] = await _warnings(env)
        assert "which no integration provides right now" in w and "Reloading" in w, w
    asyncio.run(main())


def test_a_dead_sensor_whose_new_board_the_data_rules_out_gets_no_rename(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        # probe_a (k1) offline since the restart; a board tried once as
        # probe_a (k9) left probe_a_2 entries, and the phone (around) has
        # only a placeholder for k9: Bermuda doesn't know that board today.
        reg["sensor.tag_distance_to_probe_a"] = _bermuda(
            "sensor.tag_distance_to_probe_a", "tagdev_k1_range", "Distance to probe a")
        reg["sensor.tag_distance_to_probe_a_2"] = _bermuda(
            "sensor.tag_distance_to_probe_a_2", "tagdev_k9_range", "Distance to probe a",
            disabled_by=types.SimpleNamespace(value="integration"))
        reg["sensor.phone_distance_to_probe_a"] = _bermuda(
            "sensor.phone_distance_to_probe_a", "phonedev_k1_range", "Distance to probe a")
        reg["sensor.phone_distance_to_probe_a_2"] = _bermuda(
            "sensor.phone_distance_to_probe_a_2", "phonedev_k9_range", "Distance to probe a")
        reg["sensor.phone_distance_to_probe_b"] = _bermuda(
            "sensor.phone_distance_to_probe_b", "phonedev_k2_range", "Distance to probe b")
        env.hass.states.set("sensor.tag_distance_to_probe_a", "unavailable", restored=True)
        env.hass.states.set("sensor.phone_distance_to_probe_a", "unavailable", restored=True)
        env.hass.states.set("sensor.phone_distance_to_probe_a_2", "unavailable", restored=True)
        env.hass.states.set("sensor.phone_distance_to_probe_b", "3.0")   # the phone is around
        env.hass.states.set("sensor.tag_distance_to_probe_b", "2.0")     # the tag is around
        [w] = await _warnings(env)
        assert "Is the probe online?" in w and "probe_a_2" not in w and "delete" not in w, w
    asyncio.run(main())


def test_the_record_of_left_out_receivers_is_the_starts(tmp_path, monkeypatch):
    """A probe offline when the run starts may come back during it (Bermuda
    brings its sensors back by itself): Results says when the record holds."""
    js = (Path(bps.__file__).parent / "frontend" / "script.js").read_text(encoding="utf-8")
    for start in ("BPS couldn't hear the tag through", "BPS read another probe's distances"):
        line = js[js.index(start):][:300]
        assert "during this run" not in line and "when this run started" in line, line


def test_another_probes_live_sensor_is_called_misread_not_left_out(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        reg = env.registry.entities
        # probe_a (k1) was renamed probe c; a new probe (k9) took the name probe_a.
        reg["sensor.tag_distance_to_probe_a"] = _bermuda(
            "sensor.tag_distance_to_probe_a", "tagdev_k1_range", "Distance to probe c")
        reg["sensor.tag_distance_to_probe_a_2"] = _bermuda(
            "sensor.tag_distance_to_probe_a_2", "tagdev_k9_range", "Distance to probe a")
        reg["sensor.phone_distance_to_probe_a"] = _bermuda(
            "sensor.phone_distance_to_probe_a", "phonedev_k9_range", "Distance to probe a")
        env.hass.states.set("sensor.tag_distance_to_probe_a", "2.5")    # k1's distance, live
        [w] = await _warnings(env)
        assert "its distances to the tag are placed at probe_a" in w and "never counts" not in w \
            and "rename sensor.tag_distance_to_probe_a_2" in w and "delete" not in w, w
        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        said = [line["msg"] for line in body["run"]["log"]]
        assert any(m.startswith("heads-up: BPS reads another probe's distances in place of 1 "
                                "receiver(s)") and "probe_a" in m for m in said), said
        assert not any("measures it without them" in m for m in said), said
        await env.mgr.task
        summary = env.stored()["runs"][0]
        assert summary["unlinked"] == [] and summary["misread"] == ["probe_a"]
    asyncio.run(main())


def test_receivers_on_a_floor_without_a_scale_arent_checked(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        layout = make_layout()
        layout["floor"].append({"name": "Attic", "scale": None, "zones": [],
                                "receivers": [{"entity_id": "attic_probe",
                                               "cords": {"x": 5, "y": 5}}]})
        await bps.save_bps_data(env.hass, layout)
        status, res = await env.post("settings", floor="F")
        assert status == 200, res
        await env.ready()
        assert await _warnings(env) == []
        # The same receiver on a floor with a scale is checked.
        layout["floor"][1]["scale"] = SCALE
        await bps.save_bps_data(env.hass, layout)
        [w] = await _warnings(env)
        assert w.startswith("attic_probe:"), w
    asyncio.run(main())


def test_a_check_that_cant_read_the_registry_refuses_nothing(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()

        def broken(_hass):
            raise RuntimeError("registry gone")
        monkeypatch.setattr(survey, "bermuda_distance_entries", broken)
        status, res = await env.post("preflight", tracker=TRACKER)
        assert status == 200 and res["ok"] is True and res["warnings"] == []
    asyncio.run(main())


def _flaky_position(env, fails):
    """The next `fails` position reads fail, as Roborock's map fetch does."""
    services = env.hass.services
    real = services.async_call
    left = {"n": fails}

    async def call(domain, service, service_data=None, **kw):
        if service == "get_vacuum_current_position" and left["n"]:
            left["n"] -= 1
            env.world.commands.append((env.world.t, "position-failed", None))
            raise RuntimeError("Something went wrong creating the map")
        return await real(domain, service, service_data, **kw)
    services.async_call = call


def test_start_tries_the_dock_read_twice(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        _flaky_position(env, 1)
        t0 = env.world.t
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        assert env.world.t - t0 >= core.SURVEY_READ_GAP_S     # waited before the second try
        await env.mgr.task
        assert env.stored()["runs"][0]["counts"]["kept"] == 1

        # Both tries fail: refused, and the robot was sent nowhere.
        env.world.advance(30)
        _flaky_position(env, 2)
        gotos = env.world.names().count("goto")
        status, res = await env.post("start", max_spots=1, dwell=60)
        assert status == 400
        assert res["error"].startswith("Couldn't read where the docked robot is: couldn't read the "
                                       "robot's position when starting (2 tries)")
        assert res["warnings"] == [] and isinstance(res["notes"], list)
        assert env.world.names().count("goto") == gotos and env.mgr.task.done()
        assert cal_mod.calibration_hold(env.hass) is None
    asyncio.run(main())


def test_a_run_rides_out_a_map_fetch_outage(tmp_path, monkeypatch):
    # The end read of the first stop fails for over 6 minutes: that stop is
    # kept on its arrival read, the run goes on, and the panel says what it is doing.
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)
        before = env.world.names().count("position")      # the plan's dock read
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        # The start's dock read and the first arrival read are in: fail the next 8.
        await run_until(lambda: env.world.names().count("position") >= before + 2)
        _flaky_position(env, 8)
        await run_until(lambda: env.mgr.run["phase"] == "reading its position again")
        await env.mgr.task
        summary = env.stored()["runs"][0]
        assert summary["ended"] == "all spots done", summary["ended"]
        assert summary["counts"] == {"kept": 2, "invalid": 0, "rejected": 0}
        first, second = summary["stops"]
        assert first["single_read"] is True and first["valid"] is True
        assert first["robot_mm_b"] is None and first["moved_m"] is None
        assert second["single_read"] is False
        json.dumps(summary, allow_nan=False)
    asyncio.run(main())


def test_two_spot_run_end_to_end(tmp_path, monkeypatch):
    saves = []
    real_save = survey.save_survey

    async def spy_save(hass, payload):
        saves.append(copy.deepcopy(payload))
        await real_save(hass, payload)
    monkeypatch.setattr(survey, "save_survey", spy_save)

    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.world.advance(5)       # the plan's dock read was another link's
        t_start = env.world.t
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        assert body["state"] == "running"
        run_id = body["run"]["id"]
        assert run_id == "20261220-120000" and body["run"]["total"] == 2
        assert body["run"]["targets"] == ["hall-1", "kitchen-1"]
        # Calibration is held, the marker is down, the shutdown job is in.
        assert cal_mod.calibration_hold(env.hass)["by"] == "robot survey"
        assert env.stored()["active_run"] == run_id
        assert len(env.hass.shutdown_jobs) == 1
        status, mid = await env.get()
        assert mid["calibration_hold"] is True and mid["runs"] == []   # the live run isn't a result yet
        json.dumps(mid, allow_nan=False)

        await env.mgr.task

        # Driven: two go-tos, then home, seen docked.
        names = env.world.names()
        assert names.count("goto") == 2 and names.count("go_home") == 1 and "stop" not in names
        assert env.world.status == "charging"
        # The run's reads (its dock read included) kept apart, as each is a cloud map fetch.
        reads = [t for t, name, _a in env.world.commands if name == "position" and t >= t_start]
        assert len(reads) >= 3, env.world.commands
        assert all(b - a >= core.SURVEY_READ_GAP_S for a, b in zip(reads, reads[1:]))
        assert all(c[3].user_id == "admin-user" for c in env.hass.services.calls)

        # Released and cleared.
        assert cal_mod.calibration_hold(env.hass) is None
        assert env.hass.shutdown_jobs == []
        stored = env.stored()
        assert stored["active_run"] is None and stored["interrupted"] is None

        # The summary: both stops kept and scored, 0.1 m off (the fixed offset).
        summary = stored["runs"][0]
        assert summary["id"] == run_id and summary["ended"] == "all spots done"
        assert summary["counts"] == {"kept": 2, "invalid": 0, "rejected": 0}
        assert [s["label"] for s in summary["stops"]] == ["hall-1", "kitchen-1"]
        for stop in summary["stops"]:
            assert stop["valid"] is True and stop["outcome"] == "kept"
            assert stop["error_m"] == pytest.approx(0.1, abs=0.02)
            assert stop["fix_px"] == pytest.approx([stop["truth_px"][0] + 8, stop["truth_px"][1]], abs=1)
            assert stop["floor_ok"] is True and stop["zone_ok"] is True
            assert stop["score"]["n"] >= core.SURVEY_MIN_FIXES and "receivers" not in stop["score"]
        assert summary["summary"]["error_median"] == pytest.approx(0.1, abs=0.02)
        assert summary["summary"]["ratios"]["probe_a"]["ratio"] == pytest.approx(1.0, abs=0.02)
        assert summary["changed_mid_run"] is False

        # Each stop was scored (and saved) while the robot drove on.
        live = [s for s in saves if s["active_run"] == run_id and s["runs"][0]["stops"]
                and s["runs"][0]["stops"][0]["error_m"] is not None]
        assert live and live[0]["runs"][0]["ended"] is None

        # The raw windows went to the run's own file.
        raw_path = tmp_path / ".storage" / "bps_survey_runs" / f"{run_id}.json"
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        assert raw["header"]["registration"]["floor"] == "F" and len(raw["stops"]) == 2
        assert raw["fixes"] and raw["sensors"] and raw["end"]["ended"] == "all spots done"
        windows = [(s["t0"] - 30, s["t1"] + 5) for s in raw["stops"]]
        assert all(any(lo <= f["updated"] <= hi for lo, hi in windows) for f in raw["fixes"])

        # The panel's view of it all.
        status, body = await env.get()
        assert body["state"] == "idle" and body["run"]["ended"] == "all spots done"
        assert body["run"]["counts"]["kept"] == 2 and body["run"]["stops"][0]["error_m"] is not None
        assert body["run"]["robot"]["mm"] is not None and body["run"]["tag"]["floor"] == "F"
        item = body["runs"][0]
        assert set(item) == {"id", "started", "ended_at", "ended", "tracker", "stops", "kept",
                             "error_median", "error_p90", "zone_accuracy"}
        assert item["id"] == run_id and item["stops"] == 2 and item["kept"] == 2
        status, one = await env.get(run=run_id)
        assert status == 200 and one["id"] == run_id and one["summary"]["ratios"]
        status, raw_body = await env.get(run=run_id, raw="1")
        assert status == 200 and raw_body["header"]["run_id"] == run_id
        for bad in ("../../.storage/auth", "nope", "20261220-120001"):
            assert (await env.get(run=bad))[0] == 404

        # A second run the same second gets its own id; deleting removes the file.
        status, res = await env.post("delete_run", id=run_id)
        assert status == 200 and res["runs"] == [] and not raw_path.exists()
        assert (await env.post("delete_run", id=run_id))[0] == 400
    asyncio.run(main())


def test_stop_from_the_panel_sends_the_robot_home_patiently(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        await env.post("start", max_spots=2, dwell=60)
        await run_until(lambda: env.world.status == "going_to_target")
        status, body = await env.post("stop", user=USER)        # anyone may stop
        assert status == 200 and body["state"] == "stopping"
        await env.mgr.task
        run = env.mgr.run
        assert run["ended"] == "stopped from the panel"
        # The normal ending: sent home, and seen on the dock.
        assert env.world.names().count("go_home") == 1 and env.world.status == "charging"
        assert any(line["msg"] == "docked." for line in run["log"])
        assert env.mgr.link._stop_requested is False             # raised once, then cleared
        assert cal_mod.calibration_hold(env.hass) is None
        stored = env.stored()
        assert stored["active_run"] is None and stored["interrupted"] is None
        assert stored["runs"][0]["ended"] == "stopped from the panel"
    asyncio.run(main())


@pytest.mark.parametrize("how", ["unload", "shutdown job"])
def test_cancel_sends_the_robot_home_once_quickly_and_releases_the_hold(tmp_path, monkeypatch, how):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        await env.post("start", max_spots=2, dwell=60)
        run_id = env.mgr.run["id"]
        await run_until(lambda: env.world.status == "going_to_target")
        t_cancel = env.world.t
        if how == "unload":
            await survey.async_shutdown_survey(env.hass, "BPS was unloaded or reloaded")
            reason = "BPS was unloaded or reloaded"
        else:
            job = env.hass.shutdown_jobs[0]
            await job.target()
            reason = "Home Assistant is stopping"
        assert env.mgr.task.done() and env.mgr.task.cancelled()
        # One return_to_base, and nothing waited for.
        assert env.world.names().count("go_home") == 1
        assert env.world.t - t_cancel < 1.0
        assert env.mgr.run["ended"] == f"interrupted: {reason}"
        assert cal_mod.calibration_hold(env.hass) is None
        stored = env.stored()
        assert stored["active_run"] is None
        assert stored["runs"][0]["id"] == run_id and stored["runs"][0]["ended"].startswith("interrupted")
        # Sent home without seeing it dock: the panel offers to send it again.
        assert stored["interrupted"]["run_id"] == run_id and stored["interrupted"]["vacuum"] == VAC
        status, body = await env.get()
        assert body["state"] == "idle" and body["interrupted"]["run_id"] == run_id
    asyncio.run(main())


def test_unload_stops_the_survey_before_anything_else(monkeypatch):
    calls = []

    async def shutdown(hass, reason="x"):
        calls.append("survey")

    class Done(Exception):
        pass

    def cleanup(hass):
        calls.append("cleanup")
        raise Done()

    monkeypatch.setattr(bps, "async_shutdown_survey", shutdown)
    monkeypatch.setattr(bps, "cleanup_legacy_bps_registry_and_states", cleanup)

    async def flush(hass):
        calls.append("history")
    monkeypatch.setattr(bps, "flush_position_history", flush)
    hass = make_hass()
    hass.data["bps_state_listener_unsub"] = lambda: calls.append("listener")
    hass.data["bps_links_listener_unsub"] = lambda: calls.append("links")
    with pytest.raises(Done):
        asyncio.run(bps.async_unload_entry(hass, types.SimpleNamespace(entry_id="e1")))
    assert calls == ["survey", "listener", "links", "history", "cleanup"]
    assert "bps_links_listener_unsub" not in hass.data


def test_restart_recovery_marks_the_run_interrupted_and_offers_home(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        run_id = "20261220-101500"
        env.hass._store_backing["bps_survey"] = {
            "settings": {"vacuum": VAC, "map_entity": MAP_EID, "tracker": TRACKER, "floor": "F"},
            "runs": [{"id": run_id, "started": 1.7e9, "vacuum": VAC, "tracker": TRACKER, "floor": "F",
                      "ended": None, "counts": {"kept": 1, "invalid": 0, "rejected": 0},
                      "stops": [{"label": "hall-1", "error_m": 0.4}]}],
            "active_run": run_id}
        env.world.status = "idle"                       # left somewhere in the house
        env.world.publish_states()
        await survey.async_setup_survey(env.hass)
        stored = env.stored()
        assert stored["active_run"] is None
        assert stored["runs"][0]["ended"] == "interrupted: Home Assistant restarted"
        assert stored["runs"][0]["stops"] == [{"label": "hall-1", "error_m": 0.4}]   # kept
        assert stored["interrupted"]["run_id"] == run_id and stored["interrupted"]["vacuum"] == VAC
        assert env.hass.services.calls == []            # nothing sent at startup
        await survey.async_setup_survey(env.hass)       # loads once per process
        assert len([s for s in env.hass._store_saves if s[0] == "bps_survey"]) == 1

        status, body = await env.get(user=USER)
        assert body["interrupted"]["run_id"] == run_id
        assert body["runs"][0]["ended"] == "interrupted: Home Assistant restarted"
        status, body = await env.post("home", user=USER)
        assert status == 200 and body["interrupted"] is None
        assert env.hass.services.calls[-1][:2] == ("vacuum", "return_to_base")
        assert env.stored()["interrupted"] is None

        env.mgr.data["interrupted"] = {"run_id": run_id, "started": 1.0, "vacuum": VAC}
        status, body = await env.post("dismiss")
        assert status == 200 and body["interrupted"] is None
    asyncio.run(main())


def test_home_refused_while_a_run_is_going(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        await env.post("start", max_spots=1, dwell=60)
        status, body = await env.post("home", user=USER)
        assert status == 400 and "Stop" in body["error"]
        assert (await env.post("start", max_spots=1, dwell=60))[0] == 400   # one at a time
        assert (await env.post("register"))[0] == 400
        status, body = await env.post("register", rotation_deg=3, scale=1.1)
        assert status == 400 and "running" in body["error"]
        assert env.mgr.data["fit"] == {"rotation_deg": None, "scale": None}
        assert env.stored()["fit"] == {"rotation_deg": None, "scale": None}
        await survey.async_shutdown_survey(env.hass)
    asyncio.run(main())


def test_a_start_that_fails_after_the_hold_leaves_nothing_behind(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()

        def broken():
            raise RuntimeError("no shutdown jobs today")
        monkeypatch.setattr(env.mgr, "_register_shutdown", broken)
        with pytest.raises(RuntimeError):
            await env.mgr.async_action("start", {"max_spots": 1, "dwell": 60}, None)
        assert cal_mod.calibration_hold(env.hass) is None
        assert env.mgr.task is None and env.mgr.run is None
        assert env.stored()["active_run"] is None and env.stored()["runs"] == []
        assert "goto" not in env.world.names()
    asyncio.run(main())


# --- survey review 2 ----------------------------------------------------------
def test_the_run_view_lists_the_runs_own_targets_a_revisit_included(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        status, body = await env.post("start", max_spots=1, dwell=60, revisit=True)
        assert status == 200, body
        assert body["run"]["targets"] == ["hall-1", "hall-1-again"] and body["run"]["total"] == 2
        await survey.async_shutdown_survey(env.hass)
    asyncio.run(main())


def test_a_stop_while_a_position_read_is_in_flight_sends_no_new_go_to(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        real_call = env.hass.services.async_call
        reads = []

        async def call(domain, service, service_data=None, **kw):
            result = await real_call(domain, service, service_data, **kw)
            if service == "get_vacuum_current_position" and env.mgr.active:
                reads.append(env.world.t)
                if len(reads) == 2:      # the read that ends the first stop
                    status, body = await env.post("stop", user=USER)
                    assert status == 200 and body["state"] == "stopping"
            return result
        env.hass.services.async_call = call
        await env.post("start", max_spots=2, dwell=60)
        await env.mgr.task
        assert env.mgr.run["ended"] == "stopped from the panel"
        names = env.world.names()
        assert names.count("goto") == 1 and names.count("go_home") == 1, names
        assert env.world.status == "charging" and env.stored()["interrupted"] is None
    asyncio.run(main())


def test_a_stop_before_the_first_go_to_sets_off_cancels_it(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch, depart_s=30.0)
        await env.setup()
        await env.ready()
        await env.post("start", max_spots=2, dwell=60)
        await run_until(lambda: "goto" in env.world.names())
        assert env.world.status == "charging"          # in, but not set off yet
        status, body = await env.post("stop", user=USER)
        assert status == 200 and body["state"] == "stopping"
        await env.mgr.task
        assert env.world.names().count("go_home") == 1
        assert env.world.target is None, "the go-to would have played out after the run"
        assert env.world.status == "charging" and env.world.pos == list(DOCK)
        assert not any(line["msg"] == "already on the dock." for line in env.mgr.run["log"])
        assert env.stored()["interrupted"] is None       # seen docked
    asyncio.run(main())


def test_a_status_that_stays_unknown_ends_the_run_and_offers_to_send_it_home(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        await env.post("start", max_spots=2, dwell=60)
        run_id = env.mgr.run["id"]
        await run_until(lambda: env.world.status == "going_to_target")
        env.world.status_override = "unknown"
        env.world.publish_states()
        t_lost = env.world.t
        await env.mgr.task
        assert env.mgr.run["ended"].startswith("lost the robot's status for 2 minutes")
        assert "go_home" in env.world.names()
        assert env.world.t - t_lost < 400, "no 15 minutes of waiting on a status that never came"
        assert cal_mod.calibration_hold(env.hass) is None
        # Sent, never seen docked: the panel offers to send it home again.
        interrupted = env.stored()["interrupted"]
        assert interrupted["run_id"] == run_id and interrupted["vacuum"] == VAC
        assert interrupted["reason"] == "the robot may not have reached its dock"
        status, body = await env.get()
        assert body["state"] == "idle" and body["interrupted"]["run_id"] == run_id
    asyncio.run(main())


@pytest.mark.parametrize("how", ["reload", "removed", "bps not running", "ha stopping", "stop"])
def test_a_start_called_off_during_its_dock_read_sends_nothing(tmp_path, monkeypatch, how):
    real_save = survey.save_survey
    markers = []

    async def save(hass, payload):
        markers.append(payload.get("active_run"))
        await real_save(hass, payload)
    monkeypatch.setattr(survey, "save_survey", save)

    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        real_factory = env.mgr.link_factory

        class Link(real_factory):
            async def position(self):
                pos = await super().position()
                if how == "reload":         # unloaded, and set up again at once
                    await survey.async_shutdown_survey(env.hass, "BPS was unloaded or reloaded")
                elif how == "removed":
                    await survey.async_shutdown_survey(env.hass, "BPS was unloaded or reloaded")
                    env.hass.data.pop("bps_initialized")
                elif how == "bps not running":  # gone without the survey being told
                    env.hass.data.pop("bps_initialized")
                elif how == "ha stopping":
                    env.hass.is_stopping = True
                else:                       # Stop, from another tab, while it starts
                    status, body = await env.post("stop", user=USER)
                    assert status == 200 and body["state"] == "idle"
                return pos
        env.mgr.link_factory = Link
        status, res = await env.post("start", max_spots=1, dwell=60)
        assert status == 400 and "the robot was not sent anywhere" in res["error"], res
        assert not any(markers), "refused right after the dock read: no hold, no marker"
        assert "goto" not in env.world.names()
        assert env.mgr.task is None and env.mgr.run is None
        assert cal_mod.calibration_hold(env.hass) is None
        assert env.stored()["active_run"] is None and env.stored()["runs"] == []
        assert env.hass.shutdown_jobs == []
        # Nothing lingers: the next Start goes.
        env.mgr.link_factory = real_factory
        env.hass.data["bps_initialized"] = True
        env.hass.is_stopping = False
        status, res = await env.post("start", max_spots=1, dwell=60)
        assert status == 200 and res["state"] == "running", res
        await survey.async_shutdown_survey(env.hass)
    asyncio.run(main())


def test_a_start_whose_dock_read_returns_in_ha_stops_first_stage_sends_nothing(tmp_path, monkeypatch):
    # Home Assistant runs its shutdown jobs before it sets is_stopping, and a
    # job added after that walk never runs: the watch registered at setup is
    # what tells a Start in progress.
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await survey.async_setup_survey(env.hass)
        await env.ready()
        assert len(env.hass.shutdown_jobs) == 1, "the watch is there while BPS is loaded"
        real_factory = env.mgr.link_factory

        class Link(real_factory):
            async def position(self):
                pos = await super().position()
                for job in list(env.hass.shutdown_jobs):   # stage 1, is_stopping still False
                    await job.target()
                return pos
        env.mgr.link_factory = Link
        status, res = await env.post("start", max_spots=1, dwell=60)
        assert status == 400 and "the robot was not sent anywhere" in res["error"], res
        assert "goto" not in env.world.names()
        assert env.mgr.task is None and cal_mod.calibration_hold(env.hass) is None
        assert env.stored()["active_run"] is None
    asyncio.run(main())


def test_the_stop_watch_comes_and_goes_with_bps(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await survey.async_setup_survey(env.hass)
        await survey.async_setup_survey(env.hass)
        assert len(env.hass.shutdown_jobs) == 1, "set up twice, watched once"
        await survey.async_shutdown_survey(env.hass, "BPS was unloaded or reloaded")
        assert env.hass.shutdown_jobs == []
        await survey.async_setup_survey(env.hass)
        assert len(env.hass.shutdown_jobs) == 1
        await env.ready()
        assert (await env.post("start", max_spots=1, dwell=60))[0] == 200, "a reload stops nothing for good"
        await survey.async_shutdown_survey(env.hass)
    asyncio.run(main())


def test_an_unload_during_the_launch_is_seen_before_the_first_command(tmp_path, monkeypatch):
    real_save = survey.save_survey
    fired = []

    async def save(hass, payload):
        await real_save(hass, payload)
        if payload.get("active_run") and not fired:
            # The marker save, after the hold: unloaded right there.
            fired.append(cal_mod.calibration_hold(hass))
            await survey.async_shutdown_survey(hass, "BPS was unloaded or reloaded")
    monkeypatch.setattr(survey, "save_survey", save)

    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        status, res = await env.post("start", max_spots=1, dwell=60)
        assert fired and fired[0] is not None, "the hold was taken before the marker"
        assert status == 400 and "the robot was not sent anywhere" in res["error"], res
        assert "goto" not in env.world.names()
        assert env.mgr.task is None and env.mgr.run is None
        assert cal_mod.calibration_hold(env.hass) is None
        assert env.stored()["active_run"] is None and env.stored()["runs"] == []
        assert env.hass.shutdown_jobs == []
        assert not env.hass.data["bps"].get(SURVEY_CAPTURE_KEY)   # the recording's hook too
    asyncio.run(main())


def _hold_final_scoring(env):
    """Park the run in _finish, at its final scoring: (gate to let it go on,
    list that fills once it is parked)."""
    gate, parked = asyncio.Event(), []
    real = env.hass.async_add_executor_job

    async def executor(func, *args):
        if func is survey._score and env.mgr.run is not None and env.mgr.run["finished"]:
            parked.append(True)
            await gate.wait()
        return await real(func, *args)
    env.hass.async_add_executor_job = executor
    return gate, parked


def test_a_cancel_during_the_final_bookkeeping_still_clears_the_marker(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        _gate, parked = _hold_final_scoring(env)
        await env.post("start", max_spots=1, dwell=60)
        run_id = env.mgr.run["id"]
        await run_until(lambda: parked)
        task = env.mgr.task
        task.cancel()                      # Home Assistant's last cancel at shutdown
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled(), "the cancel goes on up"
        stored = env.stored()
        assert stored["active_run"] is None, "a marker left behind reads as a restart mid-run"
        assert stored["runs"][0]["id"] == run_id and stored["runs"][0]["ended"] == "all spots done"
        assert stored["runs"][0]["ended_at"] is not None and stored["interrupted"] is None
        assert env.hass.shutdown_jobs == []
        assert cal_mod.calibration_hold(env.hass) is None
        assert (tmp_path / ".storage" / "bps_survey_runs" / f"{run_id}.json").exists()
    asyncio.run(main())


def test_an_unload_waits_for_a_run_that_is_already_finishing(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        gate, parked = _hold_final_scoring(env)
        await env.post("start", max_spots=1, dwell=60)
        run_id = env.mgr.run["id"]
        await run_until(lambda: parked)
        unload = asyncio.create_task(survey.async_shutdown_survey(env.hass, "BPS was unloaded"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert not env.mgr.task.done(), "waited for, not cancelled"
        gate.set()
        await unload
        assert env.mgr.task.done() and not env.mgr.task.cancelled()
        stored = env.stored()
        summary = stored["runs"][0]
        assert summary["id"] == run_id and summary["ended"] == "all spots done"
        assert summary["summary"]["error_median"] == pytest.approx(0.1, abs=0.02), "scored"
        assert stored["active_run"] is None and stored["interrupted"] is None
        assert (tmp_path / ".storage" / "bps_survey_runs" / f"{run_id}.json").exists()
    asyncio.run(main())


def test_a_cancel_during_the_final_save_lets_that_save_land(tmp_path, monkeypatch):
    real_save = survey.save_survey
    hold = {}

    async def save(hass, payload):
        mgr = hold.get("mgr")
        run = mgr.run if mgr is not None else None
        if run is not None and run["finished"] and payload.get("active_run") is None \
                and not hold.get("parked"):
            hold["parked"] = True           # the run's last save, marker cleared
            await hold["gate"].wait()
        await real_save(hass, payload)
    monkeypatch.setattr(survey, "save_survey", save)

    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        hold.update(mgr=env.mgr, gate=asyncio.Event())
        await env.post("start", max_spots=1, dwell=60)
        run_id = env.mgr.run["id"]
        await run_until(lambda: hold.get("parked"))
        task = env.mgr.task
        task.cancel()                       # Home Assistant's last cancel, mid-save
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled(), "the cancel goes on up"
        # The rest of the bookkeeping still ran...
        assert (tmp_path / ".storage" / "bps_survey_runs" / f"{run_id}.json").exists()
        assert env.hass.shutdown_jobs == []
        # ...and the save itself wasn't cut: it lands once its write is done.
        hold["gate"].set()
        await run_until(lambda: env.stored()["active_run"] is None, limit=1000)
        summary = env.stored()["runs"][0]
        assert summary["id"] == run_id and summary["ended"] == "all spots done"
    asyncio.run(main())


def test_a_cancel_during_the_raw_file_write_still_removes_the_shutdown_job(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        gate, parked = asyncio.Event(), []
        real = env.hass.async_add_executor_job

        async def executor(func, *args):
            if getattr(func, "__func__", None) is survey.SurveyManager._write_raw:
                parked.append(True)
                await gate.wait()
            return await real(func, *args)
        env.hass.async_add_executor_job = executor
        await env.post("start", max_spots=1, dwell=60)
        run_id = env.mgr.run["id"]
        await run_until(lambda: parked)
        task = env.mgr.task
        task.cancel()                       # Home Assistant's last cancel, mid-write
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled(), "the cancel goes on up"
        assert env.hass.shutdown_jobs == [], "a stale shutdown job would outlive the run"
        stored = env.stored()
        assert stored["active_run"] is None and stored["runs"][0]["id"] == run_id
    asyncio.run(main())


def test_a_floor_gone_by_the_time_the_hold_is_taken_refuses_the_start(tmp_path, monkeypatch):
    from bps.storage import BPS_FILE_LOCK, get_bps_data_for_edit

    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        real_factory = env.mgr.link_factory
        renamed = []

        class Link(real_factory):
            async def position(self):
                pos = await super().position()
                if not renamed:
                    # The floor renamed in Map & Setup during Start's dock
                    # read: after preflight's snapshot, before the run's own.
                    renamed.append(True)
                    async with BPS_FILE_LOCK:
                        coords = get_bps_data_for_edit(env.hass)
                        coords["floor"][0]["name"] = "Elsewhere"
                        await bps.save_bps_data(env.hass, coords)
                return pos
        env.mgr.link_factory = Link
        # Picked by hand, so the floor in use stays 'F' through the rename:
        # the run's own snapshot is what finds it gone.
        assert (await env.post("settings", floor="F"))[0] == 200
        status, res = await env.post("start", max_spots=1, dwell=60)
        assert renamed
        assert status == 400 and "Floor 'F' is gone from the BPS layout" in res["error"], res
        assert "goto" not in env.world.names()
        assert env.mgr.task is None and env.mgr.run is None
        assert cal_mod.calibration_hold(env.hass) is None
        assert env.stored()["active_run"] is None and env.stored()["runs"] == []
        assert env.hass.shutdown_jobs == []
    asyncio.run(main())


def test_an_apply_landing_before_the_hold_is_in_the_runs_snapshot(tmp_path, monkeypatch):
    from bps.storage import BPS_FILE_LOCK, get_bps_data_for_edit

    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        real_factory = env.mgr.link_factory
        applied = []

        class Link(real_factory):
            async def position(self):
                pos = await super().position()
                if not applied:
                    # An auto apply, during Start's dock read: after preflight's
                    # snapshot, before the hold.
                    applied.append(True)
                    async with BPS_FILE_LOCK:
                        coords = get_bps_data_for_edit(env.hass)
                        for rx in coords["floor"][0]["receivers"]:
                            rx["correction"] = 0.8
                        await bps.save_bps_data(env.hass, coords)
                return pos
        env.mgr.link_factory = Link
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        header = env.mgr.run["header"]
        assert header["layout"]["floors"]["F"]["receivers"]["probe_a"]["correction"] == 0.8
        assert header["corrections_hash"] == env.mgr._corrections_now()
        await env.mgr.task
        summary = env.stored()["runs"][0]
        assert summary["changed_mid_run"] is False, "nothing changed while it ran"
        assert summary["summary"]["ratios"]["probe_a"]["correction"] == 0.8
    asyncio.run(main())


def test_a_start_cancelled_in_the_holds_barrier_releases_the_hold(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        lock = asyncio.Lock()               # this loop's own: the barrier waits on it
        monkeypatch.setattr(cal_mod, "BPS_FILE_LOCK", lock)
        await lock.acquire()                # an apply (or a panel save) is writing
        start = asyncio.create_task(env.post("start", max_spots=1, dwell=60))
        await run_until(lambda: cal_mod.calibration_hold(env.hass) is not None)
        start.cancel()                      # the browser went away: HA cancels the handler
        with pytest.raises(asyncio.CancelledError):
            await start
        lock.release()
        assert cal_mod.calibration_hold(env.hass) is None
        assert env.mgr.task is None and "goto" not in env.world.names()
        assert env.stored()["active_run"] is None and env.stored()["runs"] == []
    asyncio.run(main())


def test_calibration_errors_keep_their_own_message(tmp_path):
    hass = make_hass(tmp_path)
    res = asyncio.run(cal_mod.BPSCalibrationAPI().post(_CalReq(hass, {"action": "start", "floor": "F"})))
    assert res.status == 400 and res.json_body["error"] == "No BPS data saved yet.", res.json_body
    assert res.json_body["state"] == "idle"          # the status still comes with it


def test_json_safe_output():
    out = survey._json_safe({"a": (1, float("nan")), 2: [float("inf"), True, None], "s": {"x"}})
    assert out == {"a": [1, None], "2": [None, True, None], "s": ["x"]}
    json.dumps(out, allow_nan=False)


# --------------------------------------------------------------------------- #
# The link and the recorder
# --------------------------------------------------------------------------- #
def _link(env, context=None):
    hass = env.hass
    return survey.HassRobotLink(hass, VAC, survey.robot_entities_for(hass, VAC), context,
                                **env.mgr.link_options)


def test_link_service_calls_fresh_data_context_read_gap_and_stop_latch(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        ctx = survey.Context(user_id="admin-user")
        link = _link(env, ctx)
        assert await link.state("status") == "charging" and await link.battery() == 90.0
        await link.goto((15500.7, 19500.2))
        await link.goto((15500, 19500))
        first, second = env.hass.services.calls[-2], env.hass.services.calls[-1]
        assert first[:3] == ("roborock", "set_vacuum_goto_position",
                             {"entity_id": VAC, "x": 15500, "y": 19500})
        assert first[3] is ctx and first[4] is False
        assert first[5] is not second[5] and "merged_by_ha" not in second[2]   # a fresh dict per call
        assert await link.position() == pytest.approx(DOCK, abs=1)
        assert env.hass.services.calls[-1][4] is True                          # return_response
        t = env.world.t
        await link.position()
        assert env.world.t - t >= core.SURVEY_READ_GAP_S                       # reads kept apart

        # The stop latch: raised once, by the next sleep, then cleared.
        link.request_stop()
        with pytest.raises(core.SurveyAbort) as err:
            await link.sleep(5)
        assert err.value.kind == "stopped" and str(err.value) == "stopped from the panel"
        await link.sleep(1)

        # HA gives a service call no timeout; the link does.
        monkeypatch.setattr(survey, "COMMAND_TIMEOUT_S", 0.01)
        env.hass.services.hang = True
        with pytest.raises(survey.RobotCommandError, match="no answer"):
            await link.stop()
    asyncio.run(main())


def test_unavailable_vacuum_means_the_command_failed(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        env.world.vacuum_state = "unavailable"
        env.world.publish_states()
        link = _link(env)
        for call in (link.goto((1, 2)), link.stop(), link.go_home()):
            with pytest.raises(survey.RobotCommandError, match="unavailable"):
                await call
        with pytest.raises(survey.RobotCommandError):
            await link.position()
        assert env.hass.services.calls == []            # HA would have dropped them silently

        # The driver: a go-to that went nowhere ends the survey as refused.
        said = []
        opts = types.SimpleNamespace(dwell=60.0, settle=30.0, tracker=TRACKER, height=0.1,
                                     reg={**REG_TRUE, "floor": "F"}, max_minutes=90.0,
                                     home_battery=35.0)
        ended, counts = await core.drive_survey(link, [{"label": "hall-1", "zone": "Hall",
                                                        "mm": [15500, 19500]}],
                                                DOCK, opts, lambda row: None, said.append,
                                                heard=lambda t0, t1: 50)
        assert ended.startswith("the go-to was refused") and "unavailable" in ended
        # The quick send-home of a cancel says it couldn't, instead of believing it did.
        env.world.status = "going_to_target"
        env.world.publish_states()
        assert await core._send_home(link, said.append, attempts=1, wait_s=0) is False
        assert any("COULD NOT SEND IT HOME" in s for s in said)
    asyncio.run(main())


def test_recorder_dedupes_on_updated_and_counts_fixes(tmp_path, monkeypatch):
    hass = make_hass(tmp_path)
    hass.states = FakeStates()
    clock = [1000.0]
    rows = hass.data.setdefault("bps", {})
    row = {"ent": TRACKER, "updated": 1000.0, "cords": [10.0, 20.0], "raw": [11.0, 21.0],
           "floor": "F", "zone": "Hall", "rms_m": 0.2, "conf": 0.9}
    rows["apitricords"] = [{"ent": "phone", "updated": 999.0, "cords": [0, 0]}, row]
    hass.states.set("sensor.tag_distance_to_probe_a", "2.50", unit_of_measurement="m")
    hass.states.set("sensor.tag_distance_to_probe_b", "10", unit_of_measurement="ft")
    hass.states.set("sensor.tag_distance_to_probe_c", "unavailable")
    rec = survey.SurveyRecorder(hass, TRACKER, {"sensor.tag_distance_to_probe_a": "probe_a",
                                                "sensor.tag_distance_to_probe_b": "probe_b",
                                                "sensor.tag_distance_to_probe_c": "probe_c"},
                                wall=lambda: clock[0])
    rec.poll_once()
    rec.poll_once()                                     # same `updated`: not a new fix
    assert len(rec.fixes) == 1 and rec.fixes[0]["cords"] == [10.0, 20.0]
    row["cords"].append(99.0)                           # the recorded copy is its own
    row["cords"][0] = -1.0
    assert rec.fixes[0]["cords"] == [10.0, 20.0]
    # BPS swaps the list: the recorder reads it fresh every time.
    rows["apitricords"] = [dict(row, updated=1001.0, cords=[12.0, 20.0])]
    clock[0] = 1003.0
    rec.poll_once()
    assert [f["updated"] for f in rec.fixes] == [1000.0, 1001.0]
    assert rec.fixes_between(1000.5, 1001.0) == 1 and rec.fixes_between(990, 1010) == 2
    # Distances every 5 s, in metres; a sensor with no value adds nothing.
    assert [(s["receiver"], round(s["value"], 3)) for s in rec.sensors] == [("probe_a", 2.5),
                                                                            ("probe_b", 3.048)]
    clock[0] = 1006.0
    rec.poll_once()
    # 1003 was too soon after 1000; 1006 is not.
    assert [s["t"] for s in rec.sensors] == [1000.0, 1000.0, 1006.0, 1006.0]
    assert rec.window(1000.5, 1006.0) == ([rec.fixes[1]], rec.sensors[2:])

    # heard(): counts while the recording runs, ends the survey if it died.
    assert rec.alive is False
    with pytest.raises(core.SurveyAbort) as err:
        survey.SurveyManager._heard(rec, 990, 1010)
    assert err.value.kind == "stopped"

    async def main():
        hass.async_create_background_task = (
            lambda coro, name, eager_start=True: asyncio.get_running_loop().create_task(coro))
        rec.start()
        await asyncio.sleep(0)
        assert rec.alive and survey.SurveyManager._heard(rec, 990, 1010) == 2
        rec.stop()
        await asyncio.sleep(0)
        assert not rec.alive
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# The calibration hold
# --------------------------------------------------------------------------- #
class _CalReq:
    def __init__(self, hass, body):
        self.app = {"hass": hass}
        self._body = body

    def get(self, key, default=None):
        # Calibration writes are admin-only (access.admin_only).
        return ADMIN if key == "hass_user" else default

    async def json(self):
        return self._body


def test_calibration_hold_blocks_solve_apply_reset_auto_and_releases(tmp_path, monkeypatch):
    hass = make_hass(tmp_path)
    api = cal_mod.BPSCalibrationAPI()

    async def post(body):
        res = await api.post(_CalReq(hass, body))
        return res.status, res.json_body

    async def main():
        await cal_mod.async_hold_auto_calibration(hass, "robot survey")
        cal = cal_mod.get_calibration_state(hass)
        assert cal_mod._status_payload(cal)["hold"]["by"] == "robot survey"
        for body in ({"action": "start", "floor": "F"}, {"action": "apply"}, {"action": "reset"},
                     {"action": "auto", "enabled": True}, {"action": "auto", "enabled": False}):
            status, res = await post(body)
            assert status == 400 and res["error"] == "Calibration is paused while the robot survey runs."
        cal["mode"] = "auto"                            # cancel in auto mode = turning auto off
        assert (await post({"action": "cancel"}))[0] == 400
        cal["mode"] = "off"

        # An auto apply that reaches the lock after the hold: skipped, layout untouched.
        async def must_not_read(_hass):
            raise AssertionError("read the layout while held")
        monkeypatch.setattr(cal_mod, "_read_coords", must_not_read)
        await cal_mod._auto_solve_and_apply_locked(hass, cal)

        # The auto loop keeps sampling but doesn't solve while held; the solve
        # that was due runs once the hold is gone.
        clock = [0.0]
        monkeypatch.setattr(cal_mod, "time", types.SimpleNamespace(time=lambda: clock[0]))
        dumps, solves = [], []
        real_sleep = asyncio.sleep

        async def fast_sleep(_s):
            await real_sleep(0)
        monkeypatch.setattr(cal_mod.asyncio, "sleep", fast_sleep)

        async def dump(_hass):
            dumps.append(clock[0])
            clock[0] += 1000.0
            if len(dumps) == 3:
                cal_mod.release_auto_calibration_hold(hass, "someone else")   # not theirs to lift
            if len(dumps) == 4:
                cal_mod.release_auto_calibration_hold(hass, "robot survey")
            if len(dumps) == 6:
                raise asyncio.CancelledError()
            return {}

        async def solve(_hass, _cal):
            solves.append(clock[0])

        async def nothing(*a):
            return None
        monkeypatch.setattr(cal_mod, "_dump_devices", dump)
        monkeypatch.setattr(cal_mod, "_ingest_dump", lambda cal, dump: None)
        monkeypatch.setattr(cal_mod, "_auto_solve_and_apply", solve)
        monkeypatch.setattr(cal_mod, "save_calibration_state", nothing)
        with pytest.raises(asyncio.CancelledError):
            await cal_mod._auto_loop(hass, cal)
        assert len(dumps) == 6                          # sampling went on
        # Every pass was due (1000 s apart); none solved until the release
        # during the 4th, then each did.
        assert solves == [4000.0, 5000.0]
        assert cal_mod.calibration_hold(hass) is None
        assert cal_mod._status_payload(cal)["hold"] is None
        cal_mod.release_auto_calibration_hold(hass, "robot survey")   # twice is fine
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# The panel's contract: every field frontend/script.js reads, with the type it
# reads it as, in every state the panel can find the survey in
# --------------------------------------------------------------------------- #
class Maybe:
    """null, or the spec."""

    def __init__(self, spec):
        self.spec = spec


class Each:
    """An object of any keys, every value the spec (aliases, ratios)."""

    def __init__(self, spec):
        self.spec = spec


def conforms(value, spec, path="$"):
    """Assert value carries every key of spec, with its type. Leaf specs:
    "num", "int", "str", "bool", "pt" ([x, y] of numbers); a trailing "?"
    allows null. Keys spec doesn't name are not checked (extras are fine)."""
    if isinstance(spec, Maybe):
        if value is not None:
            conforms(value, spec.spec, path)
    elif isinstance(spec, Each):
        assert isinstance(value, dict), f"{path} is {value!r}"
        for key, item in value.items():
            assert isinstance(key, str)
            conforms(item, spec.spec, f"{path}.{key}")
    elif isinstance(spec, dict):
        assert isinstance(value, dict), f"{path} is {value!r}"
        for key, sub in spec.items():
            assert key in value, f"{path} has no {key!r}: {sorted(value)}"
            conforms(value[key], sub, f"{path}.{key}")
    elif isinstance(spec, list):
        assert isinstance(value, list), f"{path} is {value!r}"
        for i, item in enumerate(value):
            conforms(item, spec[0], f"{path}[{i}]")
    else:
        kind = spec.rstrip("?")
        if value is None:
            assert spec.endswith("?"), f"{path} is null"
            return
        if kind == "num":
            assert isinstance(value, (int, float)) and not isinstance(value, bool) \
                and math.isfinite(value), f"{path} = {value!r}"
        elif kind == "int":
            assert isinstance(value, int) and not isinstance(value, bool), f"{path} = {value!r}"
        elif kind == "pt":
            assert isinstance(value, list) and len(value) == 2, f"{path} = {value!r}"
            for i, c in enumerate(value):
                conforms(c, "num", f"{path}[{i}]")
        else:
            assert isinstance(value, {"str": str, "bool": bool}[kind]), f"{path} = {value!r}"


COUNTS = {"kept": "int", "invalid": "int", "rejected": "int"}
PANEL_STOP = {"label": "str", "truth_px": "pt", "fix_px": "pt?", "error_m": "num?",
              "floor_ok": "bool?", "zone_ok": "bool?", "zone_truth": "str?",
              "zone_reported": "str?", "valid": "bool", "reason": "str?", "outcome": "str",
              "single_read": "bool"}
PANEL_STATUS = {
    "state": "str", "is_admin": "bool",
    "settings": {"vacuum": "str?", "map_entity": "str?", "tracker": "str?", "floor": "str?"},
    "candidates": {
        "vacuums": [{"entity_id": "str", "name": "str", "status": "str?", "battery": "num?",
                     "maps": [{"entity_id": "str", "name": "str", "selected": "bool"}]}],
        "trackers": [{"ent": "str", "height": "num?"}],
        "floors": ["str"],
    },
    "registration": Maybe({
        "floor": "str", "created": "num", "a": "pt", "b": "pt", "flip": "bool", "rms_m": "num",
        "rotation_deg": "num", "scale_ratio": "num?", "px_per_m": "num", "floor_scale": "num",
        "fixed_scale": "bool", "rotation_set": "bool", "scale_set": "bool",
        "fit_free": Maybe({"rotation_deg": "num", "scale_ratio": "num?", "rms_m": "num"}),
        "problems": ["str"],
        "pairs": [{"name": "str", "residual_m": "num", "loo_m": "num?"}],
        "rooms_px": [{"name": "str", "zone": "str?", "poly": ["pt"], "matched": "bool"}],
    }),
    "pins": [{"mm": "pt", "px": "pt"}],
    "aliases": Each("str"),
    "fit": {"rotation_deg": "num?", "scale": "num?"},
    "plan": Maybe({"created": "num", "targets": [{"label": "str", "px": "pt"}], "disabled": ["str"],
                   "dock_px": "pt?", "dock_mm": "pt?", "tour_m": "num",
                   "skipped": [{"zone": "str", "why": "str"}]}),
    "calibration_hold": "bool",
    "interrupted": Maybe({"started": "num?", "vacuum": "str?", "reason": "str?"}),
    "run": Maybe({
        "label": "str?", "index": "int", "total": "int", "targets": ["str"], "phase": "str",
        "tracker": "str",
        "floor": "str", "started": "num", "ended": "str?", "changed_mid_run": "bool",
        "counts": COUNTS, "log": [{"t": "num", "msg": "str"}],
        "robot": {"status": "str?", "battery": "num?", "px": "pt?", "read_at": "num?"},
        "tag": {"px": "pt?", "floor": "str?", "zone": "str?", "updated": "num?"},
        "stops": [PANEL_STOP],
    }),
    "runs": [{"id": "str", "started": "num", "ended": "str?", "kept": "int", "stops": "int",
              "error_median": "num?", "error_p90": "num?", "zone_accuracy": "num?"}],
}
# GET ?run=<id>: the Results card's tables. The summary is the run tracker's
# own (score_stops' per-tracker summary), not keyed by tracker.
PANEL_RUN_DETAIL = {
    "id": "str", "tracker": "str", "ended": "str", "changed_mid_run": "bool", "counts": COUNTS,
    "stops": [PANEL_STOP], "unlinked": ["str"], "misread": ["str"],
    "summary": {"error_median": "num?", "error_p90": "num?", "zone_accuracy": "num?",
                "wrong_floor_stops": "int",
                "ratios": Each({"ratio": "num", "db": "num", "applied_db": "num", "stops": "int",
                                "height_known": "bool"})},
}


def wire(body):
    """What the browser's JSON.parse gets: no NaN, tuples as arrays."""
    return json.loads(json.dumps(body, allow_nan=False))


def panel_status(body, state):
    body = wire(body)
    conforms(body, PANEL_STATUS)
    assert body["state"] == state
    for pair in (body["registration"] or {}).get("pairs") or []:
        # The panel tells room pairs (a robot room's name) from pins (none).
        assert "room" not in pair or isinstance(pair["room"], str)
    for room in (body["registration"] or {}).get("rooms_px") or []:
        assert len(room["poly"]) == 4
    return body


def test_every_field_the_panel_reads_through_a_whole_survey(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        cal_api = cal_mod.BPSCalibrationAPI()

        async def cal_status():
            return wire((await cal_api.get(_CalReq(env.hass, None))).json_body)

        # Nothing set up yet, as an administrator and as anyone else.
        panel_status((await env.get())[1], "idle")
        assert panel_status((await env.get(user=USER))[1], "idle")["is_admin"] is False
        assert (await cal_status())["hold"] is None

        # Set up: settings, line-up, plan; a pin; a spot left out and back.
        body = panel_status(await env.ready(), "idle")
        assert body["registration"]["rooms_px"] and body["plan"]["targets"]
        assert body["plan"]["dock_px"] is not None
        status, body = await env.post("pin", px=[280, 480])
        assert status == 200
        body = panel_status(body, "idle")
        # A pin refits, and spots picked through the old fit go with it.
        assert body["pins"] and body["plan"] is None
        status, body = await env.post("plan", per_room=1)
        assert status == 200 and panel_status(body, "idle")["plan"]["targets"]
        status, body = await env.post("spot", label="kitchen-1", enabled=False)
        assert panel_status(body, "idle")["plan"]["disabled"] == ["kitchen-1"]
        await env.post("spot", label="kitchen-1", enabled=True)

        # The settings card sends only what changed: a tag alone keeps the fit.
        status, body = await env.post("settings", tracker=TRACKER)
        assert status == 200 and panel_status(body, "idle")["registration"] is not None

        # Check: {ok, problems, notes}, with the same body start takes.
        drive = {"max_spots": 2, "dwell": 60, "revisit": False, "ignore_dock_error": False,
                 "allow_night": False}
        status, res = await env.post("preflight", tracker=TRACKER, **drive)
        assert status == 200
        conforms(wire(res), {"ok": "bool", "problems": ["str"], "warnings": ["str"],
                             "notes": ["str"]})
        assert res["ok"] is True and "state" not in res     # the panel tells it from a status
        assert any("2 spot(s), about 5 minutes" in n
                   and "If it's still going after 21 minutes, it's sent home" in n
                   for n in res["notes"]), res["notes"]
        # A refused start: the panel lists the problems and notes.
        env.world.status = "idle"
        env.world.publish_states()
        status, res = await env.post("start", **drive)
        assert status == 400
        conforms(wire(res), {"error": "str", "problems": ["str"], "warnings": ["str"],
                             "notes": ["str"]})
        env.world.status = "charging"
        env.world.publish_states()
        # A non-admin's refusal is a 400 with the code (never 401/403).
        status, res = await env.post("start", user=USER, **drive)
        assert status == 400 and res["code"] == "admin_required" and isinstance(res["error"], str)

        # Running: live stops scored as they come; the calibration tab sees the hold.
        status, body = await env.post("start", **drive)
        assert status == 200
        panel_status(body, "running")
        assert (await cal_status())["hold"]["since"] > 1e9    # epoch seconds: the panel shows a time
        await run_until(lambda: env.mgr.run["stops"]
                        and env.mgr.run["stops"][0]["error_m"] is not None)
        body = panel_status((await env.get())[1], "running")
        run = body["run"]
        assert body["calibration_hold"] is True and run["total"] == 2 and run["log"]
        assert run["robot"]["px"] is not None and run["tag"]["px"] is not None
        assert run["stops"][0]["fix_px"] is not None and run["stops"][0]["floor_ok"] is True
        assert body["runs"] == []
        await env.mgr.task

        # Done: the run stays on show, and is the first of the results.
        body = panel_status((await env.get())[1], "idle")
        assert body["run"]["ended"] == "all spots done" and body["calibration_hold"] is False
        assert (await cal_status())["hold"] is None
        run_id = body["runs"][0]["id"]
        status, detail = await env.get(run=run_id)
        assert status == 200
        detail = wire(detail)
        conforms(detail, PANEL_RUN_DETAIL)
        assert detail["summary"]["ratios"] and len(detail["stops"]) == 2
        status, raw = await env.get(run=run_id, raw="1")
        assert status == 200 and {"header", "stops", "fixes", "sensors"} <= set(wire(raw))

        # Stopping: Stop from the panel, by anyone.
        status, body = await env.post("start", **drive)
        assert status == 200
        await run_until(lambda: env.world.status == "going_to_target")
        status, body = await env.post("stop", user=USER)
        assert status == 200 and panel_status(body, "stopping")["is_admin"] is False
        await env.mgr.task
        body = panel_status((await env.get())[1], "idle")
        assert body["run"]["ended"] == "stopped from the panel" and len(body["runs"]) == 2

        # Cut off (an unload): the Drive card's "cut off" box, with why.
        status, body = await env.post("start", **drive)
        assert status == 200
        await run_until(lambda: env.world.status == "going_to_target")
        await survey.async_shutdown_survey(env.hass, "BPS was unloaded or reloaded")
        body = panel_status((await env.get())[1], "idle")
        assert body["interrupted"]["reason"] == "BPS was unloaded or reloaded"
        assert body["interrupted"]["started"] == body["run"]["started"]
        status, body = await env.post("dismiss")
        assert panel_status(body, "idle")["interrupted"] is None

        # Deleting a run answers with the status too.
        status, body = await env.post("delete_run", id=run_id)
        assert status == 200 and run_id not in [r["id"] for r in panel_status(body, "idle")["runs"]]
    asyncio.run(main())


def test_the_panels_settings_bodies_carry_only_what_changed(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        # A floor renamed in Map & Setup since: the saved name stays (the
        # panel then shows its floor picker, even for one floor), and a
        # change of anything else is not refused because of it.
        env.mgr.data["settings"]["floor"] = "Old name"
        status, body = await env.get()
        assert body["settings"]["floor"] == "Old name" and body["candidates"]["floors"] == ["F"]
        status, body = await env.post("settings", tracker="phone")
        assert status == 200 and body["settings"]["tracker"] == "phone"
        status, body = await env.post("settings", floor="F")
        assert status == 200 and body["settings"]["floor"] == "F"
        # Another robot alone: its map follows the robot's current one.
        status, body = await env.post("settings", vacuum="")
        assert status == 200 and body["settings"]["vacuum"] == VAC   # the only one, by default
        assert body["settings"]["map_entity"] == MAP_EID and env.stored()["settings"]["map_entity"] is None
        # A map picked by hand comes with its robot, and is checked against its maps.
        status, body = await env.post("settings", vacuum=VAC, map_entity=UPSTAIRS_EID)
        assert status == 200 and body["settings"]["map_entity"] == UPSTAIRS_EID
    asyncio.run(main())


def test_the_panel_speaks_the_backends_actions_and_limits():
    """The panel's side of the contract, read from its source: the actions it
    POSTs, and the numbers it mirrors from the backend for its own checks."""
    frontend = Path(bps.__file__).parent / "frontend"
    js = (frontend / "script.js").read_text(encoding="utf-8")
    block = js[js.index("var surveyReady = false;"):js.index("surveyReady = true;")]
    assert set(re.findall(r'action:\s*"(\w+)"', block)) == set(survey.ACTIONS)
    assert f"'{survey.BPSSurveyAPI.url}'" in block
    mirrored = dict(re.findall(r"const (SURVEY_\w+_S) = (\d+);", block))
    assert float(mirrored["SURVEY_MIN_DWELL_S"]) == survey.DWELL_MIN_S
    assert float(mirrored["SURVEY_DEFAULT_DWELL_S"]) == core.SURVEY_DWELL_S
    html = (frontend / "index.html").read_text(encoding="utf-8")
    dwell = re.search(r'<input[^>]*id="surveyDwell"[^>]*>', html).group(0)
    assert f'min="{survey.DWELL_MIN_S:g}"' in dwell and f'max="{survey.DWELL_MAX_S:g}"' in dwell
    # The Scale hold: the field's range and the panel's own check are the core's.
    scale = re.search(r'<input[^>]*id="surveyScale"[^>]*>', html).group(0)
    assert f'min="{core.SCALE_RATIO_MIN:g}"' in scale and f'max="{core.SCALE_RATIO_MAX:g}"' in scale
    lo, hi = re.search(r'read\(surveyScaleIn, "Scale", ([\d.]+), ([\d.]+)\)', block).groups()
    assert (float(lo), float(hi)) == (core.SCALE_RATIO_MIN, core.SCALE_RATIO_MAX)
    # A step from an empty field starts at the fitted value rounded to the
    # field's own step: the panel's decimals are the fields' steps.
    for field, key in (("surveyRotation", "rotation_deg"), ("surveyScale", "scale")):
        step = re.search(r'step="([\d.]+)"', re.search(rf'<input[^>]*id="{field}"[^>]*>', html).group(0))
        digits = re.search(rf'key: "{key}", digits: (\d+)', block)
        assert float(step.group(1)) == 10 ** -int(digits.group(1)), field
    # The fields the receiver check and the single-read stops add, as the panel reads them.
    for pattern in (r"\bchk\.warnings\b", r"\bdetail\.unlinked\b", r"\bdetail\.misread\b",
                    r"\bs\.single_read\b",
                    r"warnings:\s*Array\.isArray\(d\.warnings\)"):
        assert re.search(pattern, js), pattern
    # The preflight's waivers are named after the panel's own tick boxes.
    for _cli, panel in survey._PANEL_WORDING:
        for label in re.findall(r'"([^"]+)"', panel):
            assert f"<span>{label}</span>" in html


# --------------------------------------------------------------------------- #
# The run file holds the tracking loop's own inputs
# --------------------------------------------------------------------------- #
def _drive_sync(coro):
    """Run update_receiver_radii to the end right here: it never awaits."""
    try:
        coro.send(None)
    except StopIteration:
        return
    raise AssertionError("update_receiver_radii awaited")


def test_a_run_records_what_the_tracking_loop_read(tmp_path, monkeypatch):
    """The real update_receiver_radii runs with every simulated fix, as the
    loop does: the run file gets its inputs inside the stop windows, the hook
    is gone afterwards, the log is let go once written, and a layout saved
    mid-run is recorded and flagged."""
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        env.hass.states.set("sensor.tag_distance_to_probe_a", "2.0", unit_of_measurement="m")
        env.hass.states.set("sensor.tag_distance_to_probe_b", "3.0", unit_of_measurement="m")
        monkeypatch.setattr(bps, "time", types.SimpleNamespace(time=env.world.ha_now))
        real_fix, fixes = env.world._fix, []

        saved = []

        def fix():
            real_fix()
            fixes.append(1)
            if len(fixes) == 120:          # a panel save: probe_b moved
                moved = copy.deepcopy(bps.get_bps_data(env.hass))
                moved["floor"][0]["receivers"][1]["cords"]["x"] += 25
                env.hass.data["bps"]["layout"] = moved
                saved.append(env.world.ha_now())
            source = bps.get_bps_data(env.hass)
            _drive_sync(bps.update_receiver_radii(
                env.hass, {"entity": TRACKER, "data": copy.deepcopy(source), "source": source}))
        env.world._fix = fix
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        assert callable(env.hass.data["bps"][SURVEY_CAPTURE_KEY].get(TRACKER))
        recorder = env.mgr.run["recorder"]
        held = weakref.ref(recorder.inputs)
        x0 = bps.get_bps_data(env.hass)["floor"][0]["receivers"][1]["cords"]["x"]
        await env.mgr.task
        assert not env.hass.data["bps"].get(SURVEY_CAPTURE_KEY)
        gc.collect()
        assert held() is None                               # let go once written
        status, raw = await env.get(run=body["run"]["id"], raw="1")
        assert status == 200 and raw["version"] == 2
        inp = raw["inputs"]
        assert inp["ent"] == TRACKER and set(inp["receivers"]) == {"probe_a", "probe_b"}
        assert len(inp["cycles"]) > 60
        windows = [(s["t0"] - 30, s["t1"] + 5) for s in raw["stops"]]
        assert all(any(lo <= c["t"] <= hi for lo, hi in windows) for c in inp["cycles"])
        with_layout = [c for c in inp["cycles"] if "layout" in c]
        assert len(with_layout) == 2 and with_layout[0] is inp["cycles"][0]
        rx = with_layout[1]["layout"]["floors"]["F"]["receivers"]["probe_b"]
        assert rx["x"] == x0 + 25
        i = inp["cycles"].index(with_layout[1])
        assert all(c["t"] < saved[0] for c in inp["cycles"][:i])
        assert all(c["t"] >= saved[0] for c in inp["cycles"][i:])
        assert raw["end"]["layout_changed_mid_run"] is True
        assert raw["end"]["changed_mid_run"] is False           # corrections didn't change

        # A run with nothing saved says so; a run file gone is a 404.
        env.world._fix = real_fix
        env.world.advance(5)
        status, body = await env.post("start", max_spots=1, dwell=60)
        assert status == 200, body
        await env.mgr.task
        status, raw = await env.get(run=body["run"]["id"], raw="1")
        assert status == 200 and raw["end"]["layout_changed_mid_run"] is False
        os.remove(env.mgr._raw_path(body["run"]["id"]))
        status, res = await env.get(run=body["run"]["id"], raw="1")
        assert status == 404, res
    asyncio.run(main())


def test_shutdown_unhooks_a_recording_whose_run_never_started(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        recorder = survey.SurveyRecorder(env.hass, TRACKER, {})
        recorder.start()
        recorder.task.cancel()
        env.mgr.run, env.mgr.task = {"recorder": recorder}, None
        assert env.hass.data["bps"][SURVEY_CAPTURE_KEY].get(TRACKER)
        await survey.async_shutdown_survey(env.hass)
        assert not env.hass.data["bps"][SURVEY_CAPTURE_KEY]
    asyncio.run(main())


# --------------------------------------------------------------------------- #
# The run's time limit follows the plan
# --------------------------------------------------------------------------- #
def test_the_run_stops_at_the_limit_worked_out_for_its_plan(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        # Two spots at 60 s: 2 * 180 s + 15 min = 21 minutes, recorded.
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        await env.mgr.task
        raw = await env.mgr.async_read_raw(body["run"]["id"])
        assert raw["header"]["time_limit_min"] == 21.0
        assert raw["end"]["ended"] == "all spots done"
        # A limit the first spot alone overruns: the second is never driven to.
        monkeypatch.setattr(core, "SURVEY_STOP_ALLOW_S", -59.0)
        monkeypatch.setattr(core, "SURVEY_LIMIT_SLACK_MIN", 0.0)
        env.world.advance(5)
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        await env.mgr.task
        raw = await env.mgr.async_read_raw(body["run"]["id"])
        assert raw["header"]["time_limit_min"] == 1.0
        assert raw["end"]["ended"] == "the 1-minute limit" and raw["end"]["counts"]["kept"] == 1
    asyncio.run(main())


def test_new_spots_keep_away_from_the_listed_runs_stops(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        body = await env.ready()                         # new_spots not sent: as before
        same = {t["label"]: t["px"] for t in body["plan"]["targets"]}
        assert body["plan"]["earlier_px"] == []
        assert all(t["near_m"] is None and t["new"] is True for t in body["plan"]["targets"])
        kitchen = same["kitchen-1"]
        env.mgr.data["runs"] = [
            {"id": "20261222-134956", "floor": "F", "stops": [
                {"label": "kitchen-1", "valid": True, "truth_px": [kitchen[0] + 4, kitchen[1]]},
                {"label": "salon-1", "valid": False, "truth_px": same["salon-1"]},   # not kept
                {"label": "hall-1", "valid": True, "truth_px": None},                 # never read
                {"label": "hall-1", "valid": "yes", "truth_px": same["hall-1"]},      # malformed
                "junk"]},
            {"id": "20261221-001129", "floor": "G", "stops": [               # another floor
                {"label": "hall-1", "valid": True, "truth_px": same["hall-1"]}]},
        ]
        status, body = await env.post("plan", per_room=1, new_spots=True)
        assert status == 200, body
        plan = body["plan"]
        assert plan["earlier_px"] == [[kitchen[0] + 4, kitchen[1]]]
        by = {t["label"]: t for t in plan["targets"]}
        assert set(by) == set(same)
        k = by["kitchen-1"]
        assert k["new"] is True and k["near_m"] >= core.SURVEY_NEW_SPOT_M
        assert math.hypot(k["px"][0] - kitchen[0] - 4, k["px"][1] - kitchen[1]) / SCALE >= 1.0
        # The rooms with no earlier stop keep their spots.
        assert by["salon-1"]["px"] == same["salon-1"] and by["hall-1"]["px"] == same["hall-1"]
        assert env.stored()["plan"]["earlier_px"] == plan["earlier_px"]
        # Off again: the same spots as before, whatever the earlier runs.
        status, body = await env.post("plan", per_room=1, new_spots=False)
        assert status == 200 and body["plan"]["earlier_px"] == []
        assert {t["label"]: t["px"] for t in body["plan"]["targets"]} == same
        status, body = await env.post("plan", per_room=1, new_spots="yes")
        assert status == 400 and "new_spots" in body["error"]
    asyncio.run(main())


def test_the_panel_says_when_the_cap_cuts_a_plan_short():
    assert survey._limit_note(21.0, 2, 60) == (
        "If it's still going after 21 minutes, it's sent home after the spot it's on.")
    assert survey._limit_note(187.0, 43, 120).startswith("If it's still going after 3 h 07 min")
    assert survey._limit_note(360.0, 200, 600) == (
        "No new spot is started after 6 hours, whatever the plan, so it may be sent home before "
        'the last spots: set "Only the first N spots" to make it shorter.')
    # Cut short by the night, not the cap: preflight's own note says why.
    assert survey._limit_note(60.0, 200, 600).startswith("If it's still going after 60 minutes")
    assert [survey._duration(m) for m in (1, 21, 119, 120, 187, 360)] == [
        "1 minute", "21 minutes", "119 minutes", "2 hours", "3 h 07 min", "6 hours"]


def test_the_cap_and_the_night_reach_the_run(tmp_path, monkeypatch):
    async def main():
        env = Env(tmp_path, monkeypatch)
        await env.setup()
        await env.ready()
        monkeypatch.setattr(core, "SURVEY_STOP_ALLOW_S", 12000.0)     # uncapped: 417 minutes
        status, res = await env.post("preflight", max_spots=2, dwell=60)
        assert status == 200 and any("No new spot is started after 6 hours" in n
                                     for n in res["notes"]), res["notes"]
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        assert env.mgr.run["header"]["time_limit_min"] == 360.0
        await env.mgr.task
        # Started at 21:50 without "Allow at night": no new spot after 22:00
        # (the plan's own limit is 21 minutes).
        monkeypatch.setattr(core, "SURVEY_STOP_ALLOW_S", 120.0)
        evening = NOON.replace(hour=21, minute=50)
        monkeypatch.setattr(survey.dt_util, "now", lambda: evening)
        env.world.advance(5)
        status, res = await env.post("preflight", max_spots=2, dwell=60)
        assert res["ok"] is True and any(
            'no new spot is started after 22:00, 10 minutes from now (tick "Allow at night" to go '
            'on)' in n for n in res["notes"]), res
        status, body = await env.post("start", max_spots=2, dwell=60)
        assert status == 200, body
        assert env.mgr.run["header"]["time_limit_min"] == 10.0
        await env.mgr.task
    asyncio.run(main())

