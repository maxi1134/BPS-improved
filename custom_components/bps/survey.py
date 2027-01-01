"""The robot survey, run inside BPS: the panel's Robot survey tab.

Everything `tools/bps_eval.py` does with the robot - line its map up with a
floor plan, plan spots, drive it from spot to spot and score BPS against
where it actually stopped - runs here, in-process, driven from the panel, with
no token and no command line. The pure parts (the fits, the plan, the drive
loop, the scoring) live in survey_core and are shared with the CLI; this
module is their Home Assistant side:

* discovery: the Roborock vacuums HA can send to a spot, their status
  sensors and map images, found through the entity registry, not by name;
* HassRobotLink: survey_core's async robot link, over HA's own services;
* SurveyRecorder: BPS's published fixes for the tag, sampled in memory;
* SurveyManager: settings, registration, plan, the run and its results,
  persisted in the bps_survey Store (runs' raw windows in .storage files);
* BPSSurveyAPI: the panel's one endpoint, /api/bps/survey.

For the length of a run the survey holds auto calibration (see
calibration.async_hold_auto_calibration), so every stop is scored under one
set of corrections. It never touches the persisted auto-calibration flag.
"""
import array
import asyncio
import collections
import copy
import functools
import hashlib
import json
import logging
import math
import numbers
import os
import re
import time
from types import SimpleNamespace

from aiohttp import web
import voluptuous as vol
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import Context, HassJob
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from . import links as links_mod
from . import robot_calibration as robot_cal
from . import floor_edit
from . import survey_core as core
from .access import is_admin
from .calibration import (
    _normalize,
    async_hold_auto_calibration,
    calibration_hold,
    release_auto_calibration_hold,
)
from .const import DOMAIN, SURVEY_CAPTURE_KEY
from .storage import get_bps_data, load_survey, save_survey

_LOGGER = logging.getLogger(__name__)

HOLD_BY = "robot survey"
SURVEY_TAG_HEIGHT_M = 0.1     # the tag lies flat on top of the robot
POSITION_TIMEOUT_S = 30.0     # a position read is a cloud map fetch (10 s RPC + refresh)
START_READ_BUDGET_S = 30.0    # the dock read a Start waits on: two tries, 20 s apart
GOTO_TIMEOUT_S = 45.0         # local, then MQTT, 10 s each, plus the entity's refresh
COMMAND_TIMEOUT_S = 30.0      # vacuum.stop / vacuum.return_to_base
SHUTDOWN_WAIT_S = 15.0        # unload/shutdown waits this long for the quick send-home
SLEEP_SLICE_S = 0.25          # how soon a Stop from the panel is noticed
RECORD_INTERVAL_S = 1.0       # BPS publishes about once a second
SENSOR_INTERVAL_S = 5.0
RAW_BEFORE_S = 30.0           # a stop's raw window: [t0 - this, t1 + RAW_AFTER_S]
RAW_AFTER_S = 5.0
MAX_RUNS = 10
LOG_LINES = 100
CANDIDATES_TTL_S = 10.0       # the panel polls every 2 s during a run
# The core settles STOP_SETTLE_S (30 s) at each stop before it counts fixes,
# and needs SURVEY_MIN_FIXES of them after that: a 30 s dwell would leave no
# listening time at all, and every stop would come back "tag not heard".
DWELL_MIN_S = 60.0
DWELL_MAX_S = 600.0
RUNS_DIRNAME = "bps_survey_runs"
_RUN_ID_RE = re.compile(r"^\d{8}-\d{6}(?:-\d+)?$")
# drive_survey announces each spot as "[i/N] label (zone)".
_TARGET_LINE_RE = re.compile(r"^\[(\d+)/(\d+)\]\s+(\S+)")

ACTIONS = ("settings", "register", "pin", "unpin", "plan", "spot", "preflight", "start",
           "stop", "home", "dismiss", "delete_run", "calibrate_check", "calibrate_undo",
           "calibrate_enable", "schedule", "forget_places")
# Robot calibration's own (robot_calibration.py): not queued behind the
# survey's lock, which a check (seconds in the executor) has no need of.
_CALIBRATE_ACTIONS = ("calibrate_check", "calibrate_undo", "calibrate_enable")
# Stopping a run and sending the robot home are safety actions: any logged-in
# user may. Everything else drives or reconfigures the robot.
ANYONE_ACTIONS = ("stop", "home")
# HTTP 400 with code admin_required, not access.denied()'s marked 403: this
# route decides per action (anyone may Stop or send home), so it can't use
# @admin_only. The tab toasts `error` and takes its non-admin notes from
# status.is_admin. The admin test is access.is_admin, like every other route.
ADMIN_REQUIRED = {"error": "Only an administrator can drive the robot.", "code": "admin_required"}

# role -> (domain, Roborock entity key). Every Roborock entity's unique_id is
# f"{key}_{duid_slug}" and the vacuum's own is the duid_slug, so these resolve
# through the registry whatever the user renamed them to.
_ROLE_KEYS = {
    "status": ("sensor", "status"),
    "battery": ("sensor", "battery"),
    "error": ("sensor", "vacuum_error"),
    "dock_error": ("sensor", "dock_error"),
    "cleaning": ("binary_sensor", "in_cleaning"),
    "mop_drying": ("binary_sensor", "dry_status"),
}
_ROOM_FIELDS = ("x0", "y0", "x1", "y1", "name", "number")
# survey_core's preflight speaks the CLI's flags; the panel has tick boxes.
_PANEL_WORDING = (
    ("(sort it out, or --ignore-dock-error)", '(sort it out, or tick "Ignore the dock error" under Drive)'),
    ("--allow-night to run anyway", 'tick "Allow at night" to run anyway'),
    ("(--allow-night to go on)", '(tick "Allow at night" to go on)'),
    ("(or --allow-autocal)", ""),
)


class SurveyError(Exception):
    """A refusal the panel shows as is: HTTP 400 {"error": message, ...extra}."""

    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra

    def payload(self):
        return {"error": str(self), **self.extra}


# The CLI refuses to write such a fit without --force; the panel keeps it
# (its pins and rooms are worth showing) but plans and drives nothing from it.
_UNSOUND_FIT = ("The map line-up doesn't hold up, so spots planned from it could land in the "
                "wrong place: check the room matches, add a pin, or fix the floor's scale. ")


class _NoFit(SurveyError):
    """Too few rooms and pins match to fit the maps at all."""


class _HoldNoFit(SurveyError):
    """The rotation held turns the map the wrong way round: the rooms fit,
    just not at that angle (core.HeldRotationError)."""


class RobotCommandError(Exception):
    """A command the robot didn't get: the vacuum is unavailable, or the
    service call timed out. The driver treats it like any failed call."""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _xy(value):
    """A copy of an [x, y] pair as plain floats, or None."""
    if isinstance(value, (list, tuple)) and len(value) >= 2 and _is_num(value[0]) and _is_num(value[1]):
        return [float(value[0]), float(value[1])]
    return None


def _json_safe(value):
    """A JSON-ready deep copy: tuples to lists, numpy scalars to Python ones,
    NaN/inf to None. aiohttp's json_response would write NaN, which the
    browser's JSON.parse refuses, and the Store would choke on numpy types."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        value = float(value)
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, collections.deque)):
        return [_json_safe(v) for v in value]
    return str(value)


def _state(hass, entity_id):
    st = hass.states.get(entity_id) if entity_id else None
    return None if st is None else st.state


def _friendly(hass, entity_id, entry=None):
    st = hass.states.get(entity_id)
    name = st.attributes.get("friendly_name") if st is not None else None
    if not name and entry is not None:
        name = getattr(entry, "name", None) or getattr(entry, "original_name", None)
    return str(name) if name else entity_id


def _layout(hass):
    layout = get_bps_data(hass)
    return layout if isinstance(layout, dict) else {}


def _bps_rows(hass):
    """BPS's live per-tracker rows. Read fresh every time: the tracking loop
    swaps the list (stale pruning), so a held reference goes stale."""
    rows = (hass.data.get(DOMAIN) or {}).get("apitricords") or []
    return [r for r in rows if isinstance(r, dict)]


def _bps_row(hass, tracker):
    return next((r for r in _bps_rows(hass) if r.get("ent") == tracker), None)


def _registry_entries(ent_reg):
    try:
        return list(ent_reg.entities.values())
    except Exception:  # noqa: BLE001 - a registry we can't walk finds nothing
        return []


def _domain(entity_id):
    return str(entity_id).split(".", 1)[0]


def _height_note(tracker, tracker_heights):
    """A note when BPS projects this tag's readings for another height than
    the robot carries it at (survey_core's stops say 0.1 m), else None."""
    configured = (tracker_heights or {}).get(tracker)
    if _is_num(configured) and abs(configured - SURVEY_TAG_HEIGHT_M) <= 0.2:
        return None
    assumed = f"{configured:g} m" if _is_num(configured) else \
        f"{core.DEFAULT_TRACKER_HEIGHT_M:g} m (the default)"
    return (f"BPS assumes '{tracker}' is carried at {assumed}, but on the robot it lies at about "
            f"{SURVEY_TAG_HEIGHT_M:g} m. Set its Tracker height to about {SURVEY_TAG_HEIGHT_M:g} m in "
            "Map & Setup first, or BPS projects its readings for the wrong height and the scores "
            "show that.")


# The same refusals for a run nobody started from the panel (an automation,
# the schedule): there's no tick box to point at. bps.start_survey takes
# allow_night and ignore_dock_error; the schedule has its own switch for the
# dock error (it never starts at night).
_UNATTENDED_WORDING = (
    ("(sort it out, or --ignore-dock-error)",
     '(sort it out, or turn on "Start despite a dock error" in the Run by itself card for the '
     "schedule, or give bps.start_survey ignore_dock_error)"),
    ("--allow-night to run anyway", "bps.start_survey with allow_night runs anyway"),
    ("(--allow-night to go on)", "(bps.start_survey with allow_night goes on)"),
    ("(or --allow-autocal)", ""),
)


def _panel_wording(message, table=_PANEL_WORDING):
    for cli, panel in table:
        message = message.replace(cli, panel)
    return " ".join(message.split())


def _number(body, key, default, lo, hi, integer=False):
    value = body.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SurveyError(f"{key} must be a number")
    try:
        # A JSON integer with hundreds of digits parses to an int float() can't
        # take: that is "out of range" too, not a 500.
        value = float(value)
    except OverflowError:
        value = math.inf
    if not math.isfinite(value) or not lo <= value <= hi:
        raise SurveyError(f"{key} must be between {lo:g} and {hi:g}")
    if integer:
        if value != int(value):
            raise SurveyError(f"{key} must be a whole number")
        return int(value)
    return value


def _flag(body, key):
    value = body.get(key, False)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise SurveyError(f"{key} must be true or false")
    return value


def _aliases(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SurveyError("aliases must be an object: {robot room: BPS zone}")
    out = {}
    for room, zone in value.items():
        if not isinstance(room, str) or not (zone is None or isinstance(zone, str)):
            raise SurveyError("aliases must map a robot room name to a BPS zone name")
        if room.strip() and zone and zone.strip():
            out[room.strip()] = zone.strip()
    return out


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
def _vacuum_slug(ent_reg, vacuum):
    entry = ent_reg.async_get(vacuum) if vacuum else None
    if entry is None or getattr(entry, "platform", None) != "roborock":
        return None
    return getattr(entry, "unique_id", None) or None


def robot_entities_for(hass, vacuum, ent_reg=None):
    """role -> entity id for the survey's robot reads. Through the registry
    first (the Roborock unique ids), so a renamed entity is still found; a
    role the registry doesn't know falls back to survey_core's name guess,
    which is what the CLI uses."""
    ent_reg = ent_reg or er.async_get(hass)
    guessed = core.robot_entities(vacuum)
    slug = _vacuum_slug(ent_reg, vacuum)
    out = {}
    for role, (domain, key) in _ROLE_KEYS.items():
        eid = ent_reg.async_get_entity_id(domain, "roborock", f"{key}_{slug}") if slug else None
        out[role] = eid or guessed[role]
    return out


def robot_on_another_map(hass, vacuum, map_entity, ent_reg=None):
    """Where the robot's Roborock selected-map select says it is, when that's
    known and another map than map_entity: that map's image (entity id), or
    its name when BPS has no image of it. None when it's map_entity, or not
    known (no select, unavailable, or a map found by name, which has no
    unique id to compare with).

    A map made or renamed in the Roborock app has no image (by its new name)
    until Home Assistant restarts: it's another map till then. A rename and
    a map deleted for a new one read the same, and a line-up driven on the
    wrong one mixes two maps' millimetres: no guessing which it was."""
    ent_reg = ent_reg or er.async_get(hass)
    slug = _vacuum_slug(ent_reg, vacuum)
    entry = ent_reg.async_get(map_entity) if slug and map_entity else None
    prefix = f"{slug}_custom_map_"
    uid = str(getattr(entry, "unique_id", "") or "")
    if entry is None or not uid.startswith(prefix):     # (only roborock_custom_map's have it)
        return None
    current = _state(hass, ent_reg.async_get_entity_id("select", "roborock", f"selected_map_{slug}"))
    if current in (None, "unknown", "unavailable") or uid == prefix + current:
        return None
    on = next((m["entity_id"] for m in vacuum_maps(hass, vacuum, ent_reg) if m["selected"]), None)
    return on or f"its '{current}' map"


def _robot_maps(hass, vacuum, ent_reg):
    """The robot's maps as its selected-map select and BPS's images have
    them: (prefix, current option or None, options list or None,
    {map name: image registry entry, disabled ones too}), or None for a
    robot that isn't a Roborock."""
    slug = _vacuum_slug(ent_reg, vacuum)
    if not slug:
        return None
    prefix = f"{slug}_custom_map_"
    select = ent_reg.async_get_entity_id("select", "roborock", f"selected_map_{slug}")
    st = hass.states.get(select) if select else None
    current = None if st is None or st.state in ("unknown", "unavailable") else st.state
    options = (st.attributes or {}).get("options") if st is not None else None
    images = {}
    for entry in _registry_entries(ent_reg):
        uid = str(getattr(entry, "unique_id", "") or "")
        if getattr(entry, "platform", None) == "roborock_custom_map" \
                and _domain(entry.entity_id) == "image" and uid.startswith(prefix):
            images[uid[len(prefix):]] = entry
    return prefix, current, options if isinstance(options, list) else None, images


def robot_map_without_image(hass, vacuum, ent_reg=None):
    """The name of the map the robot's select says it's on, when BPS has no
    image of it (none, or disabled): a map new or renamed in the Roborock
    app, until Home Assistant restarts. Else None, and for a robot whose
    maps BPS found by name (no map images of its own: no telling)."""
    ent_reg = ent_reg or er.async_get(hass)
    maps = _robot_maps(hass, vacuum, ent_reg)
    if maps is None or (not maps[3] and vacuum_maps(hass, vacuum, ent_reg)):
        return None
    entry = maps[3].get(maps[1])       # (None when the select isn't known)
    return maps[1] if entry is None or getattr(entry, "disabled_by", None) else None


def robot_map_image_disabled(hass, vacuum, ent_reg=None):
    """Whether BPS's image of the map the robot is on is disabled."""
    maps = _robot_maps(hass, vacuum, ent_reg or er.async_get(hass))
    entry = maps[3].get(maps[1]) if maps is not None and maps[1] is not None else None
    return bool(entry is not None and getattr(entry, "disabled_by", None))


def robot_has_map_images(hass, vacuum, ent_reg=None):
    """Whether the map integration made any image of the robot's maps
    (enabled or not)."""
    maps = _robot_maps(hass, vacuum, ent_reg or er.async_get(hass))
    return bool(maps and maps[3])


def maps_without_image(hass, vacuum, ent_reg=None):
    """The robot's maps (the select's options) BPS has no image entity of at
    all: made or renamed in the Roborock app since Home Assistant started."""
    maps = _robot_maps(hass, vacuum, ent_reg or er.async_get(hass))
    return [] if maps is None else [o for o in maps[2] or [] if o not in maps[3]]


def map_name_gone(hass, vacuum, map_entity, ent_reg=None):
    """Whether map_entity's map is no longer among the robot's maps by its
    name (the select's options): renamed (or deleted) in the Roborock app."""
    ent_reg = ent_reg or er.async_get(hass)
    maps = _robot_maps(hass, vacuum, ent_reg)
    entry = ent_reg.async_get(map_entity) if maps is not None and map_entity else None
    uid = str(getattr(entry, "unique_id", "") or "")
    if entry is None or not uid.startswith(maps[0]):
        return False
    return maps[2] is not None and uid[len(maps[0]):] not in maps[2]


def vacuum_maps(hass, vacuum, ent_reg=None):
    """The vacuum's roborock_custom_map images, [{entity_id, name, selected}].

    They sit on another device than the vacuum since HA's 2026 device split,
    so they are matched on unique id (f"{duid_slug}_custom_map_{map name}"),
    and the one whose name is the Roborock "selected map" select's current
    option is the map the robot is using now."""
    ent_reg = ent_reg or er.async_get(hass)
    slug = _vacuum_slug(ent_reg, vacuum)
    maps = []
    if slug:
        prefix = f"{slug}_custom_map_"
        select = ent_reg.async_get_entity_id("select", "roborock", f"selected_map_{slug}")
        current = _state(hass, select)
        for entry in _registry_entries(ent_reg):
            uid = str(getattr(entry, "unique_id", "") or "")
            if getattr(entry, "platform", None) != "roborock_custom_map" \
                    or _domain(entry.entity_id) != "image" or not uid.startswith(prefix) \
                    or getattr(entry, "disabled_by", None):
                continue
            maps.append({"entity_id": entry.entity_id, "name": _friendly(hass, entry.entity_id, entry),
                         "selected": current not in (None, "unknown", "unavailable")
                         and uid == prefix + current})
    if not maps and vacuum:
        # Nothing in the registry (no roborock_custom_map entries for this
        # robot): image entities named after the vacuum that carry rooms.
        # Not another robot's map image (its unique id names its robot):
        # vacuum.robo_2's images start with image.robo_ too.
        oid = vacuum.split(".", 1)[-1]
        for st in hass.states.async_all("image"):
            if st.entity_id.startswith(f"image.{oid}_") and "rooms" in st.attributes \
                    and getattr(ent_reg.async_get(st.entity_id), "platform", None) != "roborock_custom_map":
                maps.append({"entity_id": st.entity_id, "name": _friendly(hass, st.entity_id),
                             "selected": False})
    return sorted(maps, key=lambda m: m["entity_id"])


def discover_vacuums(hass):
    """Roborock vacuums the survey can drive: only when HA's Roborock
    integration offers both the go-to and the position-read actions."""
    services = hass.services
    if not (services.has_service("roborock", "set_vacuum_goto_position")
            and services.has_service("roborock", "get_vacuum_current_position")):
        return []
    ent_reg = er.async_get(hass)
    out = []
    for entry in sorted(_registry_entries(ent_reg), key=lambda e: e.entity_id):
        if getattr(entry, "platform", None) != "roborock" or _domain(entry.entity_id) != "vacuum" \
                or getattr(entry, "disabled_by", None):
            continue
        vacuum = entry.entity_id
        roles = robot_entities_for(hass, vacuum, ent_reg)
        out.append({"entity_id": vacuum, "name": _friendly(hass, vacuum, entry),
                    "status": _state(hass, roles["status"]),
                    "battery": core._state_number(_state(hass, roles["battery"])),
                    "maps": vacuum_maps(hass, vacuum, ent_reg), "entities": roles})
    return out


def bermuda_distance_sensors(hass, tracker=None):
    """{entity_id: (tracker, receiver)} for Bermuda's own distance sensors,
    optionally one tracker's. The same platform guard as __init__'s
    _bermuda_distance_sensor_ids (which this module can't import: __init__
    imports it), so look-alike sensors from other integrations stay out."""
    ent_reg = er.async_get(hass)
    out = {}
    for st in hass.states.async_all("sensor"):
        eid = st.entity_id
        if "_distance_to_" not in eid:
            continue
        ent, receiver = eid[len("sensor."):].split("_distance_to_", 1)
        if not receiver or (tracker is not None and ent != tracker):
            continue
        entry = ent_reg.async_get(eid)
        if entry is None or getattr(entry, "platform", None) != "bermuda":
            continue
        out[eid] = (ent, receiver)
    return out


def bermuda_distance_entries(hass):
    """Every Bermuda distance sensor in the entity registry, every tracker's,
    enabled or not, as survey_core.receiver_links takes them. The registry,
    not the states: a disabled sensor has no state, and an old-name one is
    only recognisable by its unique_id (or its name)."""
    out = []
    for entry in _registry_entries(er.async_get(hass)):
        eid = getattr(entry, "entity_id", None)
        if not isinstance(eid, str) or not eid.startswith("sensor.") or "_distance_to_" not in eid:
            continue
        if getattr(entry, "platform", None) != "bermuda":
            continue
        st = hass.states.get(eid)
        name = getattr(entry, "original_name", None)
        if not name:
            name = st.attributes.get("friendly_name") if st is not None else None
        disabled = getattr(entry, "disabled_by", None)
        uid = getattr(entry, "unique_id", None)
        name = name if isinstance(name, str) else None
        out.append({"entity_id": eid, "name": name,
                    # As Home Assistant slugs it, so "Køkken" or "Салон" can
                    # be told from a receiver's name.
                    "label_slug": links_mod.label_slug(name),
                    "scanner": core.bermuda_scanner_key(uid), "device": core.bermuda_device_key(uid),
                    "disabled_by": str(getattr(disabled, "value", disabled)) if disabled else None,
                    # False: enabled, but no integration provides it right now
                    # (Home Assistant's restored placeholder: a leftover, or an
                    # offline scanner). None: disabled, so its state says nothing.
                    "live": None if disabled else
                    (st is not None and not st.attributes.get("restored"))})
    return out


def placed_receivers(snap):
    """The receivers BPS solves with: every floor's that has a scale."""
    out = []
    for floor in (snap.get("floors") or {}).values():
        if floor.get("scale"):
            out.extend(floor.get("receivers") or {})
    return out


def every_placed_receiver(snap):
    """Every floor's receivers, scaled or not."""
    out = []
    for floor in (snap.get("floors") or {}).values():
        out.extend(floor.get("receivers") or {})
    return out


def link_warning(link):
    """One survey_core.receiver_links finding, as the panel says it."""
    rx, expected, sensor = link["receiver"], link["expected"], link.get("sensor")
    if link["kind"] == "disabled":
        return (f"{rx}: BPS reads {expected}, which is disabled ({link.get('disabled_by')}), so "
                "this receiver never counts for the tag. Enable it in Settings > Entities.")
    also = " It is disabled too: enable it as well." if link.get("disabled_by") else ""
    if link["kind"] == "renamed":
        return (f"{rx}: BPS reads {expected}, but Bermuda named this tag's sensor for that "
                f"receiver {sensor} (the receiver's old name), so it never counts for the tag. "
                f"Rename that sensor's entity ID to {expected} in Settings > Entities.{also}")
    if link["kind"] == "wrong_scanner":
        if link.get("live"):
            fix = (f"Rename it, then rename {sensor} (this tag's sensor for that receiver) to "
                   f"{expected}, in Settings > Entities.{also}" if sensor else
                   "Rename it in Settings > Entities.")
            return (f"{rx}: BPS reads {expected}, but that sensor is another scanner's (a probe "
                    f"renamed or replaced since): while that probe is on, its distances to the "
                    f"tag are placed at {rx}, and this receiver's own never count. {fix}")
        fix = (f"Rename or delete it, then rename {sensor} (this tag's sensor for that receiver) "
               f"to {expected}, in Settings > Entities.{also}" if sensor else
               "Rename or delete it in Settings > Entities.")
        return (f"{rx}: BPS reads {expected}, but that sensor is another scanner's (left over "
                f"from a renamed or replaced probe), so this receiver never counts for the tag. "
                f"{fix}")
    if link["kind"] == "contested":
        check = "check which probe is at this receiver in the Debugging tab's Receiver linking."
        if link.get("named", True) is False:
            return (f"{rx}: some of the other trackers' sensors named after this receiver read "
                    f"another probe than {expected}, and Bermuda's names for the probes don't say "
                    f"{expected} is this receiver's either, so BPS may be reading another probe "
                    f"here: {check}")
        return (f"{rx}: some of the other trackers' sensors named after this receiver read "
                f"another probe than {expected}. Bermuda's names for the probes say {expected} is the "
                f"right one, but Bermuda can keep a probe's old name after a rename, so {check}")
    if link["kind"] == "dead":
        swap = (f" If this probe's board was replaced instead, Bermuda's sensor for the new one "
                f"is likely {sensor}: rename {expected} out of the way, then rename {sensor} to "
                f"{expected}, in Settings > Entities.{also}" if sensor and sensor != expected
                else "")
        if link.get("offline"):
            return (f"{rx}: BPS reads {expected}, and none of the Bermuda sensors for this "
                    "receiver is working, so it never counts. Is the probe online? Bermuda "
                    "brings them back by itself once it is." + swap)
        return (f"{rx}: BPS reads {expected}, which no integration provides right now, so this "
                "receiver never counts for the tag. Reloading Bermuda may bring it back." + swap)
    if link.get("unmatched"):
        return (f"{rx}: no tracker has a Bermuda sensor named after this receiver, so it never "
                "counts. Check its name in the Debugging tab's Receiver linking.")
    if link.get("offline"):
        return (f"{rx}: none of the Bermuda sensors for this receiver is working, so it never "
                "counts. Is the probe online? Bermuda adds the tag's sensor by itself once it is.")
    return (f"{rx}: Bermuda has no {expected}, so this receiver never counts for the tag (other "
            "trackers have one). Reloading Bermuda may add it.")


def _limit_note(limit, spots, dwell):
    """What the panel says about the run's time limit: `limit`, the one the
    run gets (survey_time_limit, or less to stop before the night)."""
    if limit >= core.SURVEY_LIMIT_CAP_MIN and core.survey_time_limit(spots, dwell, cap=None) > limit:
        return (f"No new spot is started after {_duration(limit)}, whatever the plan, so it may "
                'be sent home before the last spots: set "Only the first N spots" to make it '
                "shorter.")
    return f"If it's still going after {_duration(limit)}, it's sent home after the spot it's on."


def _duration(minutes):
    """90 -> "90 minutes", 150 -> "2 h 30 min", 360 -> "6 hours"."""
    minutes = int(round(minutes))
    if minutes < 120:
        return "1 minute" if minutes == 1 else f"{minutes} minutes"
    h, m = divmod(minutes, 60)
    return f"{h} hours" if not m else f"{h} h {m:02d} min"


def relinked_note(tracker, receiver, sensor, taken=False, kind="other_name"):
    """The panel's note for a receiver read through its probe's identity.
    taken: sensor.<tracker>_distance_to_<receiver> exists (another board's,
    an old or replaced one): it has to go before the names can agree.
    kind: survey_core.identity_link_kind's."""
    expected = f"sensor.{tracker}_distance_to_{receiver}"
    if kind == "new_tracker":
        return (f"{receiver}: Bermuda added the tag again as a new device under the same name, "
                f"and the old device's {expected} kept its name, so the new one's sensor for "
                f"this probe is {sensor}. BPS reads that one, matched by the probe's identity, "
                f"and the receiver counts. To make the names agree, delete the old {expected} in "
                f"Settings > Entities first, then rename {sensor} to {expected}.")
    if kind == "new_board":
        fix = (f"To make the names agree, delete or rename {expected} in Settings > Entities "
               f"first, then rename {sensor} to {expected}." if taken else
               f"Renaming it to {expected} in Settings > Entities makes the names agree.")
        return (f"{receiver}: the probe at {receiver} is a newer board under the same name, so "
                f"Bermuda named the tag's sensor for it {sensor}. BPS reads that one, matched "
                f"by the probe's identity, and the receiver counts. {fix}")
    if taken:
        return (f"{receiver}: the tag's {expected} is another board's (an old or replaced one), "
                f"so BPS reads {sensor}, the sensor for the probe the other trackers hear at "
                f"{receiver}, matched by its identity, and the receiver counts. To make the "
                f"names agree, delete or rename {expected} in Settings > Entities first, then "
                f"rename {sensor} to {expected}.")
    # Which name is the old one, the sensor's or the receiver's, the entity
    # ids can't say: only that they differ.
    return (f"{receiver}: the tag's sensor for this probe goes by another name ({sensor}), "
            "so BPS reads that one, matched by the probe's identity, and the receiver counts. "
            f"Renaming it to {expected} in Settings > Entities makes the names agree.")


def check_lines(links):
    """receiver_links findings as the Check's (warnings, notes). A contested
    receiver whose probe Bermuda's names call the receiver's is read, likely
    from the right probe: a note. One whose probe they don't is likely read
    from another probe: a warning, as a misread one is."""
    warnings, notes = [], []
    for f in links:
        note = f.get("kind") == "contested" and f.get("named", True) is not False
        (notes if note else warnings).append(link_warning(f))
    return warnings, notes


def _split_links(links):
    """Receiver names from receiver_links findings (or a run header's record
    of them): (left out of the solve, read with another probe's distances).
    A wrong_scanner sensor that still works puts its own probe's distances
    at the receiver: that receiver isn't missing from the run, it's wrong."""
    left_out, misread = [], []
    for f in links:
        if not isinstance(f, dict) or not f.get("receiver"):
            continue
        if f.get("kind") == "contested":
            continue   # read, maybe from the right probe: neither
        live_wrong = f.get("kind") == "wrong_scanner" and f.get("live")
        (misread if live_wrong else left_out).append(f["receiver"])
    return left_out, misread


def normalize_rooms(rooms):
    """roborock_custom_map's `rooms` as plain dicts {segment id: {x0, y0, x1,
    y1, name, number}}. In-process the attribute is {int: Room dataclass},
    and those objects are live (the entity renames them on every attribute
    read, and swaps them on a map refresh), so nothing may hold on to them
    or read them off the event loop: copy the fields here, on the loop."""
    if isinstance(rooms, dict):
        items = list(rooms.items())
    elif isinstance(rooms, (list, tuple)):
        items = list(enumerate(rooms))
    else:
        return {}
    out = {}
    for key, room in items:
        fields = {}
        for name in _ROOM_FIELDS:
            value = room.get(name) if isinstance(room, dict) else getattr(room, name, None)
            is_num = isinstance(value, numbers.Real) and not isinstance(value, bool)
            if name == "name":
                value = value if isinstance(value, str) else None
            elif name == "number":
                value = int(value) if is_num and value == int(value) else None
            else:
                value = float(value) if is_num else None
            fields[name] = value
        out[str(key)] = fields
    return out


def map_rooms(hass, map_entity):
    """The map entity's rooms as plain dicts, or None when it has none."""
    st = hass.states.get(map_entity) if map_entity else None
    if st is None:
        return None
    rooms = normalize_rooms(st.attributes.get("rooms"))
    return rooms or None


# --------------------------------------------------------------------------- #
# The robot link (survey_core's async link contract, over HA's services)
# --------------------------------------------------------------------------- #
class HassRobotLink:
    """survey_core's line to the robot, in-process.

    States are plain reads of HA's state machine. Commands are HA service
    calls, blocking, each under its own timeout (HA has none) and with the
    context of the user who started the run, so the logbook says who drove
    the robot. A Stop from the panel is a latch: the next sleep raises
    SurveyAbort("stopped") ONCE and clears it, so the driver's normal ending
    runs and the robot goes home with all the usual patience (raising it
    again would escape from the send-home in the driver's finally).

    clock/wall/pause are seams for the tests' simulated time."""

    def __init__(self, hass, vacuum, entities, context=None, *, clock=time.monotonic,
                 wall=time.time, pause=asyncio.sleep):
        self.hass = hass
        self.vacuum = vacuum
        self.entities = dict(entities)
        self.context = context
        self._clock, self._wall, self._pause = clock, wall, pause
        self._last_read = None
        self._stop_requested = False
        self.goto_pending = False    # survey_core.drive_target's: a go-to may not have set off
        self.last_mm = None          # the last position read, for the panel
        self.last_read_at = None
        self.on_command = None       # callback(name): the panel's phase

    def now(self):
        return self._clock()

    def ha_now(self):
        # In-process, BPS stamps its fixes with time.time() on this very host:
        # no clock offset to measure, unlike over the REST API.
        return self._wall()

    def request_stop(self):
        self._stop_requested = True

    async def sleep(self, seconds):
        end = self._clock() + max(0.0, float(seconds))
        while True:
            if self._stop_requested:
                self._stop_requested = False
                raise core.SurveyAbort("stopped", "stopped from the panel")
            left = end - self._clock()
            if left <= 0:
                return
            await self._pause(min(SLEEP_SLICE_S, left))

    async def state(self, role):
        """An entity's state string, or None when it doesn't exist (or is
        disabled: a disabled entity has no state)."""
        return _state(self.hass, self.entities.get(role))

    async def battery(self):
        return core._state_number(await self.state("battery"))

    def _check_available(self):
        # Entity services silently skip an unavailable entity: no error, no
        # command. The driver must hear that the command went nowhere.
        st = self.hass.states.get(self.vacuum)
        if st is None or st.state == "unavailable":
            raise RobotCommandError(f"{self.vacuum} is unavailable, so Home Assistant would drop "
                                    "the command")

    def _note(self, name):
        if self.on_command is not None:
            try:
                self.on_command(name)
            except Exception:  # noqa: BLE001 - display only
                pass

    async def _call(self, domain, service, data, timeout, response=False):
        # A fresh dict per call: HA merges the target into the one it is given.
        payload = {"entity_id": self.vacuum, **data}
        kwargs = {"blocking": True, "context": self.context}
        if response:
            kwargs["return_response"] = True
        try:
            async with asyncio.timeout(timeout):
                return await self.hass.services.async_call(domain, service, payload, **kwargs)
        except TimeoutError as e:
            raise RobotCommandError(f"{domain}.{service} got no answer in {timeout:.0f} s") from e

    async def position(self):
        if self._last_read is not None:
            # Each read is a cloud map fetch: keep them apart, as the CLI does.
            wait = core.SURVEY_READ_GAP_S - (self.now() - self._last_read)
            if wait > 0:
                await self.sleep(wait)
        try:
            self._check_available()
            resp = await self._call("roborock", "get_vacuum_current_position", {},
                                    POSITION_TIMEOUT_S, response=True)
        finally:
            self._last_read = self.now()
        pos = resp.get(self.vacuum) if isinstance(resp, dict) else None
        if pos is None and isinstance(resp, dict) and len(resp) == 1:
            pos = next(iter(resp.values()))
        if not isinstance(pos, dict) or not _is_num(pos.get("x")) or not _is_num(pos.get("y")):
            raise RobotCommandError(f"roborock.get_vacuum_current_position returned no position "
                                    f"for {self.vacuum}")
        mm = (float(pos["x"]), float(pos["y"]))
        self.last_mm, self.last_read_at = mm, self.ha_now()
        return mm

    async def goto(self, mm):
        self._check_available()
        self._note("goto")
        await self._call("roborock", "set_vacuum_goto_position",
                         {"x": int(mm[0]), "y": int(mm[1])}, GOTO_TIMEOUT_S)

    async def stop(self):
        self._check_available()
        self._note("stop")
        await self._call("vacuum", "stop", {}, COMMAND_TIMEOUT_S)

    async def go_home(self):
        self._check_available()
        self._note("go_home")
        await self._call("vacuum", "return_to_base", {}, COMMAND_TIMEOUT_S)


# --------------------------------------------------------------------------- #
# The recorder: BPS's fixes for the tag, in memory for the length of a run
# --------------------------------------------------------------------------- #
def _rounded(value, digits):
    """A finite number rounded for the run file, else None."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return None
    return round(float(value), digits)


class InputLog:
    """The tracking loop's solver inputs for one tracker, one entry per cycle,
    as update_receiver_radii read them (see its capture): per receiver the
    distance in metres before the correction and the trim, the reading's age,
    whether the loop dropped it as stale, and the correction on each floor the
    receiver is placed on; per cycle the trim factor, the tracker height, the
    reading age limit and the receivers read through another sensor than the
    one named after them (links.py); and the layout, whenever it changed. Kept
    in arrays: a long run is thousands of cycles of twenty-odd readings, and
    Python floats in lists would cost ten times the memory."""

    def __init__(self):
        self.receivers = []        # index -> placed receiver entity_id
        self._index = {}
        self.floors = []           # index -> floor name
        self._floor_index = {}
        self.settings = []         # distinct (trim, height, max_age, via), by id
        self._settings_index = {}
        self.layouts = []          # layout_snapshot each time it changed
        self._layout_src = None    # the layout object last seen (held: no id reuse)
        # (t, settings id, layout id or -1, receiver indexes 'H', metres 'd',
        # ages 'd' (nan = unknown), stale receiver indexes 'H', correction
        # receiver indexes 'H', floor indexes 'H', factors 'd')
        self.cycles = []

    def __len__(self):
        return len(self.cycles)

    def _intern(self, value, items, index):
        i = index.get(value)
        if i is None:
            if len(items) >= 65535:
                raise OverflowError("too many names")
            i = index[value] = len(items)
            items.append(value)
        return i

    def _layout_id(self, src):
        """The index of the layout this cycle was solved under: a new
        snapshot only when the layout object changed (a save replaces it)
        and what it holds did too."""
        if src is None:
            return len(self.layouts) - 1
        if src is not self._layout_src:
            # One the tracking loop copes with but layout_snapshot doesn't
            # (a junk field it reads strictly): the cycles say it's unknown,
            # never the previous layout's.
            try:
                snap = _json_safe(core.layout_snapshot(src)) if isinstance(src, dict) else None
            except Exception as e:  # noqa: BLE001 - the caller is the tracking loop
                snap = {"unreadable": str(e)[:200]}
            self._layout_src = src
            if snap is not None and (not self.layouts or snap != self.layouts[-1]):
                self.layouts.append(snap)
        return len(self.layouts) - 1

    def add(self, cycle):
        """One cycle from update_receiver_radii's capture. Anything malformed
        is dropped, never raised: the caller is the tracking loop."""
        try:
            t = float(cycle["t"])
            key = (float(cycle["trim"]), float(cycle["h"]),
                   float(cycle["max_age"]) if cycle.get("max_age") else None,
                   tuple(sorted((str(r), str(e)) for r, e in (cycle.get("via") or {}).items())))
            sid = self._intern(key, self.settings, self._settings_index)
            lid = self._layout_id(cycle.get("layout"))
            idx, metres, ages = array.array("H"), array.array("d"), array.array("d")
            stale = array.array("H")
            cidx, cfloor, cval = array.array("H"), array.array("H"), array.array("d")
            for rid, (m, age, dropped, corrections) in (cycle.get("readings") or {}).items():
                try:
                    i = self._intern(rid, self.receivers, self._index)
                except OverflowError:
                    continue
                idx.append(i)
                metres.append(float(m))
                ages.append(float("nan") if age is None else float(age))
                if dropped:
                    stale.append(i)
                for floor, c in corrections.items():
                    cidx.append(i)
                    cfloor.append(self._intern(floor, self.floors, self._floor_index))
                    cval.append(float(c))
            self.cycles.append((t, sid, lid, idx, metres, ages, stale, cidx, cfloor, cval))
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("Robot survey: a malformed input cycle was dropped: %s", e)

    def layout_changed(self, start_layout):
        """Whether the run was solved under another layout than `start_layout`
        (the header's snapshot) at any point."""
        start = _json_safe(start_layout)
        return any(snap != start for snap in self.layouts)

    def encode(self, keep=lambda t: True):
        """The cycles `keep` accepts, ready for the run file (JSON-safe as it
        is, no copy needed):
        {"version", "receivers": [entity_id...], "floors": [name...], "cycles":
        [{"t", "d": [receiver index, metres, age s, ...] (flat triples; age None
        when unknown), "stale"?: [receiver index...] (dropped by the loop's age
        limit), "settings"?: {"trim", "tracker_height", "max_age", "via"?:
        {receiver: sensor} (read through their probe's identity, links.py)},
        "corrections"?: [[receiver index, floor index, factor], ...], "layout"?:
        layout_snapshot, or {"unreadable": why} for one that couldn't be
        taken}]}. Settings, corrections and the layout appear on the first
        cycle kept and again only when they change. t is unrounded: the Kalman
        step is time-based, and a replay at millisecond times already drifts
        the published fix. What the solver carries from cycle to cycle (the
        Kalman, the floor it's on) isn't recorded: a replay starts it cold at
        a window's first cycle and matches BPS once it has settled, well
        before the stop's scored part."""
        out, last_sid, last_lid, last_corr = [], None, None, {}
        for t, sid, lid, idx, metres, ages, stale, cidx, cfloor, cval in self.cycles:
            if not keep(t):
                continue
            d = []
            for i, m, a in zip(idx, metres, ages):
                d += (i, _rounded(m, 4), _rounded(a, 3))
            entry = {"t": t, "d": d}
            if stale:
                entry["stale"] = list(stale)
            if sid != last_sid:
                trim, height, max_age, via = self.settings[sid]
                entry["settings"] = {"trim": _rounded(trim, 6),
                                     "tracker_height": _rounded(height, 3),
                                     "max_age": _rounded(max_age, 3)}
                if via:   # receivers read through their probe's identity (links.py)
                    entry["settings"]["via"] = dict(via)
                last_sid = sid
            changed = []
            for i, f, c in zip(cidx, cfloor, cval):
                c = _rounded(c, 6)
                if (i, f) not in last_corr or last_corr[(i, f)] != c:
                    last_corr[(i, f)] = c
                    changed.append([i, f, c])
            if changed:
                entry["corrections"] = changed
            if lid != last_lid and lid >= 0:
                entry["layout"] = self.layouts[lid]
            last_lid = lid
            out.append(entry)
        return {"version": 1, "receivers": list(self.receivers), "floors": list(self.floors),
                "cycles": out}


class SurveyRecorder:
    """Samples BPS's published row for one tracker every second (a new fix
    is one whose `updated` changed) and its Bermuda distance sensors every 5 s
    - what the CLI's Recorder writes to a file, kept in memory instead. No
    locks: the tracking loop, this and the driver all run on the event loop.

    While it runs it also receives the tracking loop's solver inputs for the
    tracker every cycle (`inputs`, see InputLog), which the CLI can't see.

    wall/pause are seams for the tests' simulated time."""

    def __init__(self, hass, tracker, sensors, *, wall=time.time, pause=asyncio.sleep,
                 interval=RECORD_INTERVAL_S, sensor_interval=SENSOR_INTERVAL_S):
        self.hass = hass
        self.tracker = tracker
        self.sensor_ids = dict(sensors)     # entity_id -> receiver
        self.fixes = []                     # {updated, cords, raw, floor, zone, rms_m, conf}
        self.sensors = []                   # {receiver, t, value, updated}
        self.inputs = InputLog()
        self._capture = self.inputs.add     # one bound method: stop() compares it
        self._wall, self._pause = wall, pause
        self.interval, self.sensor_interval = interval, sensor_interval
        self._last_updated = None
        self._next_sensor = 0.0
        self.task = None

    def start(self):
        bucket = self.hass.data.setdefault(DOMAIN, {})
        bucket.setdefault(SURVEY_CAPTURE_KEY, {})[self.tracker] = self._capture
        self.task = self.hass.async_create_background_task(self._run(), "bps robot survey recorder")
        return self

    @property
    def alive(self):
        return self.task is not None and not self.task.done()

    def stop(self):
        captures = (self.hass.data.get(DOMAIN) or {}).get(SURVEY_CAPTURE_KEY)
        # Only our own: a later recorder for the same tracker keeps its hook.
        if isinstance(captures, dict) and captures.get(self.tracker) is self._capture:
            del captures[self.tracker]
        if self.task is not None and not self.task.done():
            self.task.cancel()

    def poll_once(self):
        row = _bps_row(self.hass, self.tracker)
        if row is not None:
            upd = row.get("updated")
            if _is_num(upd) and upd != self._last_updated:
                self._last_updated = upd
                # Copies of every list: the tracking loop swaps in new ones, but
                # a copy is what makes "recorded" mean "as it was then".
                self.fixes.append({
                    "updated": float(upd), "cords": _xy(row.get("cords")), "raw": _xy(row.get("raw")),
                    "floor": row.get("floor"), "zone": row.get("zone"),
                    "rms_m": float(row["rms_m"]) if _is_num(row.get("rms_m")) else None,
                    "conf": float(row["conf"]) if _is_num(row.get("conf")) else None,
                })
        now = self._wall()
        if self.sensor_ids and now >= self._next_sensor:
            self._next_sensor = now + self.sensor_interval
            for eid, receiver in self.sensor_ids.items():
                st = self.hass.states.get(eid)
                if st is None:
                    continue
                # The value in force when polled, stamped now: a Bermuda
                # distance often holds for many seconds, so its own
                # last_updated says little about "now" (as in the CLI).
                value = core.sensor_metres({"state": st.state, "attributes": dict(st.attributes)})
                if value is not None:
                    # `updated`: when the value last changed (HA's last_updated),
                    # the age BPS's stale-reading gate goes by.
                    self.sensors.append({"receiver": receiver, "t": now, "value": value,
                                         "updated": _stamp(getattr(st, "last_updated", None))})

    async def _run(self):
        while True:
            try:
                self.poll_once()
            except Exception as e:  # noqa: BLE001 - one bad sample must not end the recording
                _LOGGER.debug("Robot survey recorder: %s", e)
            await self._pause(self.interval)

    def fixes_between(self, t0, t1):
        """How many new fixes BPS published for the tag between two times."""
        return sum(1 for f in self.fixes if t0 <= f["updated"] <= t1)

    def window(self, t0, t1):
        return ([f for f in self.fixes if t0 <= f["updated"] <= t1],
                [s for s in self.sensors if t0 <= s["t"] <= t1])


# --------------------------------------------------------------------------- #
# Pure helpers the executor runs
# --------------------------------------------------------------------------- #
def _score(stops, header, tracker, fixes, sensors):
    return core.score_stops(stops, header, {tracker: fixes}, {tracker: sensors},
                            core.STOP_SETTLE_S)


def _stop_entry(row, score=None, note=None):
    """One stop as the panel's run table shows it."""
    score = score or {}
    return {
        "label": row.get("label"), "truth_px": row.get("truth_px"),
        "fix_px": score.get("fix_px"), "error_m": score.get("error"),
        "floor_ok": score.get("floor_ok"), "zone_ok": score.get("zone_ok"),
        "zone_truth": score.get("zone_truth"), "zone_reported": score.get("zone_reported"),
        "valid": row.get("valid"), "reason": row.get("reason"), "outcome": row.get("outcome"),
        "miss_m": row.get("miss_m"), "moved_m": row.get("moved_m"),
        "single_read": bool(row.get("single_read")), "note": note,
    }


def _stamp(when):
    """A datetime's epoch seconds, or None."""
    try:
        return when.timestamp()
    except (AttributeError, OSError, OverflowError, TypeError, ValueError):
        return None


def _raw_payload(run_id, header, stop_rows, tracker, fixes, sensors, scores, end, log,
                 inputs=None):
    """The run's raw data: every fix, distance reading and solver input cycle
    within a stop's window, so a run can be scored again (or differently, or
    re-solved exactly) later. Version 2 added `inputs` (InputLog.encode) and
    the readings' `updated`."""
    windows = [(float(r["t0"]) - RAW_BEFORE_S, float(r["t1"]) + RAW_AFTER_S) for r in stop_rows]

    def inside(t):
        return any(lo <= t <= hi for lo, hi in windows)
    payload = _json_safe({
        "version": 2, "id": run_id, "header": header, "stops": stop_rows,
        "fixes": [{"ent": tracker, **f} for f in fixes if inside(f["updated"])],
        "sensors": [{"type": "sensor", "ent": tracker, **s} for s in sensors if inside(s["t"])],
        "scores": scores, "end": end, "log": log,
    })
    # JSON-safe as encode builds them: not copied again (a long run's inputs
    # are megabytes, and this runs in the executor holding the GIL).
    payload["inputs"] = dict(inputs.encode(inside), ent=tracker) if inputs is not None else None
    return payload


def _write_json(path, data):
    # Temp file + replace: a crash mid-write leaves the old file, never half a new one.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"))
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None


def _read_bytes(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def _remove_file(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


# --------------------------------------------------------------------------- #
# The manager
# --------------------------------------------------------------------------- #
def _empty_fit():
    """The line-up's holds: None lets the rooms decide, a number holds it
    (rotation in degrees, scale as a ratio to the floor's own px/m)."""
    return {"rotation_deg": None, "scale": None}


_FIT_HOLDS = (("rotation_deg", core.held_rotation_deg), ("scale", core.held_scale_ratio))
# The robot, its map and the floor: pins are robot mm on one map and px on one
# floor, holds an angle and a size between the two, and the line-up and the
# plan are made of them. fit_for in the state is the pair they were made for.
_PAIR = ("vacuum", "map_entity", "floor")
# What a line-up for one pair is made of (SurveyManager._clear_line_up).
_LINE_UP_KEYS = ("registration", "plan", "pins", "disabled_spots", "fit", "fit_for")
# The set-up actions, which may make a line-up for another pair than the one
# kept (SurveyManager._moved): a new pick (settings), a pin taken on the map
# the robot is on now, a Line up there. Each lets go of the one set aside only
# once its own checks pass. The panel names the pair it showed (body
# "shown"): one since changed is refused, to look again first.
_SHOWN_ACTIONS = ("settings", "register", "pin")
# Actions on what the panel showed of a line-up since set aside (the status
# shows it gone), none of which can do anything without it: refused, and
# it's kept for the robot coming back to it.
_SET_ASIDE_ACTIONS = ("unpin", "plan", "spot", "preflight", "start")


# The optional schedule: runs by themselves every N days, inside a window of
# the day (Home Assistant's time zone). Off until someone turns it on.
SCHEDULE_LOOK_S = 15 * 60      # how often it looks, inside the window
SCHEDULE_DAYS_MAX = 30
# Runs never start at night (survey_preflight's rule): the schedule looks only
# in the part of its window outside it, which must hold two looks.
SCHEDULE_DAY_START_MIN = core.NIGHT_END_H * 60
SCHEDULE_DAY_END_MIN = core.NIGHT_START_H * 60
SCHEDULE_MIN_WINDOW_MIN = 2 * SCHEDULE_LOOK_S // 60
# Since the last run, at least every_days days less this: a weekly run that
# started at 10:40 may start at 10:00 a week on. Never more than the day
# outside the window less an hour (the night the clocks go back is an hour
# longer), so no window starts twice in a day, or a day early.
SCHEDULE_SLACK_S = 12 * 3600
SCHEDULE_DST_S = 3600
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
# Who starts a run when it isn't the panel, for its log.
STARTED_BY_SCHEDULE = "the schedule"


def _by_action(context, service):
    """Who called one of BPS's actions, for a run's log: a call made for a
    user (a dashboard button, a script) or an automation's (no user)."""
    who = "a user" if getattr(context, "user_id", None) else "an automation"
    return f"{who} ({service})"


_SCHEDULE_CHANGED = "Not starting: the schedule was changed while it was starting (the robot was not sent anywhere)."


def _default_schedule():
    return {"enabled": False, "every_days": 7, "start": "10:00", "end": "16:00",
            "ignore_dock_error": False}


def _minutes(hhmm):
    m = _HHMM_RE.match(hhmm)
    return int(m.group(1)) * 60 + int(m.group(2))


def _schedule_from(raw, base, strict):
    """The schedule's settings: base with raw's keys on top. strict (a panel
    change): a bad value raises SurveyError; otherwise (the Store) it keeps
    base's."""
    out = dict(base)
    raw = raw if isinstance(raw, dict) else {}

    def bad(message):
        if strict:
            raise SurveyError(message)
    for key in ("enabled", "ignore_dock_error"):
        if key in raw:
            if isinstance(raw[key], bool):
                out[key] = raw[key]
            else:
                bad(f"{key} must be true or false")
    if "every_days" in raw:
        v = raw["every_days"]
        if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v).is_integer() \
                and 1 <= v <= SCHEDULE_DAYS_MAX:
            out["every_days"] = int(v)
        else:
            bad(f"every_days must be a whole number of days from 1 to {SCHEDULE_DAYS_MAX}")
    for key in ("start", "end"):
        if key in raw:
            if isinstance(raw[key], str) and _HHMM_RE.match(raw[key]):
                out[key] = raw[key]
            else:
                bad(f"{key} must be a time of day as HH:MM")
    start, end = _minutes(out["start"]), _minutes(out["end"])
    day = min(end, SCHEDULE_DAY_END_MIN) - max(start, SCHEDULE_DAY_START_MIN)
    if day < SCHEDULE_MIN_WINDOW_MIN:         # From at or after Until has none
        if strict and start >= end:
            raise SurveyError("From must come before Until: a window can't span midnight, as runs "
                              "don't start at night.")
        if strict:
            raise SurveyError(f"The window needs at least {SCHEDULE_MIN_WINDOW_MIN} minutes between "
                              f"{_hhmm(SCHEDULE_DAY_START_MIN)} and {_hhmm(SCHEDULE_DAY_END_MIN)}: "
                              "runs don't start at night.")
        out["start"], out["end"] = base["start"], base["end"]
    return out


def _hhmm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _day_window(schedule):
    """The part of the window a run may start in, in minutes of the day."""
    return (max(_minutes(schedule["start"]), SCHEDULE_DAY_START_MIN),
            min(_minutes(schedule["end"]), SCHEDULE_DAY_END_MIN))


def schedule_due(schedule, now_local, last_started):
    """Whether the schedule starts a run now: on, inside the day part of its
    window, and every_days since the last run started (epoch seconds, or
    None), less the slack. A run that started in this window is never that
    long ago: the slack leaves out no more than the day outside it."""
    if not schedule.get("enabled"):
        return False
    lo, hi = _day_window(schedule)
    minute = now_local.hour * 60 + now_local.minute
    if not lo <= minute < hi:
        return False
    if last_started is None:
        return True
    slack = min(SCHEDULE_SLACK_S, 86400 - (hi - lo) * 60 - SCHEDULE_DST_S)
    return now_local.timestamp() - last_started >= schedule["every_days"] * 86400 - slack


def _now_the_users(target):
    """A spot BPS left out (off_near) that is on now: new or not by the
    earlier stops alone, as near_m measures them."""
    target["off_near"] = False
    near_m = target.get("near_m")
    target["new"] = not _is_num(near_m) or near_m >= core.SURVEY_NEW_SPOT_M


def _plan_inputs(reg, info, rooms, options, visited, keep_off):
    """What a plan is made from, as one key (see SurveyManager._refused_plan)."""
    blob = json.dumps([reg, info, rooms, options, [list(p) for p in visited],
                       [list(p) for p in keep_off]], sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


async def _read_on_dock(link, when):
    """Where the docked robot is (its millimetres), read on its dock or not
    at all. One that leaves it while a failed read is tried again isn't where
    the dock is, nor one whose status is gone by then (an outage, as a read
    takes it, can hide a robot driving off). SurveyError in a start's words:
    no survey ran, so nothing stops. Other read failures raise as they are."""
    try:
        mm = list(await core._read_position(link, when, budget_s=START_READ_BUDGET_S,
                                            allowed=core.DOCK_ONLY))
    except core.SurveyAbort as e:
        if e.kind != "takeover":
            raise SurveyError(f"Not starting: {e}") from e
        raise SurveyError(f"Not starting: the robot left its dock (it's '{e.status}') while BPS "
                          "read where it is") from e
    status = await link.state("status")
    if core._classify(status) not in core.DOCK_ONLY:
        raise SurveyError(f"Not starting: the robot isn't on its dock any more (it's '{status}') "
                          "after BPS read where it is")
    return mm


def _empty_state():
    return {"settings": {"vacuum": None, "map_entity": None, "tracker": None, "floor": None},
            "registration": None, "pins": [], "aliases": {}, "fit": _empty_fit(), "fit_for": None,
            "plan": None, "disabled_spots": [], "runs": [], "active_run": None,
            "interrupted": None, "schedule": _default_schedule(), "schedule_last": None,
            "plan_options": None, "off_places": []}


def _same_floor(a, b):
    """One floor by BPS's rule (its name, ignoring case and spaces at either
    end): for the places switched off and the earlier stops, which only
    steer where spots go. A line-up compares exactly: a floor made again
    under a new spelling may have another floor plan."""
    return isinstance(a, str) and isinstance(b, str) and _normalize(a) == _normalize(b)


def _normalize_state(raw):
    """What the Store holds, with anything malformed dropped: a hand-edited or
    half-old file must not take the panel down."""
    state = _empty_state()
    if not isinstance(raw, dict):
        return state
    settings = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
    for key in state["settings"]:
        value = settings.get(key)
        state["settings"][key] = value if isinstance(value, str) and value else None
    for key in ("registration", "plan", "interrupted"):
        if isinstance(raw.get(key), dict):
            state[key] = raw[key]
    state["pins"] = [p for p in raw.get("pins") or []
                     if isinstance(p, dict) and _xy(p.get("mm")) and _xy(p.get("px"))]
    state["disabled_spots"] = [s for s in raw.get("disabled_spots") or [] if isinstance(s, str)]
    if "off_places" in raw:
        state["off_places"] = [{"floor": p["floor"], "px": [float(p["px"][0]), float(p["px"][1])]}
                               for p in raw.get("off_places") or []
                               if isinstance(p, dict) and isinstance(p.get("floor"), str)
                               and _xy(p.get("px"))]
    else:
        # A store from before 2.8.0: only the user switched spots off then.
        plan = state["plan"] or {}
        off = set(state["disabled_spots"])
        floor = plan.get("floor")
        targets = plan.get("targets") if isinstance(plan.get("targets"), list) else []
        state["off_places"] = [{"floor": floor, "px": _xy(t.get("px"))}
                               for t in targets
                               if isinstance(floor, str) and isinstance(t, dict)
                               and isinstance(t.get("label"), str) and t["label"] in off
                               and _xy(t.get("px"))]
    state["runs"] = [r for r in raw.get("runs") or [] if isinstance(r, dict) and isinstance(r.get("id"), str)]
    if isinstance(raw.get("aliases"), dict):
        state["aliases"] = {k: v for k, v in raw["aliases"].items()
                            if isinstance(k, str) and isinstance(v, str)}
    if isinstance(raw.get("fit"), dict):
        for key, check in _FIT_HOLDS:
            try:
                state["fit"][key] = check(raw["fit"].get(key))
            except ValueError:
                pass   # a hold that no longer makes sense lets the rooms decide
    elif state["registration"] and state["registration"].get("fixed_scale") is True:
        # A store from before the holds: "Keep the floor's scale" was the only
        # one, and the fit says whether it was on. Pin refits keep it, as then.
        state["fit"]["scale"] = 1.0
    known = raw.get("fit_for")
    if not isinstance(known, dict) and state["registration"]:
        # A store from before fit_for: the fit names its map and floor (not
        # its robot, which then counts as unknown).
        known = {k: state["registration"].get(k) for k in ("map_entity", "floor")}
    if not isinstance(known, dict) and state["pins"]:
        # Pins with no line-up (a re-fit that failed): their pair is the one
        # picked then, if it was; else nothing says which map they're on.
        picked = {k: state["settings"].get(k) for k in _PAIR}
        if picked["map_entity"] and picked["floor"]:
            known = picked
        else:
            state["pins"] = []
    if isinstance(known, dict):
        state["fit_for"] = {k: known.get(k) if isinstance(known.get(k), str) and known.get(k)
                            else None for k in _PAIR}
        # The betas wrote it before checking the map and floor were known:
        # the line-up names its own, and pins with neither name no map.
        reg = state["registration"] or {}
        if all(not state["fit_for"][k] or reg.get(k) == state["fit_for"][k] for k in ("map_entity", "floor")):
            for k in ("map_entity", "floor"):
                if not state["fit_for"][k] and isinstance(reg.get(k), str) and reg[k]:
                    state["fit_for"][k] = reg[k]
        if not (state["fit_for"]["map_entity"] and state["fit_for"]["floor"]):
            state["pins"] = []
    if isinstance(raw.get("active_run"), str):
        state["active_run"] = raw["active_run"]
    state["schedule"] = _schedule_from(raw.get("schedule"), _default_schedule(), strict=False)
    if isinstance(raw.get("schedule_last"), dict):
        state["schedule_last"] = raw["schedule_last"]
    if isinstance(raw.get("plan_options"), dict):
        state["plan_options"] = _plan_options(raw["plan_options"])
    return state


def _plan_options(raw):
    """A plan's settings, as the planner takes them again (numbers only)."""
    raw = raw if isinstance(raw, dict) else {}
    return {k: raw[k] for k in ("spacing", "per_room", "edge_margin") if _is_num(raw.get(k))}


class SurveyManager:
    """Owns the survey: its saved state, the one run at a time, and the
    panel's actions. Stored at hass.data["bps"]["survey"], so it survives a
    reload of the integration (as calibration's state does)."""

    def __init__(self, hass):
        self.hass = hass
        self.data = _empty_state()
        self.loaded = False
        self._load_lock = asyncio.Lock()
        # Serialises the panel's actions: two quick clicks must not register,
        # plan or start twice over each other. Stop doesn't take it.
        self._lock = asyncio.Lock()
        self.task = None
        self.run = None
        self.link = None
        self._remove_shutdown = None
        self._cancel_reason = None
        self._candidates = None
        # A Start awaits (preflight, the dock read, the hold, the marker save)
        # before its run exists. async_shutdown bumps _epoch even with no run,
        # and a Stop in that window moves _stops: the Start sees either
        # and refuses instead of launching a run nobody can stop.
        self._epoch = 0
        # Stops counted: each start takes the count when it's asked for
        # (_stops_seen, before it waits on the lock), so a Stop while it
        # waits or starts calls it off, and one queued behind it too.
        self._stops = 0
        self._stops_seen = 0
        # Edits of the schedule counted the same way: one sent while the
        # schedule's own start is under way calls that start off (it looks
        # again with the schedule as it is then). None: not the schedule's.
        self._schedule_edits = 0
        self._schedule_seen = None
        self._schedule_queued = []     # the schedule edits sent and not landed yet
        # (inputs, refusal) of the last plan BPS made by itself that came to
        # nothing: the same inputs plan the same spots, so they aren't planned
        # again (nor the robot read for them) until something changes.
        self._refused_plan = None
        # Home Assistant runs its shutdown jobs (stage 1) before is_stopping
        # is set: a Start whose dock read returns then must not launch either.
        self._ha_stopping = False
        self._remove_stop_watch = None
        # Seams for the tests: how the run's robot link and recorder are made.
        self.link_factory = HassRobotLink
        self.link_options = {}
        self.recorder_options = {}
        # The schedule's loop, and its clock ("now", local time) and pause.
        self.schedule_task = None
        self.schedule_options = {}

    # ---- persistence --------------------------------------------------------
    async def async_ensure_loaded(self):
        """Load the Store once per HA process. The first load is also where a
        run cut short by a restart is found (see _recover_interrupted_run)."""
        if self.loaded:
            return
        async with self._load_lock:
            if self.loaded:
                return
            self.data = _normalize_state(await load_survey(self.hass))
            self.loaded = True
            await self._recover_interrupted_run()

    async def _save(self):
        await save_survey(self.hass, self.data)

    async def _recover_interrupted_run(self):
        run_id = self.data.get("active_run")
        if not run_id:
            return
        # Still marked active at startup: Home Assistant stopped mid-run
        # without the run getting to clear its marker. The robot may be
        # anywhere. Say so, and let the panel offer to send it home - never
        # send anything on our own at startup, with nobody watching.
        summary = self.find_run(run_id)
        if summary is not None and not summary.get("ended"):
            summary["ended"] = "interrupted: Home Assistant restarted"
        self.data["interrupted"] = {
            "run_id": run_id,
            "started": (summary or {}).get("started"),
            "vacuum": (summary or {}).get("vacuum") or self.data["settings"]["vacuum"],
            "reason": "Home Assistant restarted",
        }
        self.data["active_run"] = None
        await self._save()
        _LOGGER.warning("The robot survey %s was cut short by a restart; the robot may not be on "
                        "its dock (the BPS panel offers to send it home)", run_id)

    def find_run(self, run_id):
        return next((r for r in self.data["runs"] if r.get("id") == run_id), None)

    async def async_read_raw(self, run_id):
        return await self.hass.async_add_executor_job(_read_json, self._raw_path(run_id))

    async def async_read_raw_bytes(self, run_id):
        return await self.hass.async_add_executor_job(_read_bytes, self._raw_path(run_id))

    def _raw_path(self, run_id):
        return self.hass.config.path(".storage", RUNS_DIRNAME, f"{run_id}.json")

    # ---- state for the panel -------------------------------------------------
    @property
    def active(self):
        return self.task is not None and not self.task.done()

    def candidates(self, fresh=False):
        now = time.monotonic()
        if not fresh and self._candidates is not None and now - self._candidates[0] < CANDIDATES_TTL_S:
            return self._candidates[1]
        layout = _layout(self.hass)
        heights = layout.get("tracker_heights") if isinstance(layout.get("tracker_heights"), dict) else {}
        trackers = sorted({ent for ent, _rx in bermuda_distance_sensors(self.hass).values()})
        cand = {
            "vacuums": discover_vacuums(self.hass),
            "trackers": [{"ent": t, "height": heights.get(t) if _is_num(heights.get(t)) else None}
                         for t in trackers],
            "floors": list(core.layout_snapshot(layout)["floors"]),
        }
        self._candidates = (now, cand)
        return cand

    def effective_settings(self, cand=None):
        """The saved settings with the obvious defaults filled in: the only
        vacuum, the robot's selected map (or its only one), the only floor.
        The tag has no default: a house has more trackers than robots."""
        cand = cand or self.candidates()
        s = dict(self.data["settings"])
        if not s["vacuum"] and len(cand["vacuums"]) == 1:
            s["vacuum"] = cand["vacuums"][0]["entity_id"]
        if s["vacuum"] and not s["map_entity"]:
            vac = next((v for v in cand["vacuums"] if v["entity_id"] == s["vacuum"]), None)
            maps = (vac or {}).get("maps") or []
            # Its only map, unless the robot says it's on one BPS has no
            # image of (new, renamed, or its image disabled): that's not it.
            pick = [m for m in maps if m["selected"]] or (
                maps if len(maps) == 1 and not robot_map_without_image(self.hass, s["vacuum"]) else [])
            if pick:
                s["map_entity"] = pick[0]["entity_id"]
        if not s["floor"] and len(cand["floors"]) == 1:
            s["floor"] = cand["floors"][0]
        return s

    def status(self, is_admin):
        cand = self.candidates()
        settings = self.effective_settings(cand)
        # Made for another robot, map or floor than the one in use now: shown
        # gone, as the next set-up action makes it, and kept until then (the
        # robot may switch back to its map by itself as well).
        moved = self._moved(settings)
        reg, plan = (None, None) if moved else (self.data["registration"], self.data["plan"])
        active_id = self.run["id"] if self.active and self.run else None
        if not self.active:
            state = "idle"
        else:
            state = "stopping" if self.run.get("stopping") else "running"
        return {
            "state": state,
            "is_admin": bool(is_admin),
            "settings": settings,
            "candidates": cand,
            "registration": self._registration_view(reg) if reg else None,
            "pins": [] if moved else self.data["pins"],
            "aliases": self.data["aliases"],
            "fit": _empty_fit() if moved else dict(self.data["fit"]),
            "plan": self._plan_view(plan, reg) if plan else None,
            "calibration_hold": calibration_hold(self.hass) is not None,
            "interrupted": self.data["interrupted"],
            "run": self._run_view(),
            "runs": [self._run_list_item(r) for r in self.data["runs"] if r.get("id") != active_id],
            "robot_calibration": robot_cal.get_robot_calibration(self.hass).view(
                (reg or {}).get("floor") or settings.get("floor")),
            # Where the places switched off are, on the floor in view.
            "off_places": [list(p["px"]) for p in self.data["off_places"]
                           if _same_floor(p["floor"], (reg or {}).get("floor") or settings.get("floor"))],
            "schedule": {**self.data["schedule"], "last": self.data["schedule_last"],
                         "look_min": SCHEDULE_LOOK_S // 60, "days_max": SCHEDULE_DAYS_MAX,
                         "day": [_hhmm(SCHEDULE_DAY_START_MIN), _hhmm(SCHEDULE_DAY_END_MIN)],
                         "tz": getattr(self.hass.config, "time_zone", None)},
        }

    def _registration_view(self, reg):
        view = dict(reg)
        # A fit saved before the holds existed: nothing was held but the scale.
        view.setdefault("rotation_set", False)
        view.setdefault("scale_set", bool(reg.get("fixed_scale")))
        view.setdefault("fit_free", None)
        try:
            view["rooms_px"] = self._rooms_px(reg)
        except Exception as e:  # noqa: BLE001 - a malformed registration still shows
            _LOGGER.debug("Robot survey: could not place the robot's rooms: %s", e)
            view["rooms_px"] = []
        return view

    def _rooms_px(self, reg):
        """The robot's room boxes on the floor plan, for the panel to outline."""
        rooms = map_rooms(self.hass, reg.get("map_entity")) or {}
        matched = {p.get("room"): p.get("name") for p in reg.get("pairs") or [] if "room" in p}
        out = []
        for room in core.robot_rooms(rooms):
            x0, y0, x1, y1 = room["box"]
            poly = [list(core.apply_registration(reg, c))
                    for c in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
            out.append({"name": room["name"], "zone": matched.get(room["name"]), "poly": poly,
                        "matched": room["name"] in matched})
        return out

    def _plan_view(self, plan, reg):
        view = dict(plan)
        view["disabled"] = list(self.data["disabled_spots"])
        dock = plan.get("dock_mm")
        # Where the tour starts on the map, so the panel needn't redo the fit.
        view["dock_px"] = list(core.apply_registration(reg, dock)) if dock and reg else None
        return view

    def _robot_view(self, run):
        link = self.link
        mm = link.last_mm if link is not None else None
        return {
            "status": _state(self.hass, run["entities"].get("status")),
            "battery": core._state_number(_state(self.hass, run["entities"].get("battery"))),
            "mm": list(mm) if mm else None,
            "px": list(core.apply_registration(run["reg"], mm)) if mm else None,
            "read_at": link.last_read_at if link is not None else None,
        }

    def _tag_view(self, tracker):
        row = _bps_row(self.hass, tracker) or {}
        return {"px": _xy(row.get("cords")), "floor": row.get("floor"), "zone": row.get("zone"),
                "updated": row.get("updated")}

    def _run_view(self):
        """status()["run"]: the live (or last) run. "targets" is the run's own
        spot labels in driving order, a revisit's "<label>-again" included,
        for the panel to draw the tour the run actually drives."""
        run = self.run
        if run is None:
            return None
        return {
            "id": run["id"], "started": run["started"], "tracker": run["tracker"],
            "vacuum": run["vacuum"], "floor": run["floor"], "total": run["total"],
            "targets": list(run["targets"]),
            "index": run["index"], "label": run["label"], "phase": run["phase"],
            "log": list(run["log"]), "robot": self._robot_view(run),
            "tag": self._tag_view(run["tracker"]), "stops": run["stops"],
            "counts": dict(run["counts"]), "ended": run["ended"],
            "changed_mid_run": run["changed_mid_run"],
        }

    @staticmethod
    def _run_list_item(summary):
        s = summary.get("summary") or {}
        counts = summary.get("counts") or {}
        return {"id": summary.get("id"), "started": summary.get("started"),
                "ended_at": summary.get("ended_at"), "ended": summary.get("ended"),
                "tracker": summary.get("tracker"), "stops": len(summary.get("stops") or []),
                "kept": counts.get("kept", 0), "error_median": s.get("error_median"),
                "error_p90": s.get("error_p90"), "zone_accuracy": s.get("zone_accuracy")}

    # ---- actions ------------------------------------------------------------
    async def async_action(self, action, body, context):
        """Run one panel action. None means "answer with the status"."""
        if action != "schedule":
            return await self._run_action(action, body, context)
        # Counted when sent, if it changes the schedule it lands on (with the
        # edits queued ahead of it), so it calls off a start of the
        # schedule's under way (_refuse_if_called_off).
        if self._schedule_change(body):
            self._schedule_edits += 1
        self._schedule_queued.append(body)
        try:
            return await self._run_action(action, body, context)
        finally:
            self._schedule_queued = [b for b in self._schedule_queued if b is not body]

    async def _run_action(self, action, body, context):
        handler = getattr(self, f"_act_{action}")
        if action == "stop" or action in _CALIBRATE_ACTIONS:
            # Never queued behind a slow action: a stop has to land now.
            return await handler(body, context)
        stops = self._stops
        async with self._lock:
            self._stops_seen = stops   # (a Start checks it: _refuse_if_called_off)
            self._schedule_seen = None
            if action in _SET_ASIDE_ACTIONS or action in _SHOWN_ACTIONS:
                # Read now, not from the status's cache: the robot may have
                # switched maps since (and the handlers act on this pair).
                settings = self.effective_settings(self.candidates(fresh=True))
                if action in _SET_ASIDE_ACTIONS and self._moved(settings):
                    # look_again: the panel looks again (it showed the line-up).
                    raise SurveyError("The robot is on another map than the one lined up (or another "
                                      "robot or floor is chosen): look again, then switch it back or "
                                      "line it up." + self._set_aside_hint(settings), look_again=True)
                shown = body.get("shown")
                if action in _SHOWN_ACTIONS and isinstance(shown, dict) and any(
                        settings.get(k) and shown.get(k) != settings[k] for k in _PAIR):
                    # A value known now that the panel showed otherwise (or
                    # unknown): what it showed set aside may be in force now,
                    # or the other way round, and its holds were for that.
                    raise SurveyError("The robot, its map or the floor has changed since the panel "
                                      "showed it: look again.", look_again=True)
            return await handler(body, context)

    def _refuse_while_running(self):
        if self.active:
            raise SurveyError("Not while the robot survey is running.")

    def _moved(self, settings):
        """Whether the robot, its map or the floor now in use (settings, the
        effective ones) is another than the pins, holds and line-up were made
        for: the robot switched maps by itself, say, while the panel follows
        its selected map, and no settings change ever said so. A value not
        known just now (a robot briefly unavailable) is no move, and nothing
        moves under a run."""
        was = self.data["fit_for"]
        if not was or self.active:
            return False
        if any(was.get(k) and settings.get(k) and was[k] != settings[k] for k in _PAIR):
            return True
        # Following the robot's map, and it's on one BPS has no image of:
        # no map known just now, but known not to be the one lined up.
        return bool(not settings.get("map_entity") and was.get("map_entity") and settings.get("vacuum")
                    and robot_on_another_map(self.hass, settings["vacuum"], was["map_entity"]))

    def _robot_elsewhere(self, settings):
        """The map the robot says it's using, when that's known and another
        than settings' (one picked in the panel while the robot is on
        another, or one BPS has no image of): its pins, its dock and a run
        would be read in the other map's millimetres. Else None. Read now,
        from the robot's own select (robot_on_another_map), against the map
        lined up when no map is known just now."""
        return robot_on_another_map(self.hass, settings.get("vacuum"), self._map_for(settings))

    def _map_for(self, settings):
        return settings.get("map_entity") or (self.data["fit_for"] or {}).get("map_entity")

    def _elsewhere_text(self, settings):
        on = self._robot_elsewhere(settings)
        if on is None:
            return None
        return (f"The robot is on {on}, not on {self._map_for(settings)}, the map picked here: switch "
                "the robot to that map first (or pick the one it's on)."
                + self._rename_hint(settings.get("vacuum"), self._map_for(settings)))

    def _rename_hint(self, vacuum, map_entity):
        """For a refusal over the robot being on another map than map_entity
        (the one picked, or lined up): when that map's name is gone from the
        robot's maps, it was renamed or deleted in the Roborock app, and
        switching back can't help. A restart can, while some map of the
        robot's has no image yet."""
        if not map_name_gone(self.hass, vacuum, map_entity):
            return ""
        if maps_without_image(self.hass, vacuum):
            return (f" (Renamed {map_entity}'s map in the Roborock app? Restart Home Assistant: its "
                    "image takes the new name then, and you line up again on it.)")
        return (f" ({map_entity}'s map is no longer among the robot's maps: renamed or deleted in the "
                "Roborock app. Pick the map it's on, and line up again.)")

    def _set_aside_hint(self, settings):
        return self._rename_hint(settings.get("vacuum"), (self.data["fit_for"] or {}).get("map_entity"))

    def _no_map_text(self, settings):
        """Why no map is known just now, and what to do."""
        name = robot_map_without_image(self.hass, settings.get("vacuum"))
        if name and robot_map_image_disabled(self.hass, settings.get("vacuum")):
            return (f"BPS's image of the robot's map '{name}' is disabled in Home Assistant: enable it, "
                    "or switch the robot to a map BPS has.")
        if name and not robot_has_map_images(self.hass, settings.get("vacuum")):
            return (f"BPS has no image of the robot's map '{name}': map images with rooms come from the "
                    "Roborock Custom Map integration. Install it if it isn't, and restart Home Assistant "
                    "(a map made in the Roborock app gets its image then), then pick it.")
        if name:
            return (f"BPS has no image of the robot's map '{name}' (a map made or renamed in the "
                    "Roborock app gets one when Home Assistant restarts): switch the robot to a map BPS "
                    "has, or restart Home Assistant, then pick it.")
        return "Pick the robot's map first."

    def _pair_still(self, settings, refusal):
        """After a robot read, which can take half a minute: the robot, map
        and floor checked before it are still the ones in use, and the robot
        is on that map. Else SurveyError(refusal), with nothing touched."""
        now = self.effective_settings(self.candidates(fresh=True))
        if any(now[k] != settings[k] for k in _PAIR) or self._robot_elsewhere(now):
            raise SurveyError(refusal, problems=[refusal], look_again=True)
        return now

    def _clear_line_up(self):
        """Let go of everything made for one robot, map and floor (see _PAIR,
        _LINE_UP_KEYS)."""
        # Not the places switched off: floor-plan pixels, whichever robot map.
        self.data.update(registration=None, plan=None, pins=[], disabled_spots=[],
                         fit=_empty_fit(), fit_for=None)

    def _make_link(self, vacuum, context, entities=None):
        return self.link_factory(self.hass, vacuum,
                                 entities or robot_entities_for(self.hass, vacuum), context,
                                 **self.link_options)

    async def _act_settings(self, body, context):
        self._refuse_while_running()
        cand = self.candidates(fresh=True)
        before = self.effective_settings(cand)
        old = self.data["settings"]
        new = dict(old)
        for key in new:
            if key not in body:
                continue
            value = body[key]
            if value is not None and not isinstance(value, str):
                raise SurveyError(f"{key} must be a string")
            new[key] = value.strip() if isinstance(value, str) and value.strip() else None
        vacuums = {v["entity_id"]: v for v in cand["vacuums"]}
        if "vacuum" in body and new["vacuum"] != before["vacuum"] and "map_entity" not in body:
            # The old robot's map is not this one's. One picked while no robot
            # was known (two of them) stays if it's this one's.
            mine = {m["entity_id"] for m in (vacuums.get(new["vacuum"]) or {}).get("maps") or []}
            if new["map_entity"] and (before["vacuum"] or new["map_entity"] not in mine):
                new["map_entity"] = None
        if "vacuum" in body and new["vacuum"] and new["vacuum"] not in vacuums:
            raise SurveyError(f"{new['vacuum']} is not a Roborock vacuum Home Assistant can send to a "
                              "spot (it needs the Roborock integration's go-to and position actions)")
        if new["map_entity"] and ("map_entity" in body or "vacuum" in body):
            maps = {m["entity_id"] for m in (vacuums.get(new["vacuum"]) or {}).get("maps") or []}
            st = self.hass.states.get(new["map_entity"])
            if new["map_entity"] not in maps and not (
                    new["map_entity"].startswith("image.") and st is not None
                    and "rooms" in st.attributes):
                raise SurveyError(f"{new['map_entity']} is not a map of this robot (a "
                                  "roborock_custom_map image with rooms)")
        if "tracker" in body and new["tracker"]:
            known = {t["ent"] for t in cand["trackers"]} | {r.get("ent") for r in _bps_rows(self.hass)}
            if new["tracker"] not in known:
                raise SurveyError(f"'{new['tracker']}' is not a tracker BPS knows")
        if "floor" in body and new["floor"] and new["floor"] not in cand["floors"]:
            raise SurveyError(f"There is no floor named '{new['floor']}' in the BPS layout")
        self.data["settings"] = new
        after = self.effective_settings(cand)
        was = self.data["fit_for"]
        # Picked: a value in the body. Not one that changed only by following
        # (the robot's map, once its robot is known, or another robot's map
        # let go with it): that's no pick, and _moved sets the line-up aside
        # for it. (A robot picked that isn't the line-up's is a pick itself.)
        changed = [k for k in _PAIR if before[k] != after[k] and k in body]
        if changed and (not was or any(after[k] and was.get(k) != after[k] for k in changed)):
            # Pins are robot mm on that map and px on that floor, and the
            # registration and the plan are made of them: none of it carries
            # over. Nor does a rotation or scale held for the old pair. A
            # pick of the pair they were made for (one not known just now, or
            # the map the robot left: runs and pins then wait for the robot
            # to be on it, _robot_elsewhere) keeps them, as does a pick of
            # nothing (not known), or of a tag.
            self._clear_line_up()
        await self._save()

    async def _act_register(self, body, context):
        """Line up. The body may carry aliases, rotation_deg and scale (a
        number holds it, null lets the rooms decide, absent keeps what's
        held), or the older fix_scale flag. All checked before any is kept."""
        self._refuse_while_running()
        settings = self.effective_settings()
        # Nothing to line up on, and the holds typed are for no known pair:
        # refused before the line-up kept (maybe another map's) is touched.
        if not settings["map_entity"]:
            raise SurveyError(self._no_map_text(settings))
        if not settings["floor"]:
            raise SurveyError("Pick the floor first.")
        kept = None
        if self._moved(settings):
            # A Line up on the map the robot switched to starts afresh, with
            # nothing of the old map's pins or holds; refused, it changes
            # nothing of the old one, kept for the robot coming back to it.
            kept = {k: copy.deepcopy(self.data[k]) for k in _LINE_UP_KEYS}
            self._clear_line_up()
        try:
            aliases = _aliases(body.get("aliases")) if "aliases" in body else self.data["aliases"]
            fit = self._fit_holds(body)
        except BaseException:
            if kept is not None:
                self.data.update(kept)
            raise
        held_before = self.data["fit"]
        self.data["aliases"], self.data["fit"] = aliases, fit
        try:
            await self._register()
        except SurveyError as e:
            # The aliases and holds are the user's input either way. A fit
            # made without the holds now kept (or one the rooms can't take at
            # these holds at all) goes, and the plan made through it: Plan and
            # Start must not go ahead on a line-up the holds no longer describe.
            if kept is not None:
                self.data.update(kept)   # the aliases stay as typed
            elif isinstance(e, _HoldNoFit) or fit != held_before:
                self._drop_fit(e)
            await self._save()
            raise
        except BaseException:
            # Not a refusal (a bug, a cancelled request): nothing saved, and
            # the old line-up back in place of the cleared one.
            if kept is not None:
                self.data.update(kept)
            raise

    def _fit_holds(self, body):
        fit = dict(self.data["fit"])
        for key, check in _FIT_HOLDS:
            if key in body:
                try:
                    fit[key] = check(body[key])
                except ValueError as e:
                    raise SurveyError(str(e)) from e
        fix_scale = _flag(body, "fix_scale") if "fix_scale" in body else None
        if "scale" not in body and fix_scale is not None:
            # The older panel's tick box: on holds the floor's own scale, off
            # lets go of that hold only (not a ratio someone typed).
            if fix_scale:
                fit["scale"] = 1.0
            elif fit["scale"] == 1.0:
                fit["scale"] = None
        return fit

    async def _register(self):
        settings = self.effective_settings()
        floor, map_entity = settings["floor"], settings["map_entity"]
        if not map_entity:
            raise SurveyError("Pick the robot's map first.")
        if not floor:
            raise SurveyError("Pick the floor first.")
        # The pins and holds, and this fit, are for this pair (see _moved).
        # Written once the map and floor are known: a value not known just
        # now never hides the one they were made for.
        was = self.data["fit_for"] or {}
        self.data["fit_for"] = {k: settings[k] or was.get(k) for k in _PAIR}
        info = core.layout_snapshot(_layout(self.hass))["floors"].get(floor)
        if info is None:
            raise SurveyError(f"There is no floor named '{floor}' in the BPS layout.")
        rooms = map_rooms(self.hass, map_entity)
        if not rooms:
            raise SurveyError(f"{map_entity} has no rooms: is it the roborock_custom_map image, and "
                              "does the robot have named rooms?")
        fit = self.data["fit"]
        job = functools.partial(core.register_floor, info, rooms,
                                aliases=dict(self.data["aliases"]),
                                pins=copy.deepcopy(self.data["pins"]),
                                scale_ratio=fit["scale"], rotation_deg=fit["rotation_deg"],
                                floor_name=floor, map_entity=map_entity)
        try:
            reg = await self.hass.async_add_executor_job(job)
        except core.RegistrationError as e:
            # Which rooms found no zone, so the panel can offer aliases for them.
            raise _NoFit(str(e), matched=e.matched, unmatched=e.unmatched,
                         unmatched_zones=e.unmatched_zones,
                         rooms=sorted(r["name"] for r in core.robot_rooms(rooms))) from e
        except core.HeldRotationError as e:
            raise _HoldNoFit(str(e)) from e
        except ValueError as e:
            raise SurveyError(str(e)) from e
        reg = _json_safe(reg)
        plan = self.data["plan"]
        if plan and plan.get("registration") != core.registration_fingerprint(reg):
            # The spots were picked through the old fit: driving them now
            # would aim the robot at the wrong places.
            self.data.update(plan=None, disabled_spots=[])
        self.data["registration"] = reg
        await self._save()

    async def _reregister(self):
        """Fit again after a pin changed, with the rotation and scale held."""
        try:
            await self._register()
        except SurveyError as e:
            # The pins stay (they are the user's clicks). The fit in use was
            # made without this one (or with the one just removed): it goes,
            # and the plan made through it with it, whatever stopped the new
            # fit (nothing left to stand on, a held rotation the rooms can't
            # take, the map gone).
            self._drop_fit(e)
            await self._save()
            raise

    def _drop_fit(self, error):
        """No line-up (and so no plan) any more. A refusal that dropped one
        says so, for the panel to fetch the status rather than show the old
        fit until its next poll."""
        if self.data["registration"] is not None or self.data["plan"] is not None:
            error.extra["fit_dropped"] = True
        self.data.update(registration=None, plan=None, disabled_spots=[])

    async def _act_pin(self, body, context):
        self._refuse_while_running()
        px = _xy(body.get("px"))
        if px is None:
            raise SurveyError("px must be [x, y] on the floor plan")
        settings = self.effective_settings()
        vacuum = settings["vacuum"]
        if not vacuum:
            raise SurveyError("Pick the robot vacuum first.")
        # A pin is robot mm on one map and px on one floor: both known
        # before the robot is read, so it's never kept for neither.
        if not settings["map_entity"]:
            raise SurveyError(self._no_map_text(settings))
        if not settings["floor"]:
            raise SurveyError("Pick the floor first.")
        elsewhere = self._elsewhere_text(settings)
        if elsewhere:
            raise SurveyError(elsewhere)
        link = self._make_link(vacuum, context)
        status = await link.state("status")
        if core._classify(status) not in ("stopped", "docked"):
            raise SurveyError("The robot has to stand still (stopped, or on its dock) to be pinned; "
                              f"it's '{status}'.")
        try:
            mm = await link.position()
        except Exception as e:  # noqa: BLE001
            raise SurveyError(f"Couldn't read where the robot is: {e}") from e
        # The read can take half a minute: a robot that switched maps (or a
        # pair no longer known) meanwhile was read on another map than the
        # one checked. Nothing is touched then.
        now = self._pair_still(settings, "The robot's map (or the floor) changed while the robot was "
                                         "read: look again, then add the pin.")
        if self._moved(now):
            # Taken on the map the robot switched to: its line-up starts
            # afresh, with nothing of the old map's pins or holds.
            self._clear_line_up()
        self.data["pins"].append({"mm": [mm[0], mm[1]], "px": px})
        await self._reregister()

    async def _act_unpin(self, body, context):
        self._refuse_while_running()
        index = body.get("index")
        pins = self.data["pins"]
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(pins):
            raise SurveyError("index must be the number of a pin in the list")
        del pins[index]
        if self.data["registration"] is None:
            await self._save()   # nothing fitted before; one pin fewer won't fit now
            return None
        await self._reregister()
        return None

    def _plan_basis(self):
        """What a plan is made from, checked without asking the robot
        anything: (registration, the floor's layout info, the map's rooms)."""
        reg = self.data["registration"]
        if not reg:
            raise SurveyError("Line the robot's map up with the floor plan first.")
        if reg.get("problems"):
            raise SurveyError(_UNSOUND_FIT + str(reg["problems"][0]),
                              problems=list(reg["problems"]))
        info = core.layout_snapshot(_layout(self.hass))["floors"].get(reg.get("floor"))
        if not info or not info.get("scale"):
            raise SurveyError(f"Floor '{reg.get('floor')}' is not in the BPS layout any more, or has "
                              "no scale.")
        rooms = map_rooms(self.hass, reg.get("map_entity"))
        if not rooms:
            raise SurveyError(f"{reg.get('map_entity')} has no rooms right now.")
        drift = core.frame_drift_m(reg, rooms)
        if drift is None or drift > core.SURVEY_FRAME_TOL_M:
            raise SurveyError("The robot's map doesn't match the lined-up map any more ("
                              + ("no rooms in common" if drift is None else f"rooms moved {drift:.2f} m")
                              + "): line it up again.")
        return reg, info, rooms

    async def _act_plan(self, body, context, unattended=False, read_dock=None):
        """A new plan. read_dock: reads where the docked robot is (else, when
        it's docked, it's read here). Every plan keeps a metre clear of the
        places the user switched off on its floor (off_places); a room with
        no space for that plans anyway, and its spots nearer than
        SURVEY_NEW_SPOT_M to one start switched off (their off_near).
        unattended: a plan BPS makes by itself, which a refusal is kept for
        (see _refused_plan)."""
        self._refuse_while_running()
        reg, info, rooms = self._plan_basis()
        spacing = _number(body, "spacing", core.SURVEY_SPACING_M, 0.5, 10.0)
        per_room = _number(body, "per_room", core.SURVEY_PER_ROOM, 1, 20, integer=True)
        edge_margin = _number(body, "edge_margin", core.SURVEY_EDGE_MARGIN_M, 0.0, 5.0)
        visited = self._earlier_stops(reg.get("floor")) if _flag(body, "new_spots") else []
        floor = reg.get("floor")
        keep_off = [p["px"] for p in self.data["off_places"] if _same_floor(p["floor"], floor)]
        inputs = None
        if unattended:
            # The planner's search is counted, not timed: the same inputs plan
            # the same spots, wherever the dock is.
            inputs = _plan_inputs(reg, {k: info.get(k) for k in ("scale", "zones")}, rooms,
                                  [spacing, per_room, edge_margin], visited, keep_off)
            if self._refused_plan and self._refused_plan[0] == inputs:
                raise SurveyError(**self._refused_plan[1])
        if read_dock is not None:
            dock_mm = await read_dock()
        else:
            dock_mm = None
            settings = self.effective_settings()
            vacuum = settings["vacuum"]
            # On another map than the one picked, its dock reads in that
            # map's millimetres: the tour is ordered from the first spot.
            if vacuum and not self._robot_elsewhere(settings):
                # The tour starts at the dock when the robot is on it; otherwise
                # it is ordered from the first spot, as the CLI does without --robot.
                link = self._make_link(vacuum, context)
                if await link.state("status") in core.ROBOT_DOCKED:
                    try:
                        dock_mm = await link.position()
                    except Exception as e:  # noqa: BLE001
                        _LOGGER.warning("Robot survey: couldn't read the docked robot (%s); the tour "
                                        "is ordered from the first spot", e)
                    if dock_mm is not None:
                        self._pair_still(settings, "The robot's map (or the floor) changed while its "
                                                   "dock was read: look again, then plan.")
        job = functools.partial(core.build_plan, reg, info, rooms, dock_mm=dock_mm, spacing=spacing,
                                per_room=per_room, edge_margin=edge_margin,
                                map_entity=reg.get("map_entity"), visited_px=list(visited),
                                avoid_px=keep_off)
        plan = _json_safe(await self.hass.async_add_executor_job(job))

        def refuse(**refusal):
            if inputs is not None:
                self._refused_plan = (inputs, refusal)
            raise SurveyError(**refusal)
        if not plan["targets"]:
            refuse(message="No spot in any room qualifies: try a smaller edge margin.",
                   skipped=plan["skipped"])
        off = [t["label"] for t in plan["targets"] if t.get("off_near")]
        if off and len(off) == len(plan["targets"]):
            refuse(message="Every spot the planner found is within a metre of a place you switched "
                           "off: forget those places (Forget them, under Plan spots) to plan there "
                           "again.")
        # Kept with the plan: a run started by an automation or the schedule
        # plans again with them (new spots on) once a run has driven this one.
        plan["options"] = {"spacing": spacing, "per_room": per_room, "edge_margin": edge_margin,
                           "new_spots": _flag(body, "new_spots")}
        # Which plan a spot click is about: one made by itself may have
        # replaced the one the panel shows.
        plan["id"] = os.urandom(6).hex()
        # Also kept apart: they outlive the plan (a pin or a map switch drops it).
        self.data.update(plan=plan, disabled_spots=off, plan_options=_plan_options(plan["options"]))
        await self._save()

    def _plan_driven(self):
        """A run kept stops since the current plan was made: the panel says
        so too (surveyNewSpotsText)."""
        created = (self.data["plan"] or {}).get("created")
        if not _is_num(created):
            return False
        return any(_is_num(r.get("started")) and r["started"] >= created
                   and ((r.get("counts") or {}).get("kept") or 0) > 0 for r in self.data["runs"])

    def _last_started(self):
        """When the newest run started (epoch seconds), or None: a running
        one is in the list from its launch. The schedule's own last start
        counts too: a run deleted from the list doesn't make it due again."""
        times = [r["started"] for r in self.data["runs"] if _is_num(r.get("started"))]
        last = self.data["schedule_last"] or {}
        # A scheduled start a Stop called off counts as one: the schedule
        # doesn't try again with the robot told not to.
        if (last.get("run") or last.get("stopped")) and _is_num(last.get("at")):
            times.append(last["at"])
        return max(times) if times else None

    def _schedule_change(self, body):
        """Whether body would change the schedule it lands on: the one now,
        or with any of the edits queued ahead of it applied (a refused or
        same edit calls no start of it off)."""
        def applied(base, edit):
            try:
                return _schedule_from(edit, base, strict=True)
            except Exception:  # noqa: BLE001 - its handler says why
                return None
        bases = [self.data["schedule"]]
        for edit in self._schedule_queued:
            bases.append(applied(bases[-1], edit) or bases[-1])
        return any(new is not None and new != base for base in bases for new in [applied(base, body)])

    async def async_start_unattended(self, body, context, started_by, schedule_edits=None,
                                     schedule_was=None):
        """A run nobody started from the panel: an automation's
        bps.start_survey or the schedule. Plans again first (with the last
        plan's settings and new spots) when there is no plan or a run has
        driven it, unless body's new_plan is false: from the dock only, and
        a metre clear of the places switched off. Then starts as the
        panel's Start does, with every check it makes. A start refused after
        that keeps the new plan, so the next one doesn't plan again. Raises
        SurveyError with why not."""
        new_plan = body.get("new_plan", True)
        if not isinstance(new_plan, bool):
            raise SurveyError("new_plan must be true or false")
        allow_night = body.get("allow_night", False)
        if not isinstance(allow_night, bool):
            raise SurveyError("allow_night must be true or false")
        ignore_dock_error = body.get("ignore_dock_error", False)
        if not isinstance(ignore_dock_error, bool):
            raise SurveyError("ignore_dock_error must be true or false")
        start_body = {k: body[k] for k in ("dwell", "max_spots") if body.get(k) is not None}
        # Checked before anything changes: a bad value plans nothing.
        _number(start_body, "max_spots", None, 1, 1000, integer=True)
        _number(start_body, "dwell", core.SURVEY_DWELL_S, DWELL_MIN_S, DWELL_MAX_S)
        if allow_night:
            start_body["allow_night"] = True
        if ignore_dock_error:
            start_body["ignore_dock_error"] = True
        stops = self._stops
        async with self._lock:
            if self.active:
                raise SurveyError("A survey is already running.")
            # From here on (the plan awaits the robot, the planner, a save), a
            # Stop or an unload calls it off, as during the panel's Start.
            self._stops_seen = stops
            self._schedule_seen = schedule_edits
            epoch = self._epoch
            if schedule_was is not None and self.data["schedule"] != schedule_was:
                # An edit queued ahead of this start landed first.
                raise SurveyError(_SCHEDULE_CHANGED)
            now = self.effective_settings(self.candidates(fresh=True))
            if self.data["registration"] and self._moved(now):
                # Set aside, as the panel shows it, not let go: the robot may
                # switch back to its map by itself, and lining up again on
                # another one is the user's call. (Nothing lined up: the
                # Start below says so.)
                raise SurveyError("Not starting: the robot is on another map than the one lined up "
                                  "(or another robot or floor is chosen): switch it back, or line it "
                                  "up again in the panel." + self._set_aside_hint(now))
            vacuum = self.effective_settings()["vacuum"]
            if new_plan and vacuum and self.data["registration"] \
                    and (not self.data["plan"] or self._plan_driven()):
                # Planned from the dock or not at all, and nothing planned
                # until its position is read: a robot out cleaning, or a map
                # fetch that fails for an hour, costs each look a read, not a
                # planner run and a save.
                options = _plan_options((self.data["plan"] or {}).get("options")) \
                    or self.data["plan_options"] or {}
                # The robot is read after what needs no robot (_act_plan's own checks).
                await self._act_plan({**options, "new_spots": True}, context, unattended=True,
                                     read_dock=lambda: self._dock_for_plan(vacuum, context))
            # Nothing between this and the Start's own look takes a turn.
            self._refuse_if_called_off(epoch)
            await self._act_start(start_body, context, unattended=True)
            if self.run is not None:
                self._say(self.run, f"started by {started_by}")

    async def _dock_for_plan(self, vacuum, context):
        """Where the docked robot is, in its millimetres, or SurveyError in
        preflight's words when it isn't on its dock or can't be read."""
        settings = self.effective_settings()
        elsewhere = self._elsewhere_text(settings)
        if elsewhere:
            raise SurveyError(f"Not starting: {elsewhere}", problems=[elsewhere])
        link = self._make_link(vacuum, context)
        problem = core.robot_dock_problem(await link.state("status"), link.entities["status"])
        if problem:
            raise SurveyError(f"Not starting: {problem}", problems=[problem])
        try:
            dock_mm = await _read_on_dock(link, "planning")
        except SurveyError:
            raise
        except Exception as e:  # noqa: BLE001
            raise SurveyError(f"Not starting: couldn't read where the docked robot is: {e}") from e
        self._pair_still(settings, "Not starting: the robot's map (or the floor) changed while its "
                                   "dock was read.")
        return dock_mm

    def _earlier_stops(self, floor):
        """Where the robot stood at the kept stops of the runs the panel lists
        (the last MAX_RUNS) on this floor, in floor-plan pixels: what a plan
        with new spots keeps away from."""
        out = []
        for run in self.data["runs"]:
            if not _same_floor(run.get("floor"), floor):
                continue
            for stop in run.get("stops") or []:
                xy = _xy(stop.get("truth_px")) if isinstance(stop, dict) else None
                if xy is not None and stop.get("valid") is True:
                    out.append(xy)
        return out

    def _calibrate_floor(self, body):
        floor = body.get("floor")
        if floor is None:
            floor = (self.data["registration"] or {}).get("floor") or \
                self.effective_settings()["floor"]
        if not isinstance(floor, str) or not floor:
            raise SurveyError("Pick the floor first.")
        return floor

    async def _act_calibrate_check(self, body, context):
        """Check the robot's calibration again now, in the background (the
        panel shows it running, then its outcome)."""
        robot = robot_cal.get_robot_calibration(self.hass)
        await robot.async_ensure_loaded()
        if not robot.data["enabled"]:
            raise SurveyError("Calibrate from runs is off.")
        if self.active:
            raise SurveyError("Not while the robot survey is running: its check comes after it.")
        floor = self._calibrate_floor(body)
        if robot.is_checking():
            raise SurveyError("A check is already running.")
        robot.spawn_check(floor, "checked again from the panel")

    async def _act_calibrate_undo(self, body, context):
        robot = robot_cal.get_robot_calibration(self.hass)
        if self.active:
            raise SurveyError("Not while the robot survey is running.")
        if robot.is_checking():
            raise SurveyError("A check is running: undo once it's over.")
        try:
            await robot.async_undo(self._calibrate_floor(body))
        except ValueError as e:
            raise SurveyError(str(e)) from e

    @property
    def lock(self):
        """The panel's action lock. A floor rename (BPSRenameFloorAPI) holds
        it, so no Start, plan or line-up lands halfway through."""
        return self._lock

    async def async_rename_floor_locked(self, old, new):
        """A floor renamed in the panel (floor_edit), with self.lock held
        and no run on: what's picked, the line-up and its plan (which still
        matches it), the runs and the places switched off follow the name.
        True when anything moved."""
        await self.async_ensure_loaded()
        # The last run, still shown from memory, and the floor list the
        # status keeps for a few seconds.
        if isinstance(self.run, dict) and floor_edit.same(self.run.get("floor"), old):
            self.run["floor"] = new
        self._candidates = None
        dropped, runs = self._drop_leftovers(new) if not floor_edit.same(old, new) else (False, [])
        if not floor_edit.rename_survey(self.data, old, new, core.registration_fingerprint) and not dropped:
            return False
        await self._save()
        # The dropped runs' recordings go too, as a deleted run's do: nothing
        # could reach them any more.
        for run_id in runs:
            if _RUN_ID_RE.match(run_id):
                await self.hass.async_add_executor_job(_remove_file, self._raw_path(run_id))
        return True

    def _drop_leftovers(self, name):
        """What a floor deleted since left under a name (no floor has it, or
        the rename is refused): its line-up and plan, its runs and its places
        switched off. Nothing prunes them when a floor goes, so a floor
        renamed to that name would take them over: a Start would map the
        robot onto it with the other floor's line-up. Returns (anything
        went, the ids of the runs that went)."""
        data = self.data
        hit = lambda holder: isinstance(holder, dict) and floor_edit.same(holder.get("floor"), name)  # noqa: E731
        gone = False
        if hit(data.get("registration")) or hit(data.get("fit_for")) or hit(data.get("plan")):
            self._clear_line_up()
            gone = True
        runs = [r.get("id") for r in data.get("runs") or [] if hit(r) and isinstance(r.get("id"), str)]
        for key in ("runs", "off_places"):
            kept = [item for item in data.get(key) or [] if not hit(item)]
            if len(kept) != len(data.get(key) or []):
                data[key] = kept
                gone = True
        if gone:
            _LOGGER.info("Robot survey: dropped what a deleted floor left under '%s'", name)
        return gone, runs

    async def _act_schedule(self, body, context):
        """Turn the schedule on or off, or change its days or window."""
        was = self.data["schedule"]
        self.data["schedule"] = _schedule_from(body, self.data["schedule"], strict=True)
        last = self.data["schedule_last"]
        # A dock-error refusal the switch was just turned on for: the card
        # would go on telling the user to turn it on until the next look (the
        # next day, outside the window). A refusal never counts as a start
        # (_last_started), so it can go.
        if (self.data["schedule"].get("ignore_dock_error") and not was.get("ignore_dock_error")
                and isinstance(last, dict) and not last.get("run") and not last.get("stopped")
                and "the dock reports" in str(last.get("why") or "")):
            self.data["schedule_last"] = None
        await self._save()

    # ---- the schedule ----------------------------------------------------------
    def start_schedule(self):
        """The schedule's loop (async_setup_survey): it first looks one
        SCHEDULE_LOOK_S after BPS starts, never at startup itself."""
        if self.schedule_task is not None and not self.schedule_task.done():
            return
        self.schedule_task = self.hass.async_create_background_task(
            self._schedule_loop(), "bps robot survey schedule")

    async def _schedule_loop(self):
        pause = self.schedule_options.get("pause", asyncio.sleep)
        while True:
            await pause(SCHEDULE_LOOK_S)
            try:
                await self.schedule_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad look must not end the schedule
                _LOGGER.exception("Robot survey schedule: the look failed")

    async def schedule_tick(self):
        """One look: start a run if the schedule is due, and keep what came
        of it for the panel. A refusal (the robot off its dock, not charged
        enough, an error) is tried again at the next look."""
        schedule = self.data["schedule"]
        if not schedule["enabled"] or self.active or self._ha_stopping \
                or not self.hass.data.get("bps_initialized"):
            return None
        now = self.schedule_options.get("now", dt_util.now)()
        if not schedule_due(schedule, now, self._last_started()):
            return None
        stops, edits = self._stops, self._schedule_edits
        # The card's "Start despite a dock error" switch: a dock that nags about
        # something a go-to run never needs (its water tank, say).
        body = {"ignore_dock_error": True} if schedule.get("ignore_dock_error") else {}
        try:
            await self.async_start_unattended(body, None, STARTED_BY_SCHEDULE, schedule_edits=edits,
                                              schedule_was=dict(schedule))
        except SurveyError as e:
            last = {"at": now.timestamp(), "run": None, "why": str(e)}
            if self._stops != stops:
                # Stopped while starting: as a run stopped once it had
                # started, it waits for its next turn.
                last.update(stopped=True, why="Stopped while starting: it waits for its next turn.")
            _LOGGER.info("Robot survey schedule: not starting now: %s", last["why"])
        else:
            last = {"at": now.timestamp(), "run": (self.run or {}).get("id"), "why": None}
        before = self.data["schedule_last"] or {}
        self.data["schedule_last"] = last
        # The same refusal look after look is kept in memory only (the card
        # shows its latest time): no Store write every 15 minutes. A turn
        # stopped while starting is always saved: it counts as the turn's run
        # (_last_started), and comes once a turn at most.
        if last["run"] or before.get("run") or before.get("why") != last["why"] or last.get("stopped"):
            await self._save()
        return last

    async def _act_calibrate_enable(self, body, context):
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise SurveyError("enabled must be true or false")
        await robot_cal.get_robot_calibration(self.hass).async_set_enabled(enabled)

    async def _act_spot(self, body, context):
        self._refuse_while_running()
        plan = self.data["plan"]
        if not plan:
            raise SurveyError("There is no plan yet.")
        # The panel names the plan it showed: a click on a plan since replaced
        # (BPS plans by itself) would switch off a spot nobody saw there.
        if "plan" in body and body["plan"] != plan.get("id"):
            raise SurveyError("The plan has changed since the panel showed it: look again, then "
                              "click the spot.")
        label, enabled = body.get("label"), body.get("enabled")
        if not isinstance(label, str) or label not in {t.get("label") for t in plan.get("targets") or []}:
            raise SurveyError("label must be one of the plan's spots")
        if not isinstance(enabled, bool):
            raise SurveyError("enabled must be true or false")
        disabled = [s for s in self.data["disabled_spots"] if s != label]
        if not enabled:
            disabled.append(label)
        self.data["disabled_spots"] = disabled
        self._note_off_place(plan, label, enabled)
        await self._save()

    def _note_off_place(self, plan, label, enabled):
        """The places the user switched off (off_places), which every plan on
        the floor keeps a metre clear of: a spot switched off is one, and
        switched back on it isn't. A spot BPS left out (off_near) that the
        user switches on is theirs from then on; one left out only for a
        place that's gone now goes back on."""
        target = next((t for t in plan.get("targets") or [] if t.get("label") == label), {})
        px, floor = _xy(target.get("px")), plan.get("floor")
        if not px or not isinstance(floor, str):
            return
        places = self.data["off_places"]
        if enabled:
            self.data["off_places"] = [p for p in places if not (_same_floor(p["floor"], floor) and p["px"] == px)]
            if target.get("off_near"):
                _now_the_users(target)
            self._recheck_left_out(plan)
        elif not any(_same_floor(p["floor"], floor) and p["px"] == px for p in places):
            self.data["off_places"] = places + [{"floor": floor, "px": px}]

    def _recheck_left_out(self, plan):
        """Spots of `plan` BPS left out for a place switched off that's gone
        now: back on, as plans made from here on would have them."""
        floor = plan.get("floor")
        info = core.layout_snapshot(_layout(self.hass))["floors"].get(floor) or {}
        scale = info.get("scale")
        if not (_is_num(scale) and scale > 0):
            return
        places = [p["px"] for p in self.data["off_places"] if _same_floor(p["floor"], floor)]
        back = []
        for t in plan.get("targets") or []:
            px = _xy(t.get("px"))
            if t.get("off_near") and px and not any(
                    math.hypot(px[0] - q[0], px[1] - q[1]) / scale < core.SURVEY_NEW_SPOT_M for q in places):
                _now_the_users(t)
                back.append(t["label"])
        if back:
            self.data["disabled_spots"] = [s for s in self.data["disabled_spots"] if s not in back]

    async def _act_forget_places(self, body, context):
        """Forget the places switched off on the floor in use, or only the one
        at body's px: plans from here on may put spots there again, and this
        plan's spots BPS left out only for them go back on. The spots
        switched off in it stay as they are. A place already gone is no
        error."""
        reg = self.data["registration"] or {}
        floor = reg.get("floor") or self.effective_settings().get("floor")
        one = None
        if "px" in body:
            one = _xy(body["px"])
            if not one:
                raise SurveyError("px must be a place's [x, y]")
        self.data["off_places"] = [p for p in self.data["off_places"]
                                   if not _same_floor(p["floor"], floor) or (one is not None and p["px"] != one)]
        if self.data["plan"]:
            self._recheck_left_out(self.data["plan"])
        await self._save()

    def _targets(self, plan, max_spots, revisit):
        """The spots a run drives: the plan's, minus the switched-off ones,
        cut to max_spots; revisit drives the first again at the end (same
        place, another label), as the CLI's --revisit."""
        disabled = set(self.data["disabled_spots"])
        targets = [dict(t) for t in plan.get("targets") or [] if t.get("label") not in disabled]
        if max_spots is not None:
            targets = targets[:max_spots]
        if revisit and targets:
            targets.append({**targets[0], "label": targets[0]["label"] + "-again"})
        return targets

    async def _prepare(self, body, context, preflight, unattended=False):
        """Everything start checks before the robot moves, shared with
        preflight. Returns (problems, warnings, notes, prepared run or None):
        problems refuse the run, warnings don't but matter to its results
        (receivers BPS can't hear the tag through, or likely reads from
        another probe), notes are by the way (receivers it reads another way,
        or that the trackers disagree on while Bermuda's names back the tag)."""
        max_spots = _number(body, "max_spots", None, 1, 1000, integer=True)
        dwell = _number(body, "dwell", core.SURVEY_DWELL_S, DWELL_MIN_S, DWELL_MAX_S)
        revisit = _flag(body, "revisit")
        ignore_dock_error = _flag(body, "ignore_dock_error")
        allow_night = _flag(body, "allow_night")
        settings = self.effective_settings(self.candidates(fresh=True))
        tracker = settings["tracker"]
        if preflight and body.get("tracker") is not None:
            if not isinstance(body["tracker"], str):
                raise SurveyError("tracker must be a string")
            tracker = body["tracker"] or tracker
        vacuum = settings["vacuum"]
        reg, plan = self.data["registration"], self.data["plan"]
        problems, notes = [], []
        if not vacuum:
            problems.append("Pick the robot vacuum first.")
        if not tracker:
            problems.append("Pick the tag that rides on the robot first.")
        if not reg:
            problems.append("Line the robot's map up with the floor plan first.")
        if not plan:
            problems.append("Plan the spots first.")
        if problems:
            return problems, [], notes, None
        if reg.get("problems"):
            problems.append(_UNSOUND_FIT + str(reg["problems"][0]))
        # Not known just now (no default: two floors, two maps, the robot on
        # one BPS has no image of): nothing was picked, so say what to pick.
        unknown = ([] if settings["map_entity"] else [self._no_map_text(settings)]) \
            + ([] if settings["floor"] else ["Pick the floor first."])
        problems += unknown
        if not unknown and (reg.get("floor") != settings["floor"]
                            or reg.get("map_entity") != settings["map_entity"]):
            problems.append(f"The map was lined up for {reg.get('map_entity')} on floor "
                            f"'{reg.get('floor')}', but another map or floor is picked now: line it "
                            "up again.")
        elsewhere = self._elsewhere_text(settings)
        if elsewhere:
            problems.append(elsewhere)
        snap = core.layout_snapshot(_layout(self.hass))
        if reg.get("floor") not in snap["floors"]:
            problems.append(f"Floor '{reg.get('floor')}' is gone from the BPS layout.")
        targets = self._targets(plan, max_spots, revisit)
        if not targets:
            problems.append("Every spot in the plan is switched off.")
        rooms = map_rooms(self.hass, reg.get("map_entity")) or {}
        entities = robot_entities_for(self.hass, vacuum)
        link = self._make_link(vacuum, context, entities)
        opts = SimpleNamespace(
            dwell=dwell, settle=core.STOP_SETTLE_S, tracker=tracker, height=SURVEY_TAG_HEIGHT_M,
            reg=reg, max_minutes=core.survey_time_limit(len(targets), dwell),
            home_battery=core.SURVEY_HOME_BATTERY,
            min_battery=core.SURVEY_MIN_BATTERY, ignore_dock_error=ignore_dock_error,
            allow_night=allow_night,
            # The run holds auto calibration itself (async_hold_auto_calibration),
            # so "auto calibration is on" is no reason to refuse here.
            allow_autocal=True, home_attempts_on_cancel=1)
        found, said = await core.survey_preflight(link, opts, snap, reg, rooms, plan, dt_util.now())
        wording = _UNATTENDED_WORDING if unattended else _PANEL_WORDING
        problems += [_panel_wording(p, wording) for p in found]
        notes += [_panel_wording(n, wording) for n in said]
        live = {r.get("ent") for r in _bps_rows(self.hass)}
        if tracker not in live:
            problems.append(f"BPS has no position for '{tracker}' right now (it has: "
                            f"{', '.join(sorted(str(t) for t in live if t)) or 'none'}). Is the tag on "
                            "the robot, and heard by the receivers?")
        note = _height_note(tracker, snap["tracker_heights"])
        if note:
            notes.append(note)
        # Receivers BPS never hears this tag through: the run measures BPS
        # without them, which no other tracker may share. Not a refusal -
        # that is how BPS tracks the tag today - but worth knowing first.
        entries = []
        try:
            entries = bermuda_distance_entries(self.hass)
            links = core.receiver_links(tracker, placed_receivers(snap), entries,
                                        also_placed=every_placed_receiver(snap))
        except Exception as e:  # noqa: BLE001 - a check that can't run refuses nothing
            _LOGGER.debug("Robot survey: could not check the tag's receiver links: %s", e)
            links = []
        registered = {e.get("entity_id") for e in entries}
        # Receivers whose probe was renamed after Bermuda made the tag's
        # sensors count all the same: the tracking loop reads the sensor for
        # that probe whatever it is called (links.py). Worked out afresh here,
        # so the run and the loop agree from its first second.
        links_mod.refresh_identity_links(self.hass)
        relinked = dict(links_mod.linked_sensors(self.hass, tracker))
        links = [f for f in links if f.get("receiver") not in relinked]
        warnings, hedged = check_lines(links)
        for rx, eid in sorted(relinked.items()):
            notes.append(relinked_note(
                tracker, rx, eid, taken=f"sensor.{tracker}_distance_to_{rx}" in registered,
                kind=core.identity_link_kind(rx, eid, entries)))
        notes += hedged
        if targets:
            minutes = core.survey_estimate_minutes(len(targets), dwell)
            notes.append(f"{len(targets)} spot(s), about {_duration(minutes)}, then back to the "
                         "dock. " + _limit_note(opts.max_minutes, len(targets), dwell))
        # A dock error let through (the box under Drive, the schedule's
        # switch, the action's ignore_dock_error): the run log says so, as
        # nobody may have pressed Check to see it.
        skipped = [n for n in said if ignore_dock_error and n.startswith("the dock reports ")]
        prepared = SimpleNamespace(link=link, opts=opts, targets=targets, snap=snap, reg=reg,
                                   plan=plan, tracker=tracker, vacuum=vacuum, entities=entities,
                                   links=links, relinked=relinked, settings=settings,
                                   skipped_dock=skipped)
        return problems, warnings, notes, prepared

    async def _act_preflight(self, body, context):
        problems, warnings, notes, _prepared = await self._prepare(body, context, preflight=True)
        return {"ok": not problems, "problems": problems, "warnings": warnings, "notes": notes}

    async def _act_start(self, body, context, unattended=False):
        if self.active:
            raise SurveyError("A survey is already running.")
        # The panel names the plan it showed (and counted the spots of): BPS
        # may have planned again by itself since.
        if "plan" in body and body["plan"] != (self.data["plan"] or {}).get("id"):
            raise SurveyError("The plan has changed since the panel showed it (BPS plans again by "
                              "itself before a run it starts): look again, then start.", look_again=True)
        # Anything that happens from here on, while this Start awaits, must
        # stop it: an unload/reload/HA stop (the epoch moves) or a Stop (since
        # it was asked for: _stops_seen).
        epoch = self._epoch
        problems, warnings, notes, prep = await self._prepare(body, context, preflight=False,
                                                              unattended=unattended)
        if problems:
            more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
            raise SurveyError(f"Not starting: {problems[0]}{more}", problems=problems,
                              warnings=warnings, notes=notes)
        link = prep.link
        try:
            # Tried twice: Roborock's map fetch fails now and then, and a
            # Start the panel waits on can't sit out the run's long retries.
            dock_mm = await _read_on_dock(link, "starting")
        except SurveyError as e:
            raise SurveyError(str(e), warnings=warnings, notes=notes) from e
        except Exception as e:  # noqa: BLE001
            raise SurveyError(f"Couldn't read where the docked robot is: {e}",
                              warnings=warnings, notes=notes) from e
        self._refuse_if_called_off(epoch)
        try:
            # The read took up to half a minute: a robot that switched maps
            # meanwhile would drive this map's spots on another.
            self._pair_still(prep.settings, "Not starting: the robot's map (or the floor) changed "
                                            "while its dock was read.")
        except SurveyError as e:
            raise SurveyError(str(e), problems=[str(e)], warnings=warnings, notes=notes,
                              look_again=True) from e
        plan_dock = prep.plan.get("dock_mm")
        if plan_dock and math.hypot(dock_mm[0] - plan_dock[0],
                                    dock_mm[1] - plan_dock[1]) / 1000.0 > core.SURVEY_FRAME_TOL_M:
            problem = ("the dock isn't where the plan has it (the robot re-mapped, or the dock "
                       "moved): line the map up and plan again")
            raise SurveyError(f"Not starting: {problem}", problems=[problem], warnings=warnings,
                              notes=notes)
        await self._launch(prep, dock_mm, context, epoch)

    def _refuse_if_called_off(self, epoch):
        """A Start in progress gives up if BPS was unloaded or reloaded
        (async_shutdown moved the epoch), Home Assistant is stopping, BPS is
        not running, or a Stop came in while it was starting."""
        hass = self.hass
        if (self._epoch != epoch or self._stops != self._stops_seen or self._ha_stopping
                or getattr(hass, "is_stopping", False) or not hass.data.get("bps_initialized")):
            raise SurveyError("BPS was unloaded or stopped while starting; the robot was not "
                              "sent anywhere.")
        if self._schedule_seen is not None and self._schedule_edits != self._schedule_seen:
            raise SurveyError(_SCHEDULE_CHANGED)

    async def _launch(self, prep, dock_mm, context, epoch):
        hass = self.hass
        started = time.time()
        run_id = self._new_run_id()
        reg, tracker = prep.reg, prep.tracker
        recorder = run = None
        try:
            # The hold first, inside the try that releases it: its barrier
            # waits out an auto apply already writing, so the snapshot below
            # has the corrections the whole run is driven under. (Preflight's
            # snapshot is older: an apply may have landed since, during the
            # dock read.)
            await async_hold_auto_calibration(hass, HOLD_BY)
            snap = core.layout_snapshot(_layout(hass))
            if reg["floor"] not in snap["floors"]:
                problem = f"Floor '{reg['floor']}' is gone from the BPS layout."
                raise SurveyError(f"Not starting: {problem}", problems=[problem])
            start_hash = core.corrections_hash(snap)
            sensors = {eid: rx for eid, (_t, rx) in bermuda_distance_sensors(hass, tracker).items()}
            # A relinked receiver's samples come from the sensor BPS reads for
            # it; the one named after it is another probe's, if it exists.
            for rx, eid in prep.relinked.items():
                sensors.pop(f"sensor.{tracker}_distance_to_{rx}", None)
                sensors[eid] = rx
            header = {
                "type": "stops-header", "started": started, "run_id": run_id, "source": "bps-panel",
                "floor": reg["floor"], "robot": prep.vacuum, "tracker": tracker, "registration": reg,
                "plan": {"registration": prep.plan.get("registration"),
                         "created": prep.plan.get("created"), "targets": prep.targets},
                "auto": True, "layout": snap,
                "time_limit_min": prep.opts.max_minutes,
                "scales": {name: f["scale"] for name, f in snap["floors"].items() if f.get("scale")},
                "corrections_hash": start_hash, "sensors": sorted(sensors),
                # Receivers BPS couldn't hear the tag through (receiver_links):
                # the run measured BPS without them.
                "unlinked": [{"receiver": f["receiver"], "kind": f["kind"],
                              "sensor": f.get("sensor"), "live": bool(f.get("live"))}
                             for f in prep.links],
                # Receivers read through the sensor Bermuda made for their probe
                # under another name: {receiver: sensor} (links.py).
                "relinked": dict(prep.relinked),
            }
            recorder = SurveyRecorder(hass, tracker, sensors, **self.recorder_options)
            run = {
                "id": run_id, "started": started, "tracker": tracker, "vacuum": prep.vacuum,
                "floor": reg["floor"], "total": len(prep.targets),
                "targets": [t["label"] for t in prep.targets], "index": 0, "label": None,
                "phase": "starting", "log": collections.deque(maxlen=LOG_LINES), "stops": [],
                "stop_rows": [], "counts": {"kept": 0, "invalid": 0, "rejected": 0},
                "ended": None, "ended_at": None, "changed_mid_run": False, "stopping": False,
                "start_hash": start_hash, "header": header, "reg": reg, "entities": prep.entities,
                "recorder": recorder, "score_tasks": set(), "finished": False, "home_ok": None,
            }
            # The marker a restart finds if this run never gets to clear it,
            # and a summary to mark: written before the robot gets a command.
            self.data["runs"].insert(0, self._summary(run))
            self.data["active_run"] = run_id
            self.data["interrupted"] = None   # the robot is on its dock: preflight saw to that
            await self._save()
            self.run, self.link, self._cancel_reason = run, prep.link, None
            prep.link.on_command = functools.partial(self._on_command, run)
            self._register_shutdown()
            recorder.start()
            for note in getattr(prep, "skipped_dock", ()):
                self._say(run, f"heads-up: {note}, and this run started all the same "
                               "(the dock error is ignored)")
            left_out, misread = _split_links(prep.links)
            if left_out:
                self._say(run, f"heads-up: BPS can't hear the tag through {len(left_out)} "
                               f"receiver(s), so this run measures it without them: "
                               f"{', '.join(left_out)} (Check says why)")
            if misread:
                self._say(run, f"heads-up: BPS reads another probe's distances in place of "
                               f"{len(misread)} receiver(s) during this run: {', '.join(misread)} "
                               "(Check says why)")
            # The last look before the robot gets its first command, with no
            # await between it and the task: an unload or a Stop that came in
            # during the hold or the save above is still seen.
            self._refuse_if_called_off(epoch)
            _LOGGER.info("Robot survey %s: %s to %d spot(s) with tag %s", run_id, prep.vacuum,
                         len(prep.targets), tracker)
            # Everything the run needs is in place before this: HA starts the
            # task eagerly, so it runs up to its first wait inside this call.
            self.task = hass.async_create_background_task(
                self._run_task(run, prep.link, recorder, prep.targets, dock_mm, prep.opts),
                "bps robot survey")
        except BaseException:
            # Nothing was sent to the robot: undo it all, the hold first.
            release_auto_calibration_hold(hass, HOLD_BY)
            if recorder is not None:
                recorder.stop()
            self._unregister_shutdown()
            self.data["runs"] = [r for r in self.data["runs"] if r.get("id") != run_id]
            if self.data["active_run"] == run_id:
                self.data["active_run"] = None
            if run is not None and self.run is run:
                self.run = self.link = None
            try:
                await self._save()   # best effort: a marker left on disk reads as a restart
            except Exception:  # noqa: BLE001
                pass
            raise

    def _new_run_id(self):
        base = dt_util.now().strftime("%Y%m%d-%H%M%S")
        ids = {r.get("id") for r in self.data["runs"]}
        run_id, n = base, 1
        while run_id in ids:
            n += 1
            run_id = f"{base}-{n}"
        return run_id

    async def _act_stop(self, body, context, by=None):
        # A Start in flight, or waiting to be: it checks this before the
        # robot gets a command, and refuses.
        self._stops += 1
        if self.active and self.link is not None:
            self.link.request_stop()
            self.run["stopping"] = True
            self.run["phase"] = "stopping"
            self._say(self.run, f"stop asked for by {by}" if by else "stop asked for from the panel")

    async def _act_home(self, body, context):
        if self.active:
            raise SurveyError("The survey is running: Stop sends the robot home.")
        vacuum = (self.data["interrupted"] or {}).get("vacuum") or self.effective_settings()["vacuum"]
        if not vacuum:
            raise SurveyError("No robot vacuum is picked.")
        try:
            await self._make_link(vacuum, context).go_home()
        except Exception as e:  # noqa: BLE001
            raise SurveyError(f"Couldn't send the robot home: {e}") from e
        self.data["interrupted"] = None
        await self._save()

    async def _act_dismiss(self, body, context):
        self.data["interrupted"] = None
        await self._save()

    async def _act_delete_run(self, body, context):
        run_id = body.get("id")
        if not isinstance(run_id, str) or self.find_run(run_id) is None:
            raise SurveyError("No such run.")
        if self.active and self.run and self.run["id"] == run_id:
            raise SurveyError("That run is still going.")
        self.data["runs"] = [r for r in self.data["runs"] if r.get("id") != run_id]
        await self._save()
        if _RUN_ID_RE.match(run_id):
            await self.hass.async_add_executor_job(_remove_file, self._raw_path(run_id))
        # Its stops stop calibrating BPS too, and what's in use is checked
        # again without them.
        robot = robot_cal.get_robot_calibration(self.hass)
        for floor in await robot.async_forget_run(run_id):
            if robot.data["enabled"] and not self.active:
                robot.spawn_check(floor, f"run {run_id} was deleted")

    # ---- the run ------------------------------------------------------------
    def _register_shutdown(self):
        add = getattr(self.hass, "async_add_shutdown_job", None)
        if add is not None:
            # Shutdown jobs run before HA cancels anything and before
            # homeassistant_stop, where Roborock closes its connection: the
            # quick send-home still reaches the robot from here.
            self._remove_shutdown = add(HassJob(self._async_shutdown_job))
        else:
            self._remove_shutdown = self.hass.bus.async_listen_once(
                "homeassistant_stop", self._async_shutdown_event)

    def _unregister_shutdown(self):
        remove, self._remove_shutdown = self._remove_shutdown, None
        if remove is not None:
            try:
                remove()
            except Exception:  # noqa: BLE001 - already run, or already gone
                pass

    def watch_ha_stop(self):
        """A shutdown job for as long as BPS is loaded, so a Start still in
        progress sees Home Assistant stopping from its very first stage. It
        only marks it; the run's own shutdown job does the cancelling."""
        add = getattr(self.hass, "async_add_shutdown_job", None)
        if add is not None and self._remove_stop_watch is None:
            self._remove_stop_watch = add(HassJob(self._async_ha_stopping))

    def unwatch_ha_stop(self):
        remove, self._remove_stop_watch = self._remove_stop_watch, None
        if remove is not None:
            try:
                remove()
            except Exception:  # noqa: BLE001 - already run, or already gone
                pass

    async def _async_ha_stopping(self):
        self._remove_stop_watch = None
        self._ha_stopping = True
        self._epoch += 1

    async def _async_shutdown_job(self):
        self._remove_shutdown = None   # it is running: nothing to remove any more
        await self.async_shutdown("Home Assistant is stopping")

    async def _async_shutdown_event(self, _event):
        self._remove_shutdown = None
        await self.async_shutdown("Home Assistant is stopping")

    async def async_shutdown(self, reason="BPS was unloaded"):
        """Cancel a running survey and wait (up to SHUTDOWN_WAIT_S) for it to
        send the robot home once and wind down. Unload, reload and HA stop.
        A Start still in progress sees the epoch move and refuses; a run
        already winding down (_finish) is waited for, not cancelled."""
        self._epoch += 1
        if self.schedule_task is not None:
            self.schedule_task.cancel()
            self.schedule_task = None
        task = self.task
        if task is not None and not task.done() and self.run is not None \
                and self.run.get("finished"):
            # Its robot part is over; a cancel would only cut its bookkeeping
            # (marker, scores, raw file) short.
            done, _pending = await asyncio.wait({task}, timeout=SHUTDOWN_WAIT_S)
            if not done:
                _LOGGER.warning("The robot survey didn't finish saving within %.0f s",
                                SHUTDOWN_WAIT_S)
        elif task is not None and not task.done():
            self._cancel_reason = reason
            if self.run is not None:
                self.run["stopping"] = True
                self.run["phase"] = "cancelling"
            task.cancel()
            # asyncio.wait, not wait_for: at the time limit this must leave the
            # run be, not cancel it a second time halfway through its finally.
            done, _pending = await asyncio.wait({task}, timeout=SHUTDOWN_WAIT_S)
            if not done:
                _LOGGER.warning("The robot survey didn't wind down within %.0f s", SHUTDOWN_WAIT_S)
        # The run's own finally releases the hold; this is for a run that never
        # got that far. A hold left behind would pause calibration until restart.
        release_auto_calibration_hold(self.hass, HOLD_BY)
        # Likewise the recording's hook into the tracking loop: one left behind
        # would grow its log every second until Home Assistant restarts.
        recorder = (self.run or {}).get("recorder")
        if recorder is not None and not self.active:
            recorder.stop()

    def _say(self, run, message):
        text = str(message).strip()
        if not text:
            return
        run["log"].append({"t": time.time(), "msg": text})
        _LOGGER.info("Robot survey: %s", text)
        # The phase is display only: worked out from what the driver says.
        m = _TARGET_LINE_RE.match(text)
        if m:
            run["index"], run["label"], run["phase"] = int(m.group(1)), m.group(3), "setting off"
        elif "listening" in text:
            run["phase"] = "listening"
        elif text.startswith("couldn't read the robot's position"):
            run["phase"] = "reading its position again"
        elif text.startswith(("sending the robot home", "cancelled: sending")):
            run["phase"] = "going home"

    def _on_command(self, run, name):
        run["phase"] = {"goto": "driving", "stop": "stopping the robot",
                        "go_home": "going home"}.get(name, run["phase"])

    def _corrections_now(self):
        layout = _layout(self.hass)
        return core.corrections_hash(core.layout_snapshot(layout)) if layout else None

    def _emit(self, run, row):
        if not isinstance(row, dict) or row.get("type") != "stop":
            return
        row = dict(row)
        # Panel saves and calibration can still change corrections under a
        # run (the hold stops only auto calibration): say so on the results.
        current = self._corrections_now()
        row["corrections_hash"] = current
        if current is not None and current != run["start_hash"]:
            run["changed_mid_run"] = True
        row["outcome"] = ("timed_out+" if row.get("timed_out") else "") + \
                         ("kept" if row.get("valid") else "invalid")
        entry = _stop_entry(row)
        run["stop_rows"].append(row)
        run["stops"].append(entry)
        task = self.hass.async_create_background_task(self._score_live(run, row, entry),
                                                      "bps robot survey scoring")
        run["score_tasks"].add(task)
        task.add_done_callback(run["score_tasks"].discard)

    async def _score_live(self, run, row, entry):
        """Score one stop as soon as it is taken, so the panel shows its error
        while the robot drives on. The end of the run scores them all again."""
        fixes, sensors = run["recorder"].window(float(row["t0"]), float(row["t1"]))
        try:
            result = await self.hass.async_add_executor_job(
                _score, [row], run["header"], run["tracker"], fixes, sensors)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("Robot survey: couldn't score stop %s: %s", row.get("label"), e)
            return
        if run["finished"]:
            return   # the final scoring has the last word
        score = result["stops"][0] if result["stops"] else None
        note = result["skipped"][0][1] if result["skipped"] and row.get("valid") else None
        entry.update(_json_safe(_stop_entry(row, score, note)))
        # The stops so far survive a restart, even if the run itself doesn't.
        idx = next((i for i, r in enumerate(self.data["runs"]) if r.get("id") == run["id"]), None)
        if idx is not None:
            self.data["runs"][idx] = self._summary(run)
            try:
                await self._save()
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("Robot survey: couldn't save the stops so far: %s", e)

    async def _run_task(self, run, link, recorder, targets, dock_mm, opts):
        cancelled = False
        heard = functools.partial(self._heard, recorder)
        result = {}
        try:
            ended, _counts = await core.drive_survey(
                link, targets, dock_mm, opts, functools.partial(self._emit, run),
                functools.partial(self._say, run), heard=heard, counts=run["counts"],
                result=result)
            run["ended"] = ended
        except asyncio.CancelledError:
            # drive_survey has sent the robot home once on its way out; the
            # cancel goes on up once the run is wound down below.
            cancelled = True
            run["ended"] = f"interrupted: {self._cancel_reason or 'the survey was cancelled'}"
            raise
        except Exception as e:  # noqa: BLE001
            _LOGGER.exception("The robot survey failed")
            run["ended"] = f"failed: {e}"
        finally:
            run["home_ok"] = result.get("home_ok")
            await self._finish(run, recorder, cancelled)

    @staticmethod
    def _heard(recorder, t0, t1):
        if not recorder.alive:
            raise core.SurveyAbort("stopped", "the BPS recording stopped")
        return recorder.fixes_between(t0, t1)

    async def _finish(self, run, recorder, cancelled):
        """Wind a run down, however it ended. The hold goes first and nothing
        here may raise: a run must never leave calibration paused, nor its
        marker behind, because something failed on the way out. A cancel
        that lands here (Home Assistant's final cancel at shutdown) cuts
        only the scoring short: the marker is still cleared, the summary
        saved and the shutdown job removed, and then the cancel goes on."""
        run["finished"] = True
        recancel = False
        recorder.stop()
        release_auto_calibration_hold(self.hass, HOLD_BY)
        for task in list(run["score_tasks"]):
            task.cancel()
        run["ended_at"] = time.time()
        run["ended"] = run["ended"] or "interrupted"
        run["phase"] = "scoring"
        fixes, sensors = list(recorder.fixes), list(recorder.sensors)
        result = None
        try:
            result = _json_safe(await self.hass.async_add_executor_job(
                _score, list(run["stop_rows"]), run["header"], run["tracker"], fixes, sensors))
            scores = {s["label"]: s for s in result["stops"]}
            skipped = dict(result["skipped"])
            for row, entry in zip(run["stop_rows"], run["stops"]):
                label = row.get("label")
                note = skipped.get(label) if row.get("valid") else None
                entry.update(_stop_entry(row, scores.get(label), note))
        except asyncio.CancelledError:
            recancel, result = True, None
            _LOGGER.warning("Robot survey %s: cancelled while scoring; the stops keep the scores "
                            "they had", run["id"])
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Robot survey %s: scoring failed", run["id"])
        run["phase"] = "done"
        dropped = []
        try:
            summary = self._summary(run, result)
            runs = [summary] + [r for r in self.data["runs"] if r.get("id") != run["id"]]
            runs.sort(key=lambda r: r.get("started") or 0, reverse=True)
            self.data["runs"], dropped = runs[:MAX_RUNS], [r.get("id") for r in runs[MAX_RUNS:]]
            if self.data.get("active_run") == run["id"]:
                self.data["active_run"] = None
            if cancelled:
                # Sent home once, without waiting to see it dock: the panel
                # offers to send it again.
                self.data["interrupted"] = {"run_id": run["id"], "started": run["started"],
                                            "vacuum": run["vacuum"], "reason": self._cancel_reason}
            elif run.get("home_ok") is False:
                # Sent home the patient way but never seen docked (or a go-to
                # may still have been waiting): the panel offers to send it.
                self.data["interrupted"] = {"run_id": run["id"], "started": run["started"],
                                            "vacuum": run["vacuum"],
                                            "reason": "the robot may not have reached its dock"}
            # Shielded: cancelled mid-write, the save still finishes.
            await asyncio.shield(self._save())
        except asyncio.CancelledError:
            recancel = True
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Robot survey %s: couldn't save the run", run["id"])
        try:
            end = {"ended": run["ended"], "ended_at": run["ended_at"], "counts": dict(run["counts"]),
                   "corrections_hash": self._corrections_now(),
                   "changed_mid_run": run["changed_mid_run"],
                   # Receivers moved, a floor rescaled, zones redrawn...: a
                   # panel save during the run (inputs.cycles' "layout" says
                   # what it was from then on).
                   "layout_changed_mid_run": recorder.inputs.layout_changed(
                       run["header"].get("layout"))}
            payload = functools.partial(_raw_payload, run["id"], run["header"], list(run["stop_rows"]),
                                        run["tracker"], fixes, sensors, result, end, list(run["log"]),
                                        recorder.inputs)
            await self.hass.async_add_executor_job(self._write_raw, run["id"], payload)
            for old in dropped:
                if isinstance(old, str) and _RUN_ID_RE.match(old):
                    await self.hass.async_add_executor_job(_remove_file, self._raw_path(old))
        except asyncio.CancelledError:
            recancel = True
            _LOGGER.warning("Robot survey %s: cancelled while writing the raw run file", run["id"])
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Robot survey %s: couldn't write the raw run file", run["id"])
        finally:
            # Written (or not to be): nothing reads it after this, and the
            # finished run stays on as the panel's last run until the next.
            # The hook went with stop() above; its bound method still held
            # the old log.
            recorder.inputs = InputLog()
            recorder._capture = recorder.inputs.add
        if not recancel and result is not None:
            # The run's stops calibrate BPS (robot_calibration.py): kept,
            # then checked in the background, applied only if they help.
            try:
                await asyncio.shield(self._feed_calibration(run, result, sensors))
            except asyncio.CancelledError:
                recancel = True
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Robot survey %s: couldn't keep its stops for calibration",
                                  run["id"])
        self._unregister_shutdown()
        _LOGGER.info("Robot survey %s ended: %s (%s)", run["id"], run["ended"], run["counts"])
        if recancel:
            raise asyncio.CancelledError()

    async def _feed_calibration(self, run, result, sensors=None):
        robot = robot_cal.get_robot_calibration(self.hass)
        # From the recorded readings, so one BPS would have dropped as stale
        # doesn't calibrate it either.
        records = robot_cal.evidence_from_run(run["id"], run["header"], run["stop_rows"], result,
                                              sensors, robot_cal.reading_max_age(self.hass))
        await robot.async_add(records, run["id"])
        if records and robot.data["enabled"] and not self._ha_stopping:
            robot.spawn_check(run["floor"], f"after run {run['id']}")

    def _write_raw(self, run_id, payload):
        _write_json(self._raw_path(run_id), payload())

    def _summary(self, run, result=None):
        """What the Store keeps of a run: its stops and their scores, the
        per-tracker summary - no raw fixes (those go to the run's own file)."""
        summary = ((result or {}).get("summary") or {}).get(run["tracker"])
        scores = {s.get("label"): s for s in (result or {}).get("stops") or []}
        stops = []
        for row, entry in zip(run["stop_rows"], run["stops"]):
            score = scores.get(row.get("label"))
            if score is not None:
                # Per-stop receiver rows are in the raw file; the summary's
                # ratios carry the per-receiver story.
                score = {k: v for k, v in score.items() if k != "receivers"}
            stops.append({**row, **entry, "score": score})
        return _json_safe({
            "id": run["id"], "started": run["started"], "ended_at": run["ended_at"],
            "ended": run["ended"], "tracker": run["tracker"], "vacuum": run["vacuum"],
            "floor": run["floor"], "counts": dict(run["counts"]),
            "changed_mid_run": run["changed_mid_run"], "summary": summary, "stops": stops,
            **dict(zip(("unlinked", "misread"),
                       _split_links(run["header"].get("unlinked") or []))),
        })


def get_survey_manager(hass):
    bucket = hass.data.setdefault(DOMAIN, {})
    manager = bucket.get("survey")
    if manager is None:
        manager = bucket["survey"] = SurveyManager(hass)
    return manager


async def async_setup_survey(hass):
    """Load the survey's saved state (initialize_bps); a run a restart cut
    short is marked interrupted here, and nothing is sent to the robot."""
    manager = get_survey_manager(hass)
    manager.watch_ha_stop()
    await manager.async_ensure_loaded()
    manager.start_schedule()
    _register_services(hass)
    robot = robot_cal.get_robot_calibration(hass)
    await robot.async_ensure_loaded()
    if not robot.data["backfilled"]:
        # The runs made before calibration from runs existed count too: their
        # raw files hold everything it keeps. Then one check, as after a run.
        loaders = {r["id"]: functools.partial(_read_json, manager._raw_path(r["id"]))
                   for r in manager.data["runs"]
                   if isinstance(r.get("id"), str) and _RUN_ID_RE.match(r["id"])}
        task = hass.async_create_background_task(_backfill(robot, loaders),
                                                 "bps robot calibration backfill")
        robot.tasks.add(task)   # cancelled with the rest at unload
        task.add_done_callback(robot.tasks.discard)


# Automations: bps.start_survey and bps.stop_survey (services.yaml). Start is
# an admin service: a call made for a user must be an administrator's, and an
# automation's (made for no user) is let through. Stop is anyone's, as the
# panel's Stop is (ANYONE_ACTIONS).
def _service_schemas(v=None):
    v = v or vol

    def number(value):
        """A number, or what a template renders for one; _number checks its
        range and whole numbers after, in the panel's words."""
        if isinstance(value, bool):
            raise v.Invalid("expected a number")
        try:
            return float(value)
        except OverflowError:
            return math.inf
        except (TypeError, ValueError) as e:
            raise v.Invalid("expected a number") from e
    start = v.Schema({
        v.Optional("dwell"): number,
        v.Optional("max_spots"): number,
        v.Optional("new_plan"): bool,
        v.Optional("allow_night"): bool,
        v.Optional("ignore_dock_error"): bool,
    })
    return start, v.Schema({})


def _register_services(hass):
    async def start(call):
        if not hass.data.get("bps_initialized"):
            raise HomeAssistantError("BPS is not running.")
        manager = get_survey_manager(hass)
        await manager.async_ensure_loaded()
        try:
            await manager.async_start_unattended(dict(call.data), call.context,
                                                 _by_action(call.context, "bps.start_survey"))
        except SurveyError as e:
            raise HomeAssistantError(f"Robot survey: {e}") from e

    async def stop(call):
        manager = get_survey_manager(hass)
        await manager.async_ensure_loaded()
        await manager._act_stop({}, call.context, by=_by_action(call.context, "bps.stop_survey"))

    start_schema, stop_schema = _service_schemas()
    async_register_admin_service(hass, DOMAIN, "start_survey", start, schema=start_schema)
    hass.services.async_register(DOMAIN, "stop_survey", stop, schema=stop_schema)


async def _backfill(robot, loaders):
    try:
        if await robot.async_backfill(loaders):
            for floor in sorted({s.get("floor") for s in robot.data["evidence"]
                                 if isinstance(s.get("floor"), str)}):
                await robot.async_check(floor, "the runs made before this version")
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Robot calibration: the backfill from earlier runs failed")


async def async_shutdown_survey(hass, reason="BPS was unloaded"):
    """Cancel a running survey (the robot is sent home once) and release the
    calibration hold. Unload, reload and Home Assistant stop."""
    manager = hass.data.get(DOMAIN, {}).get("survey")
    if manager is not None:
        manager.unwatch_ha_stop()
        await manager.async_shutdown(reason)
    robot = hass.data.get(DOMAIN, {}).get("robot_calibration")
    if robot is not None:
        await robot.async_shutdown()


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class BPSSurveyAPI(HomeAssistantView):
    """The Robot survey tab's endpoint: GET the status (or a stored run),
    POST an action. Any logged-in user may look, and may Stop a run or send
    the robot home; everything else is for administrators."""

    url = "/api/bps/survey"
    name = "api:bps:survey"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        if not hass.data.get("bps_initialized"):
            # Views outlive an unload (aiohttp routes can't be removed).
            return web.json_response({"error": "BPS is not running"}, status=503)
        manager = get_survey_manager(hass)
        await manager.async_ensure_loaded()
        # A floor spelled another way since: the card finds its stops and its Undo.
        await robot_cal.get_robot_calibration(hass).async_match_floor_names(get_bps_data(hass))
        run_id = request.query.get("run")
        if run_id:
            # The id names a file below: only ids this code made get near one.
            summary = manager.find_run(run_id) if _RUN_ID_RE.match(run_id) else None
            if summary is None:
                return web.json_response({"error": "No such run"}, status=404)
            if request.query.get("raw") in ("1", "true", "yes"):
                # The file as written (_write_json: valid JSON, no NaN): a long
                # run's is megabytes, too much to parse and dump again on the
                # event loop.
                raw = await manager.async_read_raw_bytes(run_id)
                if raw is None:
                    return web.json_response({"error": "This run's raw data isn't on disk"}, status=404)
                return web.Response(body=raw, content_type="application/json")
            return web.json_response(_json_safe(summary))
        return web.json_response(_json_safe(manager.status(is_admin(request))))

    async def post(self, request):
        hass = request.app["hass"]
        if not hass.data.get("bps_initialized"):
            return web.json_response({"error": "BPS is not running"}, status=503)
        try:
            body = await request.json()
        except Exception:
            # Not just JSONDecodeError: a bad charset raises UnicodeDecodeError.
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "Body must be a JSON object"}, status=400)
        action = body.get("action")
        if action not in ACTIONS:
            return web.json_response({"error": f"Unknown action {action!r}"}, status=400)
        user = request.get("hass_user")
        admin = is_admin(request)
        if action not in ANYONE_ACTIONS and not admin:
            return web.json_response(dict(ADMIN_REQUIRED), status=400)
        manager = get_survey_manager(hass)
        await manager.async_ensure_loaded()
        # The user's context goes with every command, so HA's logbook (and its
        # permission checks) see who drove the robot.
        context = Context(user_id=getattr(user, "id", None))
        try:
            result = await manager.async_action(action, body, context)
        except SurveyError as e:
            return web.json_response(_json_safe(e.payload()), status=e.status)
        if result is None:
            result = manager.status(admin)
        return web.json_response(_json_safe(result))

