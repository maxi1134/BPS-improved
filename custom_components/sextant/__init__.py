import aiofiles
import aiofiles.os
import collections
import contextlib
import importlib
import importlib.util
import sys
import time
from pathlib import Path
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.frontend import async_remove_panel
from homeassistant.components import panel_custom
from homeassistant.components import persistent_notification
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_HOMEASSISTANT_STOP, UnitOfLength
from homeassistant.util.unit_conversion import DistanceConverter
from homeassistant.util import slugify
import numpy as np
from .solver_numpy import fit_point
import voluptuous as vol
from homeassistant.core import ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
import logging
import asyncio
from datetime import datetime, timezone
import math
import os
import json
import re
import difflib
import shapely
from shapely.geometry import Point, Polygon
from shapely.ops import nearest_points, unary_union
try:
    from shapely.validation import make_valid as shapely_make_valid
except ImportError:  # very old shapely
    shapely_make_valid = None
from asyncio import wait_for, TimeoutError

from .const import INVALID_RANGE_M
from .const import DOMAIN, DEFAULT_UPDATE_INTERVAL, FIT_ATTRIBUTES, OPTION_SHOW_SIDEBAR_PANEL, OPTION_UPDATE_INTERVAL
from .calibration import (
    DUMP_DEVICES_TIMEOUT_S,
    _scanner_token,
    apply_corrections,
    async_cancel_calibration,
    async_restore_calibration_state,
    async_shutdown_calibration,
    async_start_auto_if_enabled,
    get_calibration_state,
    refresh_receivers_from_coords,
    reset_corrections,
    save_calibration_state,
    set_auto_calibration,
    start_calibration,
)
from .storage import (
    maps_dir,
    migrate_maps_out_of_www,
    LAYOUT_LOCK,
    TRUTH_LOCK,
    get_layout,
    get_layout_for_edit,
    get_layout_version,
    load_fp_gains,
    load_habits,
    load_wifi_heat,
    load_layout,
    load_runtime,
    load_truth,
    save_truth,
    save_fp_gains,
    save_habits,
    save_wifi_heat,
    save_runtime,
    migrate_from_bps,
    migrate_legacy,
    save_layout,
)
from .const import ACCURACY_ENTITY_ID, HABIT_PAUSES_ENTITY_ID, HOUSEHOLD_FLOOR_ENTITY_ID, PEOPLE_HOME_ENTITY_ID, UNTRACKED_ENTITY_ID
from . import history as history_mod
from . import habits as habits_mod
from . import bermuda_source
from . import tag_battery
from . import layout_check
from . import election_log
from . import robots as robots_mod
from . import radars as radars_mod
from . import fingerprint
from . import floor_field
from . import registration
from . import truth as truth_mod
from . import persons as persons_mod
from . import kpi
from . import wifi as wifi_mod
from . import person_log as person_log_mod
from . import heat as heat_mod
from . import rooms as rooms_mod
from . import runtime as runtime_mod

_LOGGER = logging.getLogger(__name__)

FRONTEND_PATH = Path(__file__).parent / "frontend"

# Global data (the layout now lives in the Store; see storage.get_layout)
tracked_entities = []
new_global_data = {}
secToUpdate = DEFAULT_UPDATE_INTERVAL

# A refresh interval set for a while from the panel's countdown menu, to watch
# something move; it lapses by itself back to the configured interval. The
# smoothing and hold timers are wall clock (see SMOOTHING_REF_S), so a faster
# refresh gives more fixes, not jumpier ones.
INTERVAL_CHOICES = (5, 10, 30, 60)
INTERVAL_OVERRIDE_S = 15 * 60
_interval_override = {"secs": None, "until": 0.0}
_cycle_wake = None          # asyncio.Event: set to cut the current wait short
_cycle_last = {"at": None, "ms": None}   # when the last cycle finished, and how long it took


def cycle_interval(now=None):
    """Seconds between cycles right now: the panel's override while it lasts,
    else the configured interval."""
    now = time.time() if now is None else now
    o = _interval_override
    if o["secs"] and now < o["until"]:
        return float(o["secs"])
    o["secs"], o["until"] = None, 0.0
    return float(secToUpdate)


def set_interval_override(secs, now=None):
    """Refresh every ``secs`` for INTERVAL_OVERRIDE_S, or back to the configured
    interval (None, or the configured value). Takes effect at once: the wait
    for the next cycle is re-timed."""
    now = time.time() if now is None else now
    if secs is None or float(secs) == float(secToUpdate):
        _interval_override.update(secs=None, until=0.0)
    else:
        _interval_override.update(secs=float(secs), until=now + INTERVAL_OVERRIDE_S)
    if _cycle_wake is not None:
        _cycle_wake.set()
    return interval_info(now)


def interval_info(now=None):
    """The interval as the panel shows it."""
    secs = cycle_interval(now)
    return {
        "secs": secs,
        "configured": float(secToUpdate),
        "until": _interval_override["until"] if _interval_override["secs"] else None,
        "choices": sorted({*INTERVAL_CHOICES, int(secToUpdate)}),
        "last_cycle_at": _cycle_last["at"],
        "last_cycle_ms": _cycle_last["ms"],
    }


async def _wait_for_next_cycle():
    """Sleep the interval, re-timing when the panel changes it (a switch from
    60 s to 5 s should not sit out the rest of the minute) and when an
    override lapses mid-wait."""
    global _cycle_wake
    if _cycle_wake is None:
        _cycle_wake = asyncio.Event()
    started = time.time()
    while True:
        _cycle_wake.clear()
        now = time.time()
        left = cycle_interval(now) - (now - started)
        if left <= 0:
            return
        if _interval_override["secs"]:
            left = min(left, max(_interval_override["until"] - now, 0.05))
        try:
            await asyncio.wait_for(_cycle_wake.wait(), timeout=left)
        except asyncio.TimeoutError:
            pass
# A scanner Bermuda hasn't heard for this long is treated as offline; the
# liveness is polled from dump_devices every RECEIVER_DUMP_INTERVAL seconds.
RECEIVER_OFFLINE_SECS = 30
RECEIVER_DUMP_INTERVAL = 15
apitricords = []
# A thing not detected by any receiver for this long disappears from the
# map and its zone/floor sensors go to unknown. Override with a top-level
# "position_timeout" (seconds) in bpsdata.txt.
STALE_POSITION_SECS = 300

# --- Stale distance readings (per receiver, per thing) ----------------------
# A distance_to sensor keeps its last value when its scanner stops hearing the
# thing: the reading goes STUCK rather than unavailable (most visible on
# Bermuda's unfiltered distance entities, which have no timeout of their own).
# Fed to the solver, a stuck radius anchors the fix to a receiver that can no
# longer see the device. Readings older than this are dropped from the solve;
# override with a top-level "reading_max_age" (seconds) in the layout, or set it
# to 0 to disable the gate entirely.
#
# Raised from 30. Observed live on a real 48-receiver install (using the
# direct Bermuda API path in bermuda_source.py): "stale, dropped" rejections
# clustered almost entirely at exactly 30-31s old, with no long tail of much
# older readings, and enough of them that at least one thing went unsolved
# for a full 5 minutes and had its position cleared. That tight clustering
# right on the boundary, rather than a spread of ages, points to real per-pair
# advertise cadence (some scanner/device pairs just don't hear each other more
# often than ~30s - common when a BLE thing throttles its advertise rate
# while stationary to save battery) landing on a threshold with almost no
# margin, not to genuinely dead receivers (which would show much larger ages
# and wouldn't cluster this tightly). 45 gives that normal cadence headroom
# while still dropping anything actually stuck.
#
# Not fully isolated from a second, related variable: this gate's `age` now
# comes from Bermuda's own advert timestamp (the true "last heard" time)
# rather than an entity's last_updated, which is a step change in how this
# value is measured even though the intent - age since last heard - is the
# same. Whether that alone explains the clustering, or the real cadence was
# already this marginal and the entity path happened to mask it, was not
# separately isolated (the entity path cannot run concurrently to A/B, since
# the entities are disabled by design). Either way the fix is the same.
READING_MAX_AGE_SECS = 45

# --- Output-position smoothing (constant-velocity Kalman filter) -------------
# The published position is smoothed with a constant-velocity 2D Kalman filter
# (state [x, y, vx, vy]) instead of a fixed-length moving average. Unlike the
# old 3-sample mean, the filter carries a motion model, so it lags less while a
# thing is walking and settles more while it is still, and it adapts its gain
# to the estimated uncertainty rather than weighting every past fix equally.
#
# The noise parameters are defined in METRES (and metres/second) and converted
# into each floor's pixel space via the floor scale, so the filter behaves the
# same on maps of any resolution. They are deliberately "trusting": Sextant already
# reads Bermuda's smoothed rssi_distance (20-sample average + velocity gate), so
# the trilateration fixes fed in here are not raw-RSSI noisy. Tune KF_MEAS_NOISE_M
# up for more smoothing, or KF_ACCEL_NOISE_MS2 up for a snappier response.
KF_MEAS_NOISE_M = 1.5        # per-fix position uncertainty (m); larger = smoother
KF_ACCEL_NOISE_MS2 = 0.5     # expected acceleration (m/s^2) while moving; larger = more responsive
# The filter runs one step per positioning cycle, fifteen seconds apart, and
# at that step the process noise 0.5 m/s^2 allows is a position spread of
# tens of metres - so the filter trusted every new fix outright, smoothed
# nothing, and its velocity was the fix jitter divided by the cycle. An
# AirPods case on a table read 0.46 m/s, never counted as still, and its
# room flipped a hundred times a day on a 1.2 m jitter across a wall.
#
# So the filter has two speeds. While the fixes stay within what stillness
# explains it runs quiet, with this much smaller acceleration noise, and the
# estimate settles to an average over the last several cycles. When a fix
# lands further from the prediction than KF_MOVE_NIS allows (a normalised
# innovation, chi-squared with two degrees of freedom: 6 is about the 95th
# percentile), the thing is moving: the responsive noise takes over at once
# and stays for KF_MOVE_HOLD_S after the innovations calm down, so a
# pause mid-walk does not freeze the track. The hold is wall clock (it was
# three cycles, 45 s at the 15 s interval) so a faster refresh does not
# shorten it.
KF_ACCEL_NOISE_STILL_MS2 = 0.0005
KF_MOVE_NIS = 4.0
KF_MOVE_HOLD_S = 45.0
KF_INIT_VEL_UNC_MS = 1.0     # initial velocity uncertainty (m/s) at (re)init
KF_MAX_DT_S = 10.0           # cap the prediction step so a gap can't blow up P
# Gap beyond which the state is reset (the thing was away). This was 30 s on
# a 15 s cycle, so ONE missed cycle - a thing not heard for a moment, which
# happens on 14% of an AirPods case's cycles - started the filter over at
# the next raw fix, and nothing ever averaged. At 90 s it takes six missed
# cycles; a replay of a day's tracks found no further gain beyond that.
KF_MAX_GAP_S = 90.0
# Soft-gate scale for spiky per-receiver distances: a reading whose radius
# changed by this fraction versus the previous update is down-weighted to 0.5
# (was a hard 50% discard). Nothing is dropped, so the solver keeps enough
# points to fix a position even while every distance is legitimately changing
# during movement.
RADIUS_JUMP_TOL = 0.5
# Robust-loss knee for the trilateration solver, in units of the objective's
# residual (~relative radius error). soft_l1 down-weights any receiver whose
# radius disagrees with the fit by more than ~this fraction, so one persistently
# wrong (through-wall / body-shadowed) reading can't drag the position — the
# temporal jump gate only sees a one-tick change and is blind to a steady liar.
SOLVER_ROBUST_F_SCALE = 0.3
# The fit stops when a step moves it by less than this fraction of its
# coordinates (pixels: about 0.01 px on a 1000 px plan). The solver's own 1e-8
# spent a third of its evaluations polishing below a tenth of a millimetre;
# on 3000 synthetic fits this moved the median fix 0.04 mm, the 99th
# percentile 6 cm, and the error against the true position not at all.
SOLVER_XTOL = 1e-5
# Multi-start (see trilaterate()) solves up to 3x per thing per cycle to
# escape local minima. That's only needed when something could have actually
# changed since last cycle; a stationary thing gains nothing from starting
# fresh from the centroid every tick when last cycle's own answer is right
# there. _jump_weight() already scores this per-point (1.0 = unchanged since
# last update); the minimum across a floor's points must clear this before
# trilaterate() is allowed to skip straight to a single solve from the
# previous fix. Comfortably above _jump_weight's own 0.5 spike-gate floor, so
# a receiver that's merely started to drift still forces the full battery.
STABLE_HINT_MIN_JUMP_WEIGHT = 0.85

# Uploaded floor-plan maps: accepted image extensions and a size cap. Client
# filenames are never trusted for filesystem paths (see _safe_maps_child).
# .jfif/.jpe are ordinary JPEG variants a browser's image/jpeg picker yields.
_ALLOWED_MAP_EXTS = {
    ".png", ".jpg", ".jpeg", ".jfif", ".jpe", ".gif", ".webp", ".bmp", ".svg", ".avif",
}
MAX_MAP_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB
# Thing icons are served from www/ (public, unauthenticated): raster
# images only — an .svg or .html there would run script on HA's own origin.
_ALLOWED_ICON_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_ICON_UPLOAD_BYTES = 2 * 1024 * 1024  # 2 MB
# Room for the form's other fields (the layout JSON) around the file itself.
UPLOAD_FORM_SLACK_BYTES = 4 * 1024 * 1024


def _too_large(request, limit) -> bool:
    """The request says up front it is bigger than ``limit`` plus the form
    around it: refused before anything is read into memory."""
    length = getattr(request, "content_length", None)
    return isinstance(length, int) and length > limit + UPLOAD_FORM_SLACK_BYTES


def _is_admin_request(request) -> bool:
    """Whether the authenticated user behind a view request is an administrator.

    Home Assistant's views only check for a valid login; anything that
    changes the layout or writes files under www/ is an administrator's job.
    """
    user = request.get("hass_user")
    return bool(user is not None and getattr(user, "is_admin", False))


def _admin_only(request):
    """A 403 response for a non-admin caller, or None."""
    if _is_admin_request(request):
        return None
    return web.Response(status=403, text="Administrators only")
# Non-map files that live in www/sextant_maps and must never be deletable via the
# save_text "remove" field (that field is only meant to drop an old map image).
_PROTECTED_MAPS_FILES = {"bpsdata.txt", "sextant_calibration_state.json"}


def _map_key(name):
    """A map file or floor name as the panel's mapUrlFor matches them."""
    return re.sub(r"[\s_-]+", "", re.sub(r"\.[a-z0-9]+$", "", str(name).lower()))


def _map_taken(maps_path, filename):
    """A map is already there for this name, under any extension."""
    key = _map_key(filename)
    return any(p.is_file() and _map_key(p.name) == key for p in Path(maps_path).iterdir())


def _safe_maps_child(maps_path, raw_name, allowed_exts=None):
    """Resolve raw_name to a path guaranteed to sit directly inside maps_path.

    Returns the resolved Path, or None if raw_name is unsafe. Path(name).name
    strips any directory component (so '../x' and '/etc/x' both collapse to a
    bare filename), and the resolved result is re-checked against maps_path as
    belt-and-suspenders. Client-supplied filenames must never reach the
    filesystem unfiltered (unauthenticated write endpoints, issue: audit #2).
    """
    if not raw_name:
        return None
    name = Path(str(raw_name)).name
    if not name or name in (".", ".."):
        return None
    if allowed_exts is not None and Path(name).suffix.lower() not in allowed_exts:
        return None
    base = Path(maps_path).resolve()
    target = (base / name).resolve()
    try:
        if not target.is_relative_to(base):
            return None
    except AttributeError:  # Python < 3.9 (HA is 3.12+; defensive only)
        if base != target and base not in target.parents:
            return None
    return target

# --- Receiver mount heights (optional per-receiver "height", metres) ---------
# Bermuda's distance estimates are line-of-sight SLANT ranges, but the map
# solve is 2D: a ceiling probe reading 2.3 m to a thing right below it is
# really ~0.6 m away horizontally. When a receiver's mount height is set in
# the panel, the vertical leg is removed before trilateration
# (horizontal = sqrt(slant^2 - dz^2)). Things are assumed to be carried at
# THING_HEIGHT_M above the floor; override with a top-level
# "thing_height" (metres) in bpsdata.txt. A robot vacuum runs along the
# floor, so its thing is assumed to be ROBOT_HEIGHT_M up unless set.
THING_HEIGHT_M = 1.0
ROBOT_HEIGHT_M = 0.1

# --- Per-thing reference-power trim (issue #92) -----------------------------
# Bermuda turns RSSI into distance with an exponential path-loss model,
# d = 10 ** ((ref_power - rssi) / (10 * attenuation)). Cheap beacons vary in
# transmit power, so one Bermuda ref_power can read consistently long or short
# for a given tag. Sextant can't change Bermuda's config, but an offset of `delta`
# dB on ref_power is exactly a MULTIPLICATIVE scale on every distance from that
# thing: 10 ** (delta / (10 * attenuation)). So a per-thing offset (stored
# in metres-free dB under the top-level "thing_ref_offsets" map) is applied
# here as a distance factor — tunable live from the panel while watching the
# map, and portable back into Bermuda's own ref_power once a value is found.
# The exponent below is Bermuda's default attenuation; a user whose Bermuda
# uses a different one still gets a monotonic trim, just on a slightly
# different dB scale (this is a relative knob, not a calibrated instrument).
PATH_LOSS_EXPONENT = 3.0
THING_REF_OFFSET_MAX_DB = 20.0  # +/- range accepted from the panel/API
# The same trim, learned: each fix says how its fitted ranges compare with the
# measured ones, and a thing whose radio reads long or short shows it as a
# ratio that stays off 1 whichever proxies hear it (ESPresense solves the same
# per-device scale inside its fit). Learned on every fix and reported as
# range_scale; applied to the ranges only when range_auto_scale is on.
RANGE_SCALE_ALPHA = 0.05      # per fix, times the fix's confidence: minutes, not cycles
RANGE_SCALE_MIN, RANGE_SCALE_MAX = 0.5, 1.5
RANGE_SCALE_MIN_PROX = 4      # three ranges fit two unknowns too easily to judge a scale
_range_scale = {}             # entity -> learned multiplier on its distances


def _range_ratio(fix, weighted, scale):
    """Fitted over measured slant range for one fix, as a weighted geometric mean.

    Below 1 means the thing reads farther than where the fit put it. None when
    fewer than RANGE_SCALE_MIN_PROX readings can say: a reading at the clamp
    radius is the thing sitting on a proxy, where the height guess decides the
    ratio. Far readings count for less (1/slant), since those are the ones a
    wall has stretched.
    """
    if fix is None or not scale:
        return None
    floor_px = MIN_WEIGHT_RADIUS_M * scale
    metre_px = max(scale, floor_px)
    num = den = 0.0
    n = 0
    for pt in weighted:
        if len(pt) < 5:
            continue
        x, y, r, w, slant = pt[0], pt[1], pt[2], pt[3], pt[4]
        if not (w > 0 and slant > floor_px and r > floor_px):
            continue
        fitted = math.sqrt((x - fix[0]) ** 2 + (y - fix[1]) ** 2 + max(slant * slant - r * r, 0.0))
        if fitted <= 0:
            continue
        ww = w / max(slant, metre_px)
        num += ww * math.log(fitted / slant)
        den += ww
        n += 1
    return math.exp(num / den) if n >= RANGE_SCALE_MIN_PROX and den > 0 else None


def _learn_range_scale(entity, ratio, conf, applied):
    """Move this thing's range scale toward ``applied * ratio`` (log-space average).

    ``applied`` is the scale its ranges were already multiplied by this cycle:
    with the scale in use that makes each fix correct what is left, and with
    it off the same line averages the whole error, so the published number
    reads much the same either way (a little nearer 1 when off, because the
    fit hides part of a uniform error in the position).
    """
    if ratio is None or not ratio > 0 or not math.isfinite(ratio):
        return
    a = RANGE_SCALE_ALPHA * max(0.0, min(1.0, float(conf or 0.0)))
    new = _range_scale.get(entity, 1.0) ** (1.0 - a) * (applied * ratio) ** a
    _range_scale[entity] = min(RANGE_SCALE_MAX, max(RANGE_SCALE_MIN, new))


def _applied_range_scale(data, entity):
    """The learned scale this thing's ranges are multiplied by: 1.0 unless range_auto_scale is on."""
    return _range_scale.get(entity, 1.0) if _tuning(data, "range_auto_scale") else 1.0
# Slant->horizontal legitimately produces very short radii (thing nearly
# under a ceiling probe). The solver's geometric 1/r^2 weight would explode
# there and let that one receiver dominate the fit, so for WEIGHTING (not for
# the residual) radii are clamped to this physical minimum, converted to each
# floor's pixel scale.
MIN_WEIGHT_RADIUS_M = 0.5

# --- Floor election by hypothesis competition ---------------------------------
# The floor used to be elected by the single nearest receiver — one noisy
# reading through a ceiling could steal the thing for a cycle (kitchen <->
# bedroom flapping, issue #94). Now every plausible floor is SOLVED and
# SCORED: the fit's agreement with all of that floor's receivers feeds a
# smoothed per-floor probability, and the elected floor only changes when a
# challenger clearly and persistently outscores the incumbent.
FLOOR_CANDIDATES = 3         # solve at most this many floors per cycle
# Cross-floor shadow fix (logged only, see _cross_floor_points): a slant longer
# than this through a slab says little, and a borrowed reading counts for half
# because the slab's own loss is not corrected yet.
CROSS_FLOOR_MAX_M = 6.0
CROSS_FLOOR_WEIGHT = 0.5
# A floor with fewer than three receivers is placed by its fingerprint alone
# only when the nearest reads within this (m). The same 3 m as
# outside_faint_m: inside, a thing's nearest proxy read 0.25-1.5 m.
FP_ONLY_MAX_NEAREST_M = 3.0
FLOOR_PROB_SMOOTHING = 0.7   # EMA weight on the previous probability
FLOOR_SWITCH_MARGIN = 0.05   # probability lead that starts/keeps a challenge
# Dwell is WALL-CLOCK, not cycles: "three cycles" was 30 s at the default
# interval, and 20 of 39 floor changes in a 12 h sample were A->B->A flips.
# The default lives in TUNING_SPEC ("floor_switch_secs") so it can be changed
# live; this is the fallback when _elect_floor is called without one.
FLOOR_SWITCH_SECS = 60.0
# A challenger ahead by any amount, unbroken, for this many switch_secs (and
# at least FLOOR_LASTING_LEAD_MIN_S) takes the floor whatever the margin.
FLOOR_LASTING_LEAD_X = 4.0
FLOOR_LASTING_LEAD_MIN_S = 120.0
# ...and this long while the thing is still in a locked room (_elect_floor's held).
# Was 900: David's watch, up from the basement to the kitchen, read Basement for nine
# minutes. A 24 h replay at 300 s cost Meg and Willow two more floor changes each.
FLOOR_HELD_LEAD_S = 300.0
# A thing shut in a room is let out when another floor starts out-scoring its own within
# DOOR_OUT_START_S of the door shutting and keeps it up, every cycle, for DOOR_OUT_LEAD_S:
# it was on its way out when the door closed behind it (David's phone, 2026-11-29 05:23:
# the floor below led every cycle from 10 s after the close). Over 24 h of closes, the
# longest such run for a thing that stayed inside was 23 s (Michelle's phone, Willow).
DOOR_OUT_START_S = 60.0
DOOR_OUT_LEAD_S = 40.0
# shortcut: fixed, not a tuning value; make it one if a house needs another ratio.
FLOOR_NEAR_RATIO = 0.5
FLOOR_DARK_GRACE_S = 45.0    # how long a dark incumbent holds everything frozen (was 3 cycles at 15 s)

# The smoothing weights (FLOOR_PROB_SMOOTHING, zone_prob_smoothing) are the
# weight kept per SMOOTHING_REF_S of wall clock - the interval they were tuned
# at - not per cycle. A cycle dt seconds after the last keeps
# weight ** (dt / SMOOTHING_REF_S), so a faster refresh gives more, smaller
# steps and the same smoothing in seconds: the data is not made jumpier.
SMOOTHING_REF_S = 15.0
# A longer gap counts as this long: a thing unheard for ten minutes should not
# have its whole smoothed history replaced by the one fix it comes back with.
SMOOTHING_MAX_STEP_S = 60.0


def _step_weight(weight, last, now):
    """The smoothing weight to keep for a step from ``last`` to ``now`` (see
    SMOOTHING_REF_S). With no previous step, the weight as tuned."""
    if last is None or now is None:
        return weight
    dt = min(max(float(now) - float(last), 0.0), SMOOTHING_MAX_STEP_S)
    return weight ** (dt / SMOOTHING_REF_S)
FLOOR_RESIDUAL_SCALE_M = 2.0 # weighted RMS residual (m) at which fit quality = 0.5
COVERAGE_TARGET_N = 5.0      # heard receivers at which the coverage term saturates

# No-go zones (issue #60): areas a thing can't physically be — the upper
# footprint of a double-height foyer/great room open to the floor below.
# When a floor's fit lands in one of its no-go zones the fit is impossible on
# THAT floor, so its election confidence is multiplied down: the competition
# then prefers the floor where the same spot is a real room (the open space
# means that floor's receivers already hear the thing and solve it as a
# candidate). The penalty only DOWN-WEIGHTS — a no-go floor that is the sole
# candidate still wins and its position is snapped out to the nearest allowed
# zone — so a thing is never left position-less.
NO_GO_CONF_PENALTY = 0.15
# A fit only just inside a no-go zone is within the fit's own error (about a
# metre) of the walkway beside it: Jack's watch in a bedroom beside the Foyer
# Upper void fitted 0.5-0.7 m into it and lost its floor to the room below.
# No penalty within NO_GO_GRACE_M of the edge, the full one from NO_GO_FULL_M
# in, linear between.
NO_GO_GRACE_M = 0.75
NO_GO_FULL_M = 1.5
# When snapping a fix out of dead space, grow the no-go footprint by this many
# pixels before subtracting it from the allowed region, so the snap target's
# boundary sits clear of the (boundary-inclusive) no-go edge rather than
# exactly on it — otherwise the snapped point still reads as "in the no-go
# zone" to covers()-based tests.
NO_GO_SNAP_MARGIN_PX = 3.0
# A fix inside a no-go void says nothing about which side of the void the
# thing is on, so the snap out of it keeps the thing's current room while that
# room's wall is within this many metres of the nearest one. Robin's watch on
# her bedside table solved into the foyer void between her room and Jamie's,
# about equally far from both walls; snapped memorylessly it went to her wall,
# then his, 2.5 m apart, and the room flipped 50 times in a morning. Really
# crossing a void means walking round it, through rooms, where nothing snaps.
NO_GO_SNAP_STICK_M = 1.5

# Per-thing election state, all reset when the thing is pruned:
# smoothed floor probabilities (entity -> {floor name: P}), the pending
# challenge (a floor out-scoring the incumbent, counted per cycle: entity ->
# {"floor": name, "count": n}), and since when the incumbent floor has been
# dark (unsolvable) while a competitor solved (entity -> wall clock).
_floor_probability = {}
_floor_probability_at = {}   # entity -> when its probabilities last moved
_floor_challenge = {}
_floor_dark_cycles = {}
# When the incumbent floor was elected (wall clock), for the tenure bonus.
_floor_since = {}

# Per-thing Kalman state: entity -> {"x": np.array(4), "P": np.array(4,4),
# "ts": float, "floor": str}. Reset on floor change, long gap, or prune.
_kf_position_state = {}

# Per-thing zone election state (see _elect_zone) and the published
# sub-zone's dwell state (see _elect_subzone). Reset on floor change and
# on prune, like the Kalman state.
_zone_state = {}
_shut_in = {}   # entity -> (floor, room, door's last_changed or None) it was in when that room's door shut
_let_out = {}   # entity -> the _shut_in entry _door_let_out ended: that shutting does not shut it in again
_behind_since = {}   # entity -> (floor, since): another floor's raw score has led this one every cycle since
_habits = habits_mod.new_store()   # where each thing usually is, by day type and hour (habits.py)
_habits_last = {}                   # entity -> when it was last counted into _habits
_habits_step = {}                   # entity -> (when, since, room key): the step just counted into its room
_local_tz = None                    # the house's time zone, for the hour of the day
HABIT_CONFIDENT_SHARE = 0.8         # an election counts toward the habits only when this sure
_subzone_state = {}
# thing -> {"out_since", "in_since", "outside"}: the outside-the-house election.
_outside_state = {}
_tag_beacons: dict = {}  # slug -> its latest advert's iBeacon minors (tag_battery.beacons_now), for the election log
_minor_counts: dict = {}  # slug -> Counter of the cycles each motion-slot minor was heard in
MINOR_COUNTS_CAP = 2000   # about three hours of cycles; past it every count halves
_last_moving: dict = {}   # slug -> when its collar last said it was moving
_shown_activity: dict = {}  # slug -> the activity its sensors last showed, kept through a cycle that heard no frame
_activity_at: dict = {}     # slug -> when its collar last gave an activity
ACTIVITY_KEEP_S = 120.0     # how long the last activity stays shown with no frame; then the collar is not being heard


def _shown(entity, activity, now):
    """The activity to show: this cycle's, else the last one for ACTIVITY_KEEP_S, so a cycle with no frame
    neither drops it nor, once the collar has gone quiet, keeps a stale one."""
    if activity:
        _activity_at[entity] = now
    elif now - _activity_at.get(entity, float("-inf")) > ACTIVITY_KEEP_S:
        _shown_activity.pop(entity, None)
    shown = _shown_activity[entity] = activity or _shown_activity.get(entity)
    return shown


def _activity(entity, beacon):
    """"still", "moving", "shake" or "fall" for a tag with motion slots, from this cycle's beacon; else None.

    A Holy-IoT collar whose frames are in tag_battery.SLOTS says which: Fall over Shake over still.
    Any other is learned:

    A collar with motion slots (Holy-IoT: Shake, Fall) sends its own minor
    while one is triggered, and its resting slot's minor otherwise. A tag
    that has been heard sending more than one minor has motion slots; the
    minor it sends most is its resting one. A cycle that heard only that
    one is still; one that heard any other is moving. A tag with a single
    minor, or a cycle with no frame, says nothing.
    The counts are kept in the runtime snapshot, and halve past MINOR_COUNTS_CAP so a collar given
    new slots learns its new resting minor within hours.
    """
    seen = (beacon or {}).get("seen")
    if not seen:
        return None
    counts = _minor_counts.setdefault(entity, collections.Counter())
    counts.update(seen)
    if sum(counts.values()) > MINOR_COUNTS_CAP:
        halved = {minor: c // 2 for minor, c in counts.items() if c > 1}
        counts.clear()
        counts.update(halved)
    if (beacon or {}).get("holy"):
        kinds = {tag_battery.SLOTS.get(tuple(f)) for f in beacon.get("slots") or ()}
        for kind in ("fall", "shake", "still"):
            if kind in kinds:
                return kind
    if len(counts) < 2:
        return None
    still = counts.most_common(1)[0][0]
    return "still" if set(seen) == {still} else "moving"


def _still_hold(entity, activity, now, layout):
    """Whether the room election should hold: the collar has said still for motion_settle_secs.

    Not from the first still cycle: a walk into the next room ends before the
    election has followed it there (Leela, pantry to Morning Room: still 26 s
    before the switch), and holding then would keep her in the room she left.
    """
    if activity not in (None, "still"):   # moving, shake or fall
        _last_moving[entity] = now
    return (activity == "still" and bool(_tuning(layout, "motion_hold"))
            and now - _last_moving.get(entity, now) >= _tuning(layout, "motion_settle_secs"))


def _faint_signal(n_prox, nearest_m, max_prox, far_m, near_m):
    """How a dog's fit reads, for _outside_election: ``"out"`` when few
    proxies hear it and the nearest is far (``n_prox <= max_prox`` and
    ``nearest_m >= far_m``), ``"in"`` once one is close (``nearest_m <
    near_m``), ``"between"`` otherwise. Primrose's day: inside, 8-19 proxies
    and the nearest 0.25-1.5 m; in the garden, 1-6 proxies and the nearest
    2.3-10 m. A garden fix lands inside the Garage or Kitchen polygon all
    the same (there is no proxy out there to pull it out), so the distance
    rule alone never fired for her."""
    if not isinstance(nearest_m, (int, float)):
        return "between"
    if nearest_m >= far_m and (n_prox or 0) <= max_prox:
        return "out"
    if nearest_m < near_m:
        return "in"
    return "between"


def _outside_election(entity, dist_m, margin_m, secs, now, faint=None):
    """Whether a thing reads "outside the house": its smoothed fix has been more
    than ``margin_m`` beyond every room for ``secs`` (and is back inside the
    margin for ``secs`` before it reads inside again). ``dist_m`` is None when
    there is no plan to measure against. Snapping a far-off fix into the
    nearest room is what said "Kitchen" for a pet in the garden.

    ``faint`` is a dog's second way out (_faint_signal): ``"out"`` counts
    like a far fix, ``"in"`` like a near one, and ``"between"`` holds an
    outside dog outside until a proxy is close again. None for everything
    that is not a dog."""
    st = _outside_state.setdefault(entity, {"out_since": None, "in_since": None, "outside": False})
    far = dist_m is not None and margin_m > 0 and dist_m > margin_m
    if (dist_m is None or margin_m <= 0) and faint is None:
        if st["outside"]:
            st.update(outside_at=None, back_at=now)   # a spell cut short (an upstairs floor, rule off) ends now
        st.update(out_since=None, in_since=None, outside=False)
        return False
    if faint == "between" and st["outside"] and not far:
        return True
    if far or faint == "out":
        st["in_since"] = None
        if st["out_since"] is None:
            st["out_since"] = now
        if not st["outside"] and now - st["out_since"] >= secs:
            st["outside"] = True
            st["outside_at"] = st["out_since"]   # when the spell began: the Occupancy popup's "Out for"
    else:
        st["out_since"] = None
        if st["in_since"] is None:
            st["in_since"] = now
        if st["outside"] and now - st["in_since"] >= secs:
            st["outside"] = False
            st["outside_at"] = None
            st["back_at"] = st["in_since"]   # the room it comes back to may have stayed elected all along
    return st["outside"]


def _ground_floor(layout, floor_name):
    """Whether a floor is the ground floor (level 0), the only one a thing can
    walk Outside from. A floor with no level counts only when no floor is level 0
    (a one-floor plan often has none). An old layout may hold the level as text."""
    def level(f):
        try:
            return None if isinstance(f.get("level"), bool) else float(f.get("level"))
        except (TypeError, ValueError):
            return None
    floors = [f for f in (layout or {}).get("floor") or [] if isinstance(f, dict)]
    mine = next((level(f) for f in floors if f.get("name") == floor_name), None)
    return mine == 0 or (mine is None and all(level(f) != 0 for f in floors))


def _new_zone_state(floor_name, now):
    """A thing's room election, before it has any evidence.

    The elections index these dicts by name, so every key has to be here
    whether or not it has a value yet. It doubles as the shape a restored
    state is filled out against (see _restore_runtime): a snapshot written by
    an older release, or one whose keys a later release added to, then comes
    back readable instead of raising on the first cycle.
    """
    return {
        "floor": floor_name, "zone": None, "since": now, "probs": {},
        "challenge": None, "still_since": None, "moving_since": None,
        "away_since": None, "outvoted_since": None, "locked": False, "born": now,
        "probs_at": None,
    }


def _new_subzone_state(floor_name, zone, now):
    """A thing's spot election, before it has any evidence (see _new_zone_state)."""
    return {"floor": floor_name, "zone": zone, "value": ("unknown", zone), "probs": {},
            "pending": None, "since": now, "probs_at": None}


# Near-field anchor per thing: {"slug", "floor", "since", "pending": (slug, since) | None}
_anchor_state = {}

# --- Runtime tuning (sextant.set_tuning) ------------------------------------------
# Knobs for the accuracy work that are safe to flip on a live install without
# a code change. They live under a top-level "tuning" map in the layout store
# and are set through the sextant.set_tuning service (never by editing
# .storage/sextant under a running HA, which is silently lost on the next save).
# Each entry is (default, type, min, max) for numbers, (default, bool) for
# switches, or (default, str, allowed) for choices.
TUNING_SPEC = {
    # Which per-pair distance feeds the solver. "bermuda" is Bermuda's own
    # smoothed distance: a running-minimum-biased average built for "which
    # scanner is nearest", which lags on the way out and reads far receivers
    # short - and a short far receiver drags a least-squares fit toward it.
    # "median" takes the median of the recent raw RSSI samples and converts it
    # with the same path-loss parameters Bermuda used: symmetric, no low bias.
    # It needs a Bermuda build with the rssi_history feature and falls back to
    # "bermuda" per reading when history is missing or too thin.
    "distance_estimator": ("bermuda", str, ("bermuda", "median")),
    "median_window_secs": (15.0, float, 3.0, 120.0),    # samples newer than this
    "median_min_samples": (3, int, 1, 20),              # fewer -> fall back
    # A reading is stale after this many times the gap at which its receiver
    # usually hears the thing (floor STALE_FLOOR_SECS, cap reading_max_age);
    # 0 = reading_max_age alone. Needs the median estimator's history.
    "stale_interval_factor": (5.0, float, 0.0, 30.0),
    # Receivers per solve: everything within solver_near_always metres, plus
    # the nearest solver_max_receivers (0 = unlimited); readings beyond
    # solver_max_range (0 = no cap) are dropped unless needed to reach three
    # points. At 8 m and beyond a BLE range estimate is mostly noise, and the
    # 1/r^2 weight does not zero it out.
    "solver_max_receivers": (8, int, 0, 100),
    "solver_max_range": (12.0, float, 0.0, 100.0),
    "solver_near_always": (3.0, float, 0.0, 50.0),
    # Zone election (see _elect_zone). Off = publish the instantaneous zone.
    "zone_hysteresis": (True, bool),
    "motion_hold": (True, bool),   # a motion collar that says it is still keeps its room...
    "motion_settle_secs": (60.0, float, 0.0, 600.0),   # ...once it has been still this long
    "motion_hold_secs": (180.0, float, 0.0, 3600.0),   # ...unless another room leads for this long
    "zone_prob_smoothing": (0.6, float, 0.0, 0.95),     # EMA weight on the previous probability
    "zone_switch_margin": (0.15, float, 0.0, 1.0),      # lead a challenger needs
    "zone_switch_secs": (20.0, float, 0.0, 600.0),      # ...held this long, wall clock
    # A far move - to a room on the same floor that is not a neighbour of the
    # current one (outlines more than kpi.NEIGHBOUR_REACH_M apart) - needs
    # more: this lead, held this long, whichever of the pair is the larger.
    # Walking there passes through rooms between, which a real move shows;
    # a fix that jumps straight across does not. 0 = no more than any move.
    "far_move_margin": (0.3, float, 0.0, 1.0),
    "far_move_secs": (45.0, float, 0.0, 600.0),
    "stationary_speed": (0.3, float, 0.0, 5.0),         # m/s; below this the thing is still
    "stationary_secs": (20.0, float, 0.0, 600.0),       # still this long -> zone locked
    # Outside the house (see _outside_election): the smoothed fix this far
    # beyond every room for this long reads "Outside" instead of being
    # snapped into the nearest room. 0 metres = never.
    "outside_margin_m": (1.0, float, 0.0, 30.0),
    "outside_secs": (45.0, float, 0.0, 600.0),
    # A dog's second way out (see _faint_signal): heard by no more than
    # outside_faint_prox proxies with the nearest outside_faint_m or more
    # away, for outside_secs, reads "Outside" even when the fix lands in a
    # room; back inside once a proxy is within outside_near_m. 0 proxies = off.
    "outside_faint_prox": (6.0, float, 0.0, 50.0),
    "outside_faint_m": (3.0, float, 0.5, 30.0),
    "outside_near_m": (1.5, float, 0.1, 10.0),
    "zone_unlock_margin": (1.0, float, 0.0, 20.0),      # m outside the locked zone...
    "zone_unlock_secs": (30.0, float, 0.0, 600.0),      # ...for this long -> unlocked
    # No lock until a thing has been tracked this long since Sextant started
    # (or since it changed floor): the first fixes after a restart wander, and
    # a phone on a kitchen counter was locked into the foyer next door that way.
    "zone_lock_warmup_secs": (120.0, float, 0.0, 3600.0),
    "subzone_switch_secs": (20.0, float, 0.0, 600.0),
    # Sub-zone election (see _elect_subzone): the smoothed share of the fix's
    # uncertainty that must fall inside a sub-zone before it is entered, and
    # how far (m) outside its polygon the fix must sit before it is left.
    "subzone_enter_prob": (0.5, float, 0.1, 0.95),
    "subzone_unlock_margin": (1.0, float, 0.0, 5.0),
    # How far a still thing's fix must leave its spot before the room lock
    # stops holding it there. A watch on a 0.7 x 0.5 m bedside table wanders
    # 1-2 m while it lies there, so the ordinary margin would drop it every
    # night; a cat that crossed the room is metres away and should be let go.
    "subzone_lock_release_m": (2.5, float, 0.5, 20.0),
    # A spot with a proxy on it (a bedside table, a desk): the proxy hearing the
    # thing close, and clearly closer than every other proxy, counts as the thing
    # being in the spot - direct evidence, where the position estimate is as
    # wide as the furniture. Full weight within spot_proxy_near_m, none from
    # spot_proxy_far_m; full when every other proxy reads spot_proxy_ratio times
    # farther, none when one reads within 1.25x (see _spot_proxy_evidence).
    "spot_proxy_near_m": (1.2, float, 0.1, 5.0),
    "spot_proxy_far_m": (2.0, float, 0.2, 10.0),
    "spot_proxy_ratio": (2.0, float, 1.3, 10.0),
    # Floor election dwell (see _elect_floor).
    "floor_switch_secs": (FLOOR_SWITCH_SECS, float, 0.0, 3600.0),
    # The lead a challenger floor needs before its dwell starts. 0.05 lets a
    # near-tie (a phone on the floor above a strong proxy) drift between two
    # floors on a half-hour period; 0.10 held Robin's phone on its floor all
    # night in replay with the cats' moves untouched.
    "floor_switch_margin": (FLOOR_SWITCH_MARGIN, float, 0.0, 0.5),
    "floor_tenure_bonus": (0.05, float, 0.0, 0.5),      # extra margin at full tenure
    "floor_tenure_full_secs": (600.0, float, 1.0, 86400.0),
    # How much a floor's confidence is scaled by how near its nearest receiver
    # is, relative to the nearest receiver on any competing floor (see
    # _proximity_weighted_scores). 0 = pure fit-quality election.
    "floor_proximity_weight": (0.5, float, 0.0, 1.0),
    # How much the access point a person's phone or watch is joined to sways
    # the floor election of their phone and watch: a floor that access point
    # never means (its learned footprint, wifi.py) scores this much less. Low
    # by default: Wi-Fi association is sticky, a phone keeps the kitchen's
    # access point for a while after going upstairs. 0 = off.
    "wifi_floor_weight": (0.25, float, 0.0, 1.0),
    # How that weight combines fit and proximity (see _proximity_weighted_scores).
    # "gated": conf x ((1 - w) + w x prox) - a poor fit caps the floor however
    # near its proxies. "geometric": conf^(1 - w) x prox^w - the weighted
    # geometric mean, where a poor fit costs a floor less than a far nearest
    # proxy does. A phone on a bedside table next to an open foyer solves a
    # metre over the void every few cycles; the no-go penalty then cut its
    # own floor's fit to 0.15 and the floor below, hearing it through the
    # slab at much the same range, won for half the night. Geometric at 0.7
    # with floor_switch_margin 0.10 replayed that night at 0 % wrong and
    # halved every floor change in the house; gated at any weight did not.
    "floor_proximity_blend": ("gated", str, ("gated", "geometric")),
    # How many of a floor's nearest receivers that proximity term averages.
    # One receiver straight through a wood floor can read nearer than the
    # receivers in the room (a dog on the sun-room floor: basement 1.7 m,
    # ground 1.9 m); the three nearest cannot (3.1 m vs 4.9 m).
    "floor_proximity_k": (3, int, 1, 8),
    # ...unless the nearest reads under this and no other floor has a reading
    # within twice it (FLOOR_NEAR_RATIO): then it alone is the floor's
    # proximity. A phone 0.4 m from a bedside proxy, the room's others 3 m
    # off, averaged 2.4 m, level with three ceiling relays on the floor
    # below, and dropped to the kitchen six times in a night. Without the
    # ratio, ceiling lights reading short through the slab made it worse
    # (a day replayed: 5 % more wrong cycles; with it, 3 % fewer). 0 = off.
    "floor_proximity_near_m": (1.0, float, 0.0, 10.0),
    # Where receiver calibration writes its corrections. "sextant": a per-receiver
    # distance multiplier in this layout (the original behaviour). "bermuda":
    # the equivalent per-scanner rssi offset written into Bermuda itself
    # (needs a Bermuda build with the rssi_offsets API), so Bermuda's own
    # area/distance sensors are corrected too and Sextant applies nothing twice.
    "calibration_target": ("sextant", str, ("sextant", "bermuda")),
    # Close-range fade (see _close_range_correction). Calibration fits one
    # stretch per receiver from proxy pairs metres apart; a receiver that hears
    # its siblings short gets stretched, and that stretch pushes a thing lying
    # right beside it away from it. So a stretching correction (> 1) fades out
    # below correction_fade_far_m and is gone by correction_fade_near_m.
    # Shrinking corrections (< 1) are always applied in full. Off = the
    # correction everywhere, as before 3.17.6.
    "correction_close_fade": (True, bool),
    "correction_fade_near_m": (1.0, float, 0.0, 10.0),
    "correction_fade_far_m": (2.5, float, 0.1, 20.0),
    # Fingerprint fusion (fingerprint.py). "geometric" is the trilateration
    # alone. "fingerprint" places the thing at the best-matching reference
    # receivers and only falls back to the fit where no reference exists.
    # "fused" blends both: the fix is (1 - fingerprint_weight) x geometric +
    # fingerprint_weight x fingerprint, and each floor's election confidence
    # is blended the same way with fingerprint_floor_weight. Either non-
    # geometric mode also lets a floor with fewer than three receivers
    # compete, on its fingerprint alone.
    "position_estimator": ("geometric", str, ("geometric", "fingerprint", "fused")),
    "fingerprint_weight": (0.5, float, 0.0, 1.0),
    "fingerprint_floor_weight": (0.5, float, 0.0, 1.0),
    "fingerprint_k": (3, int, 1, 8),                    # references averaged per fix
    "fingerprint_missing_m": (12.0, float, 2.0, 50.0),  # "not heard" counts as this far
    "fingerprint_ref_gain": (1.0, float, 0.25, 4.0),    # probe beacons hotter (<1) / cooler (>1) than things
    # Learn the rest of that gain from the things themselves: every match
    # yields the median ratio between the thing's ranges and its best
    # reference's, and the learned factor (fingerprint.ReferenceDB.learn)
    # multiplies fingerprint_ref_gain. Reported per fix as fp.gain.
    "fingerprint_auto_gain": (True, bool),
    # Multiply each thing's ranges by the scale learned from its own fits
    # (see RANGE_SCALE_ALPHA). Off: still learned and reported, not applied.
    "range_auto_scale": (False, bool),
    # Truth marks ("it is actually here", Live page) double as fingerprint references at
    # the marked point, in the marking thing's own scale: off to use only the proxies.
    "fingerprint_marks": (True, bool),
    # Whose marks guide a thing. A mark records how ONE device looks from one
    # place; a phone held in a hand and a watch on a wrist do not look alike.
    # With every mark used for everything, a watch at the kitchen counter
    # matched two marks of someone else's phone on the couch and was averaged
    # half way there. "class": a thing's own marks and those of things of its
    # class (the cats share Meg's); "own": its own only; "all": as before 3.17.35.
    "fingerprint_marks_scope": ("class", str, ("own", "class", "all")),
    # Near-field anchor (see _elect_anchor): a thing one proxy reads at
    # under anchor_max_m, with every other proxy at least anchor_ratio times
    # farther, for anchor_secs, is placed AT that proxy - a watch on the
    # bedside table next to it, not 1.7 m away where the far proxies' errors
    # pull the fit. Released once the reading opens past anchor_release_m.
    # anchor_max_m 0 disables it.
    "anchor_max_m": (0.8, float, 0.0, 5.0),
    "anchor_ratio": (2.0, float, 1.0, 10.0),
    "anchor_secs": (20.0, float, 0.0, 600.0),
    "anchor_release_m": (1.5, float, 0.1, 10.0),
    # An anchored thing's room is its proxy's room at once (see _elect_zone),
    # when that proxy sits at least this far (m) inside the room. 0 = never.
    "zone_anchor_inset_m": (0.5, float, 0.0, 5.0),
    # How long a thing may go unheard before the Live page draws it as a
    # ghost - translucent, with how long ago it was last heard - because the
    # position shown is then a memory rather than a reading. Display only:
    # nothing about positioning changes, and position_timeout still decides
    # when the thing leaves the map altogether.
    "stale_after_secs": (120.0, float, 15.0, 3600.0),
    # How long a restart may take and still be resumed rather than started
    # cold (see runtime.py). Past it only each thing's last sighting is kept.
    "restore_state_secs": (runtime_mod.DEFAULT_MAX_AGE_SECS, float, 0.0, 86400.0),
    # When the Live list stops waiting for a thing and calls it away: a phone
    # that left the house, a tag in a drawer. Between stale_after_secs and
    # this it is still expected back, and shown where it was last seen.
    "away_after_secs": (900.0, float, 60.0, 86400.0),
    # A person's GPS tracker that has not reported for this long is disregarded
    # (see persons.judge_source): a Companion app that lost its location
    # permission sat on "home" for six days.
    "gps_stale_secs": (7200.0, float, 60.0, 604800.0),
    # A person whose things have gone quiet is held in their last room until
    # away_after_secs runs out - unless a GPS fix made since the last sighting
    # puts them outside the home zone and at least this far from home (past
    # its own accuracy), when they are away now (persons.gps_left). Far enough
    # that a fix wandering about the property line never counts. 0 = off.
    "gps_leave_m": (200.0, float, 0.0, 100000.0),
    # A person who goes quiet in a room with an outside door (the Edit page's
    # "Has an outside door") went out of it: after this long unheard they read
    # Outside instead of being held in that room. 0 = off.
    "exit_quiet_secs": (120.0, float, 0.0, 3600.0),
    # ...and, where the room's outside door has a contact sensor (the Edit
    # page's "Outside door contact"), only if some outside door was open
    # within this long of when they were last heard. 0 = doors not asked.
    "exit_door_secs": (300.0, float, 0.0, 3600.0),
    # A watch that had been still this long when its owner's phone went to
    # another room was left behind: the phone speaks for them (persons.pick).
    # 0 = off.
    "watch_still_secs": (14400.0, float, 0.0, 86400.0),
    # A Wi-Fi tracker reading home must stand this long before it starts a
    # visit for someone BLE has lost (persons.wifi_gate): a router holds a
    # client minutes after it left, which made false arrivals. 0 = off.
    "wifi_confirm_secs": (300.0, float, 0.0, 3600.0),
    # Keep a per-person line every cycle (result and inputs: who was heard,
    # what Wi-Fi said) in config/sextant_person_log for this many hours, to
    # find out why a location or an arrival was wrong. 0 = off. See person_log.py.
    "person_log_hours": (48.0, float, 0.0, 720.0),
    # The night the "slept in" sensor counts: local hours, from start to end (may wrap midnight; equal = off).
    "sleep_start_hour": (22.0, float, 0.0, 24.0),
    "sleep_end_hour": (6.0, float, 0.0, 24.0),
    # A room's occupancy stays on this long after its last reading says
    # occupied (0 = follow the readings), and its state attribute reads
    # "extended" once it has been occupied for room_extended_secs.
    "room_hold_secs": (0.0, float, 0.0, 3600.0),
    "room_extended_secs": (600.0, float, 30.0, 86400.0),
    # The clear-after while someone sleeps in the room (its "sleep" entity is on) and once a stay
    # is extended. -1 = the same as room_hold_secs.
    "room_sleep_hold_secs": (-1.0, float, -1.0, 86400.0),
    "room_extended_hold_secs": (-1.0, float, -1.0, 86400.0),
    # A room's "force occupied" switch turns itself off after this long (0 = never).
    # shortcut: one time for every room, give rooms their own when one needs a different one
    "room_force_max_secs": (0.0, float, 0.0, 604800.0),
    # Time-of-day prior (habits.py): how far a thing's usual room at this hour moves the margin a
    # challenger room must lead by. 0 turns it off.
    "habit_margin_gain": (0.10, float, 0.0, 0.3),
    # The same habits on the floor election: each floor's score is multiplied by the share of this
    # hour the thing is usually on it, to this power (habits.floor_factors). 0 turns it off; a class
    # can have its own (layout class_habit_floor_weight).
    "habit_floor_weight": (0.0, float, 0.0, 1.0),
    # ...but only at an hour when one floor has at least this share of its time: a cat that wanders
    # then has no floor to be held to. Replayed over 40 h at weight 0.2, 0.6-0.75 kept Meg's nights
    # right and halved the cats' missed moves; 0.8 lost Meg's nights.
    "habit_floor_min_share": (0.7, float, 0.0, 1.0),
    # A room held for a closed door (room "door") lets go after this long even if the door never opens.
    "door_hold_max_secs": (28800.0, float, 60.0, 172800.0),
    # How long someone must keep reading in a room after its door closed to count as shut in.
    "door_settle_secs": (90.0, float, 0.0, 600.0),
    # Once a room's door has read closed this long, nothing outside the room is moved into it
    # (a cat read through the wall is not in a room it cannot open); a thing that went in just
    # before the door closed, and was placed a little late, still gets this long.
    "door_entry_grace_secs": (180.0, float, 0.0, 3600.0),
    # A thing in a room when its door shut is only placed outside it once another room has led
    # clearly and without a break this long; until then a blip through the wall changes nothing.
    "door_leave_secs": (600.0, float, 0.0, 7200.0),
    # The floor lead that moves a thing shut in a room to another floor (held door_leave_secs).
    "door_floor_margin": (0.25, float, 0.0, 1.0),
    # A repair is raised for a room's sensor (other sensors, door contact) that has been unavailable
    # this long, or a binary sensor that has read on this long (it would hold its room occupied).
    "sensor_gone_secs": (21600.0, float, 600.0, 2592000.0),
    "sensor_stuck_secs": (86400.0, float, 3600.0, 2592000.0),
    # Keep every floor election (each cycle's per-floor candidates, the odds
    # and the winner, per thing) for this many hours in
    # config/sextant_election_log, for tools/replay_floors.py. 0 = off. About
    # 150 MB a day for twenty things; see election_log.py.
    "election_log_hours": (0.0, float, 0.0, 168.0),
    # How often a robot vacuum that is out cleaning is asked where it is
    # (robots.py). Each ask makes the Roborock integration fetch and parse the
    # vacuum's map, which holds Home Assistant's event loop for a few hundred
    # milliseconds, so this is a trade between a smooth trail and a quiet
    # loop. A docked robot is never asked: it is at its dock.
    "robot_poll_secs": (30.0, float, 10.0, 600.0),
    # mmWave radars placed on the plan (radars.py). Fusion: a thing whose
    # Bluetooth fix is within mmwave_pair_m of a radar target is placed on
    # the target. Auto pins: one target and one thing, both still for a
    # minute, is a location pin (at most one per thing per half hour).
    # Merge: targets of different radars within mmwave_merge_m are one.
    "mmwave_fusion": (True, bool),
    "mmwave_auto_pins": (True, bool),
    "mmwave_pair_m": (1.5, float, 0.3, 5.0),
    # Two radars' targets within this of each other are one person seen by
    # both (overlapping sensors), counted and claimed once.
    "mmwave_merge_m": (0.8, float, 0.2, 2.0),
    # Tracks: the radars are read every mmwave_tick_s on their own clock, and
    # a target is followed from reading to reading. It is counted once it
    # has been seen for mmwave_verify_s (a reflection flickers and is gone),
    # and kept where the sensor lost it for mmwave_hold_s (a room's own Hold
    # instead, when it has one: someone lying still drops out of view).
    # Rooms: a room's occupancy sensor is on while a track is in it.
    "mmwave_tick_s": (0.5, float, 0.2, 15.0),
    "mmwave_verify_s": (2.0, float, 0.0, 30.0),
    "mmwave_hold_s": (10.0, float, 0.0, 3600.0),
    "mmwave_rooms": (True, bool),
    # Hours of position history kept per thing: the history scrubber, the
    # timeline and Activity reach back this far. Applied on the next
    # cycle; an explicit top-level history_max_age (seconds) still wins.
    "history_hours": (6.0, float, 1.0, 168.0),
    # (history_admin_only, removed in 2026.10.10: where things have been -
    # the scrubber, timeline, Activity and the stability KPI - is always for
    # administrators; a stored value is ignored.)
}

# Reference fingerprints: receiver-to-receiver ranges, refreshed on a slow
# cadence at the top of the loop (the receivers do not move).
FINGERPRINT_REFRESH_SECS = 20.0
# The learned gains are written out this often (when they moved), so a restart starts warm
# instead of walking the shared gain back from 1.0 and every thing's from scratch.
FP_GAIN_PERSIST_SECS = 300.0
_fingerprint_db = fingerprint.ReferenceDB()
# The last cycles' solver inputs per thing, for truth marks (truth.py).
_truth_buffer = truth_mod.Buffer()


def _thing_fp_weight(layout, entity):
    """This thing's own blend weight (0 = geometric alone, 1 = fingerprint alone; the Live
    slider, thing_fp_weights), or None to follow the tuning."""
    weights = layout.get("thing_fp_weights") if isinstance(layout, dict) else None
    w = weights.get(entity) if isinstance(weights, dict) else None
    if isinstance(w, (int, float)) and not isinstance(w, bool) and 0.0 <= w <= 1.0:
        return float(w)
    return None


def _thing_estimator(layout, entity):
    """The position estimator for one thing: its own blend weight first (0 is geometric,
    1 fingerprint, between is fused), then its estimator override (thing_estimators, from
    the thing dialog: a Tile the fingerprint makes worse can be geometric only), then the
    tuning."""
    w = _thing_fp_weight(layout, entity)
    if w is not None:
        return truth_mod.estimator_for(w)
    overrides = layout.get("thing_estimators") if isinstance(layout, dict) else None
    own = overrides.get(entity) if isinstance(overrides, dict) else None
    if own in TUNING_SPEC["position_estimator"][2]:
        return own
    return _tuning(layout, "position_estimator")


def _seed_thing_gain(layout, entity):
    """A gain multiplier applied from a truth mark (thing_fp_gains) seeds the learned one."""
    seeds = layout.get("thing_fp_gains") if isinstance(layout, dict) else None
    g = seeds.get(entity) if isinstance(seeds, dict) else None
    if entity not in _fingerprint_db.thing_gain and isinstance(g, (int, float)) and not isinstance(g, bool) and g > 0:
        _fingerprint_db.thing_gain[entity] = float(g)


def _fingerprint_wanted(layout):
    """Whether anything needs the reference DB: the tuning, or any thing's own override."""
    if _tuning(layout, "position_estimator") != "geometric":
        return True
    overrides = layout.get("thing_estimators") if isinstance(layout, dict) else None
    if isinstance(overrides, dict) and any(v in ("fused", "fingerprint") for v in overrides.values()):
        return True
    weights = layout.get("thing_fp_weights") if isinstance(layout, dict) else None
    return isinstance(weights, dict) and any(isinstance(w, (int, float)) and w > 0 for w in weights.values())


# Truth marks as stored (with their samples), and the references built from
# them under the corrections in force when they were last built.
_truth_marks = []
_mark_ref_cache = {"key": None, "refs": []}


def _set_truth_marks(marks):
    """Replace the marks the fingerprint matcher draws references from."""
    _truth_marks[:] = list(marks or [])
    _mark_ref_cache["key"] = None


_kept_pin_tried = {}   # mark id -> when it last tried fresh readings


def _keep_pins_fresh(hass, entity, floor, now):
    """Start a refresh of this thing's kept pins on ``floor`` (the one it was
    just elected to) that are due, when it has been still for a whole pin
    window: every sample is then from where it sits.
    shortcut: stillness is the room election's clock, so with no rooms drawn a kept pin never refreshes."""
    due = [m for m in _truth_marks if m.get("keep") and m.get("entity") == entity and m.get("floor") == floor
           and now - _kept_pin_tried.get(m.get("id"), -math.inf) >= truth_mod.KEEP_EVERY_S]
    still = (_zone_state.get(entity) or {}).get("still_since")
    if not due or still is None or now - still < truth_mod.DEFAULT_WINDOW_SECS:
        return
    for m in due:
        _kept_pin_tried[m.get("id")] = now
    hass.async_create_task(_refresh_kept_pins(hass, entity, [m.get("id") for m in due], now))


async def _refresh_kept_pins(hass, entity, ids, now):
    async with TRUTH_LOCK:  # the Live page edits the same file
        store = await load_truth(hass)
        changed = False
        for mark in store.get("marks", []):
            if mark.get("id") not in ids or not mark.get("keep") or mark.get("entity") != entity:
                continue
            samples = _truth_buffer.samples(entity, since=now - truth_mod.DEFAULT_WINDOW_SECS, floor=mark.get("floor"))
            if len(samples) < truth_mod.MIN_SAMPLES:
                continue
            was = (mark.get("refreshed"), mark.get("stale"))
            d = truth_mod.refresh(mark, samples, now)
            if (mark.get("refreshed"), mark.get("stale")) != was:
                changed = True
                _LOGGER.debug("Kept pin %s for %s: drift %.2f, %s", mark.get("id"), entity, d, "stale" if mark.get("stale") else "refreshed")
        if changed:
            await save_truth(hass, store)
            _set_truth_marks(store["marks"])


def _raw_vector(layout):
    """{rx_address: metres} this cycle, before calibration and per-thing trim."""
    out = {}
    for floor in (layout or {}).get("floor") or []:
        for receiver in floor.get("receivers") or []:
            address, raw = receiver.get("address"), receiver.get("raw_distance")
            if isinstance(address, str) and address and "distance" in receiver \
                    and isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
                out[address.lower()] = float(raw)
    return out


def _mark_rebase_fns(layout, entity):
    """(mult, rx_at) for truth.rebase: this thing's multiplier per receiver
    now, and the receiver placed at a point with its vertical leg."""
    thing_h = _thing_height(layout, entity)
    corr, placed = {}, {}
    for floor in (layout or {}).get("floor") or []:
        for receiver in floor.get("receivers") or []:
            address, cords = receiver.get("address"), receiver.get("cords") or {}
            if not isinstance(address, str) or not address:
                continue
            c = receiver.get("correction")
            corr[address.lower()] = float(c) if isinstance(c, (int, float)) and not isinstance(c, bool) and c > 0 else 1.0
            h = receiver.get("height")
            dz = float(h) - thing_h if isinstance(h, (int, float)) and not isinstance(h, bool) and 0 <= h <= 10 else None
            try:
                placed.setdefault(floor.get("name"), []).append((float(cords["x"]), float(cords["y"]), address.lower(), dz))
            except (KeyError, TypeError, ValueError):
                continue
    factor = _thing_distance_factor(layout, entity)

    def mult(address, raw_m):
        c = corr.get(address)
        if c is None:
            return None
        # raw_m None: the multiplier a mark from before raw readings were kept
        # was recorded with - the correction in full.
        return (c if raw_m is None else _close_range_correction(c, raw_m, layout)) * factor

    def rx_at(floor_name, x, y):
        for rx, ry, address, dz in placed.get(floor_name, ()):
            if abs(rx - x) <= 1.0 and abs(ry - y) <= 1.0:
                return address, dz
        return None

    return mult, rx_at


def _rebased_samples(layout, mark):
    """A mark's samples with the corrections in force now (see truth.rebase)."""
    mult, rx_at = _mark_rebase_fns(layout, mark.get("entity"))
    return truth_mod.rebase(mark.get("samples") or [], mult, rx_at, MIN_WEIGHT_RADIUS_M)


def _mark_basis(layout):
    """What a mark reference depends on: corrections, heights, trims, the fade."""
    rx = tuple(sorted(
        (str(r.get("address")), r.get("correction"), r.get("height"))
        for f in (layout or {}).get("floor") or [] for r in f.get("receivers") or []
    ))
    things = json.dumps([(layout or {}).get(k) for k in ("thing_ref_offsets", "thing_heights", "thing_height")], sort_keys=True, default=str)
    fade = tuple(_tuning(layout, k) for k in ("correction_close_fade", "correction_fade_near_m", "correction_fade_far_m"))
    return rx, things, fade


def _mark_refs(layout, entity=None):
    """The truth-mark references that may guide ``entity`` (every one when it
    is None), or None when there are none or they are switched off."""
    refs = _all_mark_refs(layout)
    scope = _tuning(layout, "fingerprint_marks_scope")
    if not refs or entity is None or scope == "all":
        return refs
    classes = layout.get("thing_classes") if isinstance(layout, dict) else None
    mine = (classes or {}).get(entity)

    def guides(ref):
        if ref.get("entity") == entity:
            return True
        return scope == "class" and mine is not None and (classes or {}).get(ref.get("entity")) == mine

    return [r for r in refs if guides(r)] or None


def _all_mark_refs(layout):
    if not _truth_marks or not _tuning(layout, "fingerprint_marks"):
        return None
    key = _mark_basis(layout)
    if key != _mark_ref_cache["key"]:
        refs = []
        for mark in _truth_marks:
            ref = truth_mod.mark_reference(mark, samples=_rebased_samples(layout, mark))
            if ref:
                ref["entity"] = mark.get("entity")   # whose mark it is: see fingerprint_marks_scope
                refs.append(ref)
        _mark_ref_cache.update(key=key, refs=refs)
    return _mark_ref_cache["refs"] or None


def _fp_gain_snapshot():
    """What the gain store holds: the fingerprint gains and each thing's range scale."""
    return {"learned_gain": round(_fingerprint_db.learned_gain, 4),
            "thing_gain": {e: round(g, 4) for e, g in _fingerprint_db.thing_gain.items()},
            "range_scale": {e: round(s, 4) for e, s in _range_scale.items()}}


def _persist_fp_gains(hass, now_ts):
    """Every FP_GAIN_PERSIST_SECS, save the learned gains if they moved (event loop only)."""
    if now_ts - getattr(_persist_fp_gains, "last", 0.0) < FP_GAIN_PERSIST_SECS:
        return
    _persist_fp_gains.last = now_ts
    snap = _fp_gain_snapshot()
    if snap == getattr(_persist_fp_gains, "saved", None):
        return
    _persist_fp_gains.saved = snap
    try:
        hass.async_create_task(save_fp_gains(hass, snap))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("Fingerprint gains not saved: %s", e)


def _restore_fp_gains(saved):
    """Seed the reference DB from a saved snapshot; never over a gain already learned this run."""
    if not isinstance(saved, dict):
        return
    g = saved.get("learned_gain")
    if isinstance(g, (int, float)) and not isinstance(g, bool) and 0 < g and _fingerprint_db.learned_gain == 1.0:
        _fingerprint_db.learned_gain = min(fingerprint.LEARNED_GAIN_MAX, max(fingerprint.LEARNED_GAIN_MIN, float(g)))
    for entity, tg in (saved.get("thing_gain") or {}).items():
        if isinstance(tg, (int, float)) and not isinstance(tg, bool) and tg > 0 and entity not in _fingerprint_db.thing_gain:
            _fingerprint_db.thing_gain[entity] = min(fingerprint.LEARNED_GAIN_MAX, max(fingerprint.LEARNED_GAIN_MIN, float(tg)))
    for entity, rs in (saved.get("range_scale") or {}).items():
        if isinstance(rs, (int, float)) and not isinstance(rs, bool) and rs > 0 and entity not in _range_scale:
            _range_scale[entity] = min(RANGE_SCALE_MAX, max(RANGE_SCALE_MIN, float(rs)))
    _persist_fp_gains.saved = _fp_gain_snapshot()


def _refresh_fingerprint_references(hass, layout, now_ts):
    """Sample Bermuda's scanner ranging into the reference DB when due."""
    if not _fingerprint_wanted(layout):
        return
    if now_ts - getattr(_refresh_fingerprint_references, "last", 0.0) < FINGERPRINT_REFRESH_SECS:
        return
    _refresh_fingerprint_references.last = now_ts
    _persist_fp_gains(hass, now_ts)
    ranging = bermuda_source.async_get_scanner_ranging(hass, max_age=fingerprint.REF_MAX_AGE_SECS)
    if ranging is None:
        if not getattr(_refresh_fingerprint_references, "warned", False):
            _refresh_fingerprint_references.warned = True
            _LOGGER.warning(
                "position_estimator is %s but this Bermuda build has no scanner_ranging API; "
                "fingerprinting stays off until Bermuda is updated",
                _tuning(layout, "position_estimator"),
            )
        return
    _fingerprint_db.ingest(ranging)


def _coerce_tuning(key, value, fallback=None):
    """Validate one tuning value against TUNING_SPEC; ``fallback`` when invalid."""
    spec = TUNING_SPEC[key]
    kind = spec[1]
    if kind is bool:
        return value if isinstance(value, bool) else fallback
    if kind is str:
        return value if isinstance(value, str) and value in spec[2] else fallback
    # not-bool: isinstance(True, int) holds in Python.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return fallback
    if not spec[2] <= value <= spec[3]:
        return fallback
    return kind(value)


def _tuning(data, key):
    """A validated tuning value from the layout's top-level "tuning" map.

    Out-of-range, wrong-type or unknown values fall through to the default,
    so a hand-edited store can never poison the loop. ``data`` may be the
    layout dict or anything else (-> defaults).
    """
    default = TUNING_SPEC[key][0]
    tuning = data.get("tuning") if isinstance(data, dict) else None
    if not isinstance(tuning, dict) or key not in tuning:
        return default
    return _coerce_tuning(key, tuning[key], default)


def _solves(receiver):
    """Whether a placed proxy takes part in positioning.

    ``"solve": false`` on a receiver (the "Use in positioning" switch in its
    panel on the Edit page) keeps it out of the solve, the floor election,
    the near-field anchor and spot evidence, while it stays placed, drawn,
    calibrated and self-tested. For a proxy that hears fine but reads wrong
    where it sits - a Shelly in a metal-lined kitchen corner that the
    self-test put 9 m from its plug and that was the nearest reading in one
    kitchen cycle in five - so its readings stop steering the fix without
    losing what the proxy still tells you about itself. The fingerprint
    match keeps using it on purpose: it compares patterns, not geometry, and
    a receiver dropped from the thing's vector would read as "far away"
    (fingerprint.similarity's missing_m), which is the one thing it is not.
    """
    return receiver.get("solve") is not False


def _votes_floor(receiver):
    """Whether a placed proxy's readings count toward choosing the floor.

    ``"floor_vote": false`` (the "Use for floor choice" switch on the Edit
    page) is for a proxy mounted between storeys - a basement ceiling light
    a foot and a half under the floor above - that hears the floor above as
    well as its own. It still helps its own floor's x/y fix, but its short
    through-ceiling readings no longer pull the election toward its floor.
    """
    return receiver.get("floor_vote") is not False


def _close_fade_params(data):
    """(on, near_m, far_m) for _close_range_correction, read once per call site."""
    near = _tuning(data, "correction_fade_near_m")
    return bool(_tuning(data, "correction_close_fade")), near, max(_tuning(data, "correction_fade_far_m"), near + 0.01)


def _close_range_correction(correction, raw_m, data, fade=None):
    """The share of a receiver's calibration correction to apply at this range.

    A stretching correction (> 1) is geometrically faded from nothing at
    correction_fade_near_m to all of it at correction_fade_far_m; see the
    tuning comment. Replayed on the truth marks this halved the error of a
    watch on a bedside proxy (1.5 m -> 0.7 m) and left the others within a
    few centimetres.
    """
    if correction <= 1.0:
        return correction
    on, near, far = fade if fade is not None else _close_fade_params(data)
    if not on:
        return correction
    if raw_m >= far:
        return correction
    if raw_m <= near:
        return 1.0
    return correction ** ((raw_m - near) / (far - near))


def _layout_for(new_global_data, entity):
    """The layout dict a thing's per-cycle data was built from (or None)."""
    for ent in new_global_data:
        if ent.get("entity") == entity:
            return ent.get("data")
    return None


# --- Per-pair distance from raw RSSI (distance_estimator = "median") ---------
MEDIAN_TARGET_SAMPLES = 5  # sample count at which a median's weight saturates
MEDIAN_SPREAD_REF_DB = 4.0  # robust RSSI spread (dB) above which a median's weight falls
# A reading goes stale after stale_interval_factor times the gap at which the
# receiver usually hears the thing, at least this, never more than reading_max_age.
STALE_FLOOR_SECS = 10.0


def _median_distance(reading, window_secs, min_samples):
    """(distance_m, quality) from a reading's raw RSSI history, or None.

    ``reading`` is one bermuda_source reading carrying ``history`` (newest
    first ``[rssi, stamp]`` pairs, monotonic stamps), ``age`` (seconds since
    the newest sample) and the path-loss parameters Bermuda applied. Samples
    older than ``window_secs`` are ignored; with fewer than ``min_samples``
    left the caller keeps Bermuda's own distance. The median is taken in the
    RSSI (log) domain, where the noise is closer to symmetric, and converted
    once. quality in (0, 1] rises with the sample count, so a distance backed
    by one packet pulls the fit less than one backed by five.
    """
    history = reading.get("history")
    ref_power = reading.get("ref_power")
    attenuation = reading.get("attenuation")
    if (
        not history
        or not isinstance(ref_power, (int, float)) or isinstance(ref_power, bool)
        or not isinstance(attenuation, (int, float)) or isinstance(attenuation, bool)
        or attenuation <= 0
    ):
        return None
    offset = reading.get("rssi_offset") or 0.0
    age = reading.get("age") or 0.0
    newest = None
    samples = []
    for item in history:
        try:
            rssi, stamp = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not math.isfinite(rssi) or rssi >= 0:
            continue    # Android's 127 = "no RSSI", relayed as +127 dBm by some proxies; no BLE reading is >= 0 dBm
        if newest is None:
            newest = stamp
        if age + (newest - stamp) <= window_secs:
            samples.append(rssi)
    if len(samples) < max(1, int(min_samples)):
        return None
    rssi_med = float(np.median(samples))
    distance = 10.0 ** ((ref_power - (rssi_med + offset)) / (10.0 * attenuation))
    quality = min(1.0, len(samples) / MEDIAN_TARGET_SAMPLES)
    # Five jumpy samples deserve less trust than five tight ones. The spread is
    # the MAD scaled to a standard deviation, so one glitch does not count.
    spread = 1.4826 * float(np.median(np.abs(np.asarray(samples) - rssi_med)))
    if spread > MEDIAN_SPREAD_REF_DB:
        quality *= MEDIAN_SPREAD_REF_DB / spread
    return distance, quality


def _stale_limit(reading, max_age, factor):
    """Seconds after which ``reading`` is stale: ``factor`` times the gap at
    which this receiver usually hears the thing (median gap of its RSSI
    history), floored at STALE_FLOOR_SECS and capped at ``max_age``. A phone
    heard every second that falls silent is gone long before a flat 45 s;
    a tag heard every 10 s keeps the full allowance. Without history, or with
    factor 0, it is ``max_age``."""
    if not max_age or not factor or not isinstance(reading, dict):
        return max_age
    stamps = []
    for item in reading.get("history") or []:
        try:
            stamps.append(float(item[1]))
        except (TypeError, ValueError, IndexError):
            continue
    if len(stamps) < 3:
        return max_age
    gap = float(np.median(np.abs(np.diff(stamps))))
    return min(float(max_age), max(STALE_FLOOR_SECS, factor * gap))


def _select_receivers(entries, max_receivers, max_range, near_always):
    """Cap the receivers that feed one floor's solve.

    ``entries`` are ``(distance_m, point)`` pairs, or ``(distance_m, point,
    name)`` triples. Keeps every receiver within ``near_always`` metres plus
    the ``max_receivers`` nearest (0 = all), and drops anything beyond
    ``max_range`` (0 = no cap) once three points are already kept, so a floor
    can never be starved below the solver's minimum by the cap alone. Returns
    ``(points, heard)`` nearest-first, ``heard`` being the (name, distance)
    pairs behind those points - which proxy said what, for the floor-election
    telemetry, since the points themselves are anonymous coordinates.
    """
    entries = sorted(entries, key=lambda e: e[0])
    limit = max(int(max_receivers), 3) if max_receivers else 0
    kept, heard = [], []
    for i, entry in enumerate(entries):
        distance, point = entry[0], entry[1]
        if limit and i >= limit and distance > near_always:
            continue
        if max_range and distance > max_range and len(kept) >= 3:
            continue
        kept.append(point)
        heard.append((entry[2] if len(entry) > 2 else None, round(float(distance), 2)))
    return kept, heard


def _thing_height(data, entity=None):
    """Assumed thing height above the floor (m) for slant correction.

    Precedence: the device's own entry in "thing_heights" (set per thing
    in the panel — an ankle beacon at 0.1 m and a phone at 1.0 m need
    different vertical legs), then the robot default for a thing classed
    as a robot vacuum (it runs along the floor), then the top-level
    "thing_height" override, then the 1.0 m default. Out-of-range/garbage
    values fall through.
    """
    if isinstance(data, dict):
        per_thing = data.get("thing_heights")
        if entity is not None and isinstance(per_thing, dict):
            configured = per_thing.get(entity)
            # not-bool: isinstance(True, int) holds in Python, so a hand-edited
            # true/false would otherwise read as a valid 1.0/0.0 m height.
            if isinstance(configured, (int, float)) and not isinstance(configured, bool) \
                    and 0 <= configured <= 5:
                return float(configured)
        classes = data.get("thing_classes")
        if entity is not None and isinstance(classes, dict) and classes.get(entity) == "robot":
            return ROBOT_HEIGHT_M
        configured = data.get("thing_height")
        if isinstance(configured, (int, float)) and not isinstance(configured, bool) \
                and 0 <= configured <= 5:
            return float(configured)
    return THING_HEIGHT_M


HISTORY_FLUSH_INTERVAL = 60  # s between appends of buffered history to disk


def get_position_history(hass):
    """The per-install position history, created on first use."""
    bucket = hass.data.setdefault(DOMAIN, {})
    hist = bucket.get("_history")
    if hist is None:
        hist = bucket["_history"] = history_mod.PositionHistory(
            history_mod.history_config(get_layout(hass)))
    return hist


def history_dir(hass):
    """Where the NDJSON day segments live (under .storage, never web-served)."""
    return hass.config.path(".storage", history_mod.HISTORY_DIRNAME)


def _history_lock(hass):
    """Serialises every history disk operation (flush, prune, restore, clear).

    Without it a Clear can be undone: the periodic flush drains the queue and
    hands it to the executor, the Clear deletes the segments, and then the
    append lands - putting the forgotten positions back on disk, where the next
    restart reads them in again. The per-thing rewrite has the mirror problem
    (read-filter-replace losing rows an append wrote in the meantime).
    """
    bucket = hass.data.setdefault(DOMAIN, {})
    lock = bucket.get("_history_lock")
    if lock is None:
        lock = bucket["_history_lock"] = asyncio.Lock()
    return lock


def _history_prunable_max_age(hass, hist):
    """The retention to prune against, or None when it can't be trusted.

    Pruning DELETES days of record irreversibly, so it must never run on a
    guessed window: if the layout cache isn't a dict (a fresh install, or a
    store that failed to load this boot) history_config falls back to the 6 h
    default, which would take a configured 7-day record down to six hours.
    """
    layout = get_layout(hass)
    if not isinstance(layout, dict):
        return None
    return hist.cfg["max_age"]


async def flush_position_history(hass, prune=False):
    """Append buffered points to today's segment; optionally prune old days.

    All file work happens in the executor. Failing here loses at most the
    buffered points (the in-memory ring is untouched), so it must never
    propagate into the tracking loop.
    """
    hist = get_position_history(hass)
    hist.configure(history_mod.history_config(get_layout(hass)))
    # Age every track, not just the ones that recorded this cycle: a thing
    # that went silent (or a history since switched off) would otherwise keep
    # serving points past the configured window.
    hist.evict_all()
    if not hist.pending_count() and not prune:
        return
    dirpath = history_dir(hass)
    max_age = _history_prunable_max_age(hass, hist) if prune else None

    async with _history_lock(hass):
        # Drain INSIDE the lock so a Clear cannot slip between the drain and
        # the write and be overwritten by it.
        grouped = hist.drain_pending()
        if not grouped and max_age is None:
            return

        def _work():
            if grouped:
                history_mod.append_segments(dirpath, grouped)
            if max_age is not None:
                history_mod.prune_segments(dirpath, max_age)

        try:
            await hass.async_add_executor_job(_work)
        except Exception:
            # The write failed; put the rows back rather than dropping them on
            # the floor. requeue() honours the pending cap, so a disk that
            # stays broken cannot grow this without bound.
            hist.requeue(grouped)
            raise


async def restore_position_history(hass):
    """Reload the retained window from disk at startup.

    Every restored track is gap-marked afterwards: the integration was down
    for an unknown span, so the first new fix must start a fresh polyline
    rather than draw a straight line across the outage.
    """
    hist = get_position_history(hass)
    # A config-entry reload re-enters setup with the SAME PositionHistory:
    # async_unload_entry cancels the tracking task but leaves hass.data[DOMAIN]
    # alone, so re-reading the segments would append a second copy of every
    # point already held and leave the arrays unsorted, breaking every bisect
    # in query() and evict(). There is nothing to restore into a live ring.
    if hist.entities() or hist.pending_count():
        hist.mark_all_gaps()
        return
    dirpath = history_dir(hass)
    cfg = dict(hist.cfg)
    # Same rule as the periodic flush: pruning DELETES days irreversibly, so it
    # must never run on a guessed window. At startup the layout may not have
    # loaded (or may be unreadable this boot), in which case history_config
    # hands back the 6 h default - and pruning with that would take a
    # configured 7-day record down to six hours on every restart.
    prune_max_age = _history_prunable_max_age(hass, hist)

    # Parse AND build the tracks off the loop: the retained window can be
    # hundreds of thousands of rows and this runs during setup.
    def _work():
        if prune_max_age is not None:
            history_mod.prune_segments(dirpath, prune_max_age)
        loaded = history_mod.PositionHistory(cfg)
        loaded.load_rows(history_mod.restore_recent(dirpath, cfg))
        # The rows came FROM disk; nothing here needs writing back out.
        loaded.drain_pending()
        return loaded

    try:
        async with _history_lock(hass):
            loaded = await hass.async_add_executor_job(_work)
    except Exception as e:
        _LOGGER.warning("Sextant position history could not be restored: %s", e)
        return
    hist.adopt(loaded)
    hist.mark_all_gaps()
    _seed_last_seen_from_history(hass)
    ents = hist.entities()
    _LOGGER.info("Sextant position history restored: %d points across %d things",
                 sum((hist.retained(e) or {}).get("points", 0) for e in ents), len(ents))


def _reading_max_age(data):
    """Seconds after which a distance reading is ignored (0 = never)."""
    if isinstance(data, dict):
        configured = data.get("reading_max_age")
        if isinstance(configured, (int, float)) and not isinstance(configured, bool) \
                and configured >= 0:
            return float(configured)
    return READING_MAX_AGE_SECS


def _reading_age_secs(state):
    """Age of a state in seconds, or None when it can't be determined.

    Uses ``last_updated`` (falling back to ``last_changed``) rather than
    ``last_reported``: Home Assistant only bumps ``last_updated`` when the
    value actually changes, so a sensor that keeps re-reporting the SAME stale
    distance still ages out — which is exactly the stuck-reading case. Returns
    None (i.e. "don't gate") if the timestamps are missing or unusable, so an
    unexpected state object can never blank out the whole map.
    """
    ts = getattr(state, "last_updated", None) or getattr(state, "last_changed", None)
    if ts is None:
        return None
    try:
        return max(0.0, time.time() - ts.timestamp())
    except (AttributeError, OSError, OverflowError, TypeError, ValueError):
        return None


def _thing_ref_offset(data, entity):
    """This thing's ref-power trim in dB (0.0 when unset). See issue #92."""
    if not isinstance(data, dict) or entity is None:
        return 0.0
    offsets = data.get("thing_ref_offsets")
    if not isinstance(offsets, dict):
        return 0.0
    value = offsets.get(entity)
    # not-bool: isinstance(True, int) holds in Python, so a hand-edited
    # true/false would otherwise read as a valid +1 dB trim.
    if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and abs(value) <= THING_REF_OFFSET_MAX_DB:
        return float(value)
    return 0.0


def _thing_distance_factor(data, entity):
    """Multiplicative distance scale from this thing's ref-power trim.

    A ref_power offset of `delta` dB scales every distance by
    10 ** (delta / (10 * attenuation)) in Bermuda's path-loss model, so a
    positive trim reads the thing as FARTHER and a negative one as nearer.
    Returns 1.0 (no-op) when no trim is configured.
    """
    offset = _thing_ref_offset(data, entity)
    if offset == 0.0:
        return 1.0
    return 10.0 ** (offset / (10.0 * PATH_LOSS_EXPONENT))


def _floor_scale(data, entity, floor_name):
    """Pixels-per-metre for a thing's elected floor (None if unknown)."""
    for ent in data:
        if ent.get("entity") == entity:
            for floor in ent["data"]["floor"]:
                if floor["name"] == floor_name:
                    return floor.get("scale")
    return None


def _jump_weight(r, prev_r, min_wr):
    """Soft down-weight for a radius that jumped since the previous update.

    Radii are clamped to the physical minimum for the comparison: a thing
    genuinely next to a receiver bounces between sub-clamp readings from pure
    RSSI noise (0.1 <-> 0.3 m is noise, not motion), and an unclamped relative
    gate would penalize that — its most informative receiver — every tick.
    The slant-collapse pathology needs no gate help: the projection floor
    keeps a collapsed radius constant at the clamp (rel = 1 either way) and
    the measured-slant weight radius bounds its influence in the solve.
    """
    if prev_r is None:
        return 1.0  # first sighting on this floor: no basis to distrust it
    r_eff, prev_eff = max(r, min_wr), max(prev_r, min_wr)
    rel = max(r_eff / prev_eff, prev_eff / r_eff)  # symmetric relative change, >= 1
    return 1.0 / (1.0 + ((rel - 1.0) / RADIUS_JUMP_TOL) ** 2)


def _kalman_position_update(entity, floor_name, meas, scale, bounds):
    """Constant-velocity Kalman filter on the trilaterated pixel position.

    ``meas`` is the newest ``(x, y)`` fix in this floor's pixel space. Noise is
    specified in metres via the module KF_* constants and scaled to pixels with
    ``scale`` (pixels per metre) so the smoothing is resolution-independent. The
    state is (re)initialised at the measurement with zero velocity whenever there
    is no prior state, the elected floor changed (coordinates live in a different
    pixel space), or the gap since the last fix exceeds KF_MAX_GAP_S (the thing
    was out of range, so its velocity is meaningless). Returns the filtered
    ``(x, y)`` clipped to ``bounds``; the raw fix is what feeds the filter, so the
    estimate is never biased by zone snapping applied downstream.
    """
    s = scale if isinstance(scale, (int, float)) and scale > 0 else 1.0
    r_var = (KF_MEAS_NOISE_M * s) ** 2          # measurement variance (px^2)
    a_var = (KF_ACCEL_NOISE_MS2 * s) ** 2       # accel variance (px^2/s^4)
    zx, zy = float(meas[0]), float(meas[1])
    now = time.time()
    st = _kf_position_state.get(entity)

    def _clip(px, py):
        if bounds is None:
            return px, py
        minx, miny, maxx, maxy = bounds
        return min(max(px, minx), maxx), min(max(py, miny), maxy)

    # A rescaled floor is a new pixel frame: the state from the old one (its
    # position and velocity in old pixels) would drag the estimate off for a
    # while, so the filter starts again. A state from before this was kept
    # has no scale and is taken as matching.
    rescaled = st is not None and st.get("scale") not in (None, s)
    if st is None or st["floor"] != floor_name or now - st["ts"] > KF_MAX_GAP_S or rescaled:
        v_var = (KF_INIT_VEL_UNC_MS * s) ** 2
        _kf_position_state[entity] = {
            "x": np.array([zx, zy, 0.0, 0.0], dtype=float),
            "P": np.diag([r_var, r_var, v_var, v_var]).astype(float),
            "ts": now,
            "floor": floor_name,
            "scale": s,
        }
        return _clip(zx, zy)

    elapsed = max(now - st["ts"], 1e-3)
    dt = min(elapsed, KF_MAX_DT_S)
    a_still = (KF_ACCEL_NOISE_STILL_MS2 * s) ** 2
    x, P, moving, nis = _kf_step(st["x"], st["P"], (zx, zy), dt, r_var, a_var, a_still,
                                 st.get("moving", 0), KF_MOVE_NIS, KF_MOVE_HOLD_S, elapsed=elapsed)
    st["x"], st["P"], st["ts"], st["floor"], st["moving"], st["nis"] = x, P, now, floor_name, moving, nis
    st["scale"] = s
    return _clip(float(x[0]), float(x[1]))


def _kf_step(x, P, meas, dt, r_var, a_var_move, a_var_still, moving, move_nis, hold_s, elapsed=None):
    """One constant-velocity Kalman step with two process-noise levels.

    Pure, so it can be replayed over a logged track and unit-tested: state in,
    state out. ``moving`` is how many more seconds the responsive noise is
    held for (0 = quiet); each quiet step spends the wall clock since the last
    (``elapsed``; ``dt`` itself is capped at KF_MAX_DT_S). The measurement is judged against the QUIET prediction:
    if its normalised innovation exceeds ``move_nis`` the thing has moved, the
    step is redone with the responsive noise so the estimate follows at once,
    and the hold is (re)armed. Returns ``(x, P, moving, nis)``.
    """
    F = np.array([[1, 0, dt, 0], [0, 1, 0, dt], [0, 0, 1, 0], [0, 0, 0, 1]], dtype=float)
    H = np.array([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=float)
    R = np.diag([r_var, r_var]).astype(float)
    z = np.array([float(meas[0]), float(meas[1])], dtype=float)
    dt2 = dt * dt
    dt3 = dt2 * dt
    dt4 = dt3 * dt

    def predict(a_var):
        # Piecewise white-noise-acceleration process covariance, per axis.
        q_axis = np.array([[dt4 / 4.0, dt3 / 2.0], [dt3 / 2.0, dt2]]) * a_var
        Q = np.zeros((4, 4))
        Q[np.ix_([0, 2], [0, 2])] = q_axis  # x, vx
        Q[np.ix_([1, 3], [1, 3])] = q_axis  # y, vy
        return F @ x, F @ P @ F.T + Q

    def update(xp, Pp):
        S = H @ Pp @ H.T + R
        K = Pp @ H.T @ np.linalg.inv(S)
        return xp + K @ (z - H @ xp), (np.eye(4) - K @ H) @ Pp

    xq, Pq = predict(a_var_still)
    nu = z - H @ xq
    nis = float(nu @ np.linalg.inv(H @ Pq @ H.T + R) @ nu)
    if nis > move_nis:
        moving = hold_s                      # moved: follow now, and keep following for a while
    elif moving > 0:
        moving = max(0.0, moving - (dt if elapsed is None else elapsed))
    xn, Pn = update(*predict(a_var_move)) if moving > 0 else update(xq, Pq)
    return xn, Pn, moving, nis


# The last cycle failure and how many times it has repeated, so a persistent
# one is logged every so often instead of every fifteen seconds.
_cycle_error_last = None
_cycle_error_count = 0
CYCLE_ERROR_REPEAT_EVERY = 40   # roughly every ten minutes at a 15 s cycle
# thing -> cycles in a row its positioning has raised; rate-limits its log line.
_thing_error_counts = {}


async def update_tracked_entities(hass):
    """Update tracked_entities with the result of the Jinja code once per second."""
    global tracked_entities, new_global_data
    while True:
        # Receiver liveness and the self-localization accuracy sensor are
        # receiver-side diagnostics, independent of how many beacons are being
        # tracked — so they run on their own slow cadence at the TOP of the loop,
        # BEFORE the "too few things" early-continues below (otherwise a fresh
        # deploy, or any time nobody is home, would never publish them).
        now_ts = time.time()
        if now_ts - getattr(update_tracked_entities, "last_liveness", 0.0) >= RECEIVER_DUMP_INTERVAL:
            update_tracked_entities.last_liveness = now_ts
            try:
                await update_receiver_liveness(hass)
            except Exception as e:  # outside the cycle's try: raising here ended the loop for good
                _LOGGER.warning("Sextant receiver liveness update failed: %s", e)

        # Runs on the first tick too, so a fresh deploy shows a value quickly.
        # The scipy solves run in the executor so the loop is never blocked; the
        # calibration sample deques are snapshotted here on the loop thread first
        # to avoid a "mutated during iteration" race with calibration's ingest.
        # Skipped entirely while the accuracy sensor is not live in HA (the
        # user disabled it, or it has not been added yet): a leave-one-out
        # solve over every placed receiver is real work, and its only consumer
        # here is that sensor. The /api/sextant/selftest endpoint computes on
        # demand and is unaffected.
        if (
            now_ts - getattr(update_tracked_entities, "last_selftest", 0.0) >= SELFTEST_SENSOR_INTERVAL
            and _sensor_is_live(hass, ACCURACY_ENTITY_ID)
        ):
            update_tracked_entities.last_selftest = now_ts
            try:
                samples = {k: list(v) for k, v in get_calibration_state(hass).get("samples", {}).items()}
                result = await hass.async_add_executor_job(run_selftest, hass, samples)
                state, attrs = _selftest_summary(result)
                update_sextant_sensor_state(hass, ACCURACY_ENTITY_ID, state, attrs)
            except Exception as e:  # never let the diagnostic sensor stall tracking
                _LOGGER.warning("Sextant self-test sensor update failed: %s", e)

        # Persist the position history at a slow cadence (and prune expired day
        # segments hourly), so a restart does not lose the scrubback window.
        if now_ts - getattr(update_tracked_entities, "last_history_flush", 0.0) >= HISTORY_FLUSH_INTERVAL:
            update_tracked_entities.last_history_flush = now_ts
            prune_due = now_ts - getattr(update_tracked_entities, "last_history_prune", 0.0) >= 3600
            if prune_due:
                update_tracked_entities.last_history_prune = now_ts
            try:
                await flush_position_history(hass, prune=prune_due)
            except Exception as e:  # disk trouble must not stop tracking
                _LOGGER.warning("Sextant position history flush failed: %s", e)

        try:
            # This used to render a Jinja template that selected every
            # "sensor.*_distance_to_*" and then intersect it with the Bermuda
            # ones. The intersection was provably the second list: both walk
            # hass.states.async_all("sensor") and both require "_distance_to_"
            # in the id, so the template only ever added look-alikes from other
            # integrations for the next line to discard again. Rendering a
            # template over every sensor state, once a second, to compute a
            # superset of a list we already have was the single cost in this
            # loop that grew with the size of the user's Home Assistant rather
            # than with the number of beacons.
            await prune_stale_positions(hass)

            # Which devices to track, and how many usable readings exist.
            #
            # Both used to be derived from the distance entities, which meant
            # "trackable" really meant "has entities enabled". Ask Bermuda what
            # it is actually tracking instead: it creates those entities only
            # for devices with create_sensor set, so the two agree - except the
            # API answer still works when the entities are disabled.
            _tag_beacons.clear()   # refilled below with Bermuda's devices; without them a row logs none, not last cycle's
            tracked_prefixes = bermuda_source.async_get_tracked_device_prefixes(hass)
            if tracked_prefixes is not None:
                # Bermuda's tracked set is authoritative: anything Sextant still
                # carries for a device outside it (untracked while HA was down)
                # is an orphan and goes. One set comparison per cycle.
                from .sensor import prune_sensors_for_untracked  # noqa: PLC0415 - sensor imports this package
                # A slug Bermuda reports now is tracked, even one the cached set has not caught up with.
                devices = bermuda_source.async_get_tracked_devices(hass)
                ids = bermuda_source.async_get_tracked_unique_ids(hass, devices)
                # Robots are Sextant's own things, not Bermuda's: keep theirs.
                full_tracked = set(tracked_prefixes) | set(robot_things(get_layout(hass))) | set(ids or ())
                prune_sensors_for_untracked(hass, full_tracked)
                # Before the guards below: a tag's battery needs no fix, only an advert.
                from .sensor import publish_tag_batteries  # noqa: PLC0415 - sensor.py imports this package
                publish_tag_batteries(hass, tag_battery.levels_now(hass, devices))
                _tag_beacons.update(tag_battery.beacons_now(hass, devices))
                tag_battery.watch(devices)
                # A device Bermuda renamed under a new slug: its settings
                # follow it there, matched by the stable unique_id thing_ids
                # remembers - before the sweep below could delete them.
                if ids:
                    await carry_renamed_thing_settings(hass, full_tracked, ids)
                # And what the sensors' reconcile cannot reach - the settings of
                # a slug Bermuda has left for good - goes too, once the grace in
                # sweep_untracked_things has run out.
                await sweep_untracked_things(hass, full_tracked)
                unique_values = sorted(tracked_prefixes)
                readings = bermuda_source.async_get_readings(hass) or {}
                # Count device<->scanner pairs with a live distance, which is
                # what the entity count approximated before.
                num_points = sum(
                    1
                    for (prefix, _slug), reading in readings.items()
                    if prefix in tracked_prefixes and reading.get("distance") is not None
                )
            else:
                tracked_entities = _bermuda_distance_sensor_ids(hass)
                num_points = len(tracked_entities)
                unique_values = list(
                    {item.split("_distance_to_")[0].replace("sensor.", "") for item in tracked_entities}
                )

            if not unique_values:
                _LOGGER.info("There are no devices present to track, sleep 10 seconds")
                _update_people(hass)
                _maintain_dead_issues(hass)
                await asyncio.sleep(10)
                continue  # Skip and start over
            if num_points < 3:
                _LOGGER.info("There are not enough things with available data to track, sleep 10 seconds")
                # Too few readings to solve, but a thing one proxy still hears is here, not leaving.
                heard_now = _heard_now(hass, readings if tracked_prefixes is not None else None, tracked_entities)
                for ent in heard_now & set(unique_values):
                    _last_seen[ent] = {**(_last_seen.get(ent) or {}), "updated": time.time()}
                _update_people(hass)
                _maintain_dead_issues(hass)
                await asyncio.sleep(10)
                continue  # Skip and start over
            # A thing added to Bermuda since setup has no sensors yet.
            from .sensor import ensure_sensors_for_things  # sensor.py imports this package
            ensure_sensors_for_things(hass, unique_values)
            # Use a separate copy per entity to avoid cross-entity mutation side effects.
            layout = get_layout(hass)
            _refresh_fingerprint_references(hass, layout, now_ts)
            new_global_data = [{"entity": ent, "data": _thing_layout(layout)} for ent in unique_values]

            started = time.perf_counter()
            await process_entities(hass, new_global_data)
            _cycle_last.update(at=time.time(), ms=round((time.perf_counter() - started) * 1000.0))
            async_dispatcher_send(hass, SIGNAL_BPS_UPDATE, _push_payload(hass))

        except Exception as e:  # noqa: BLE001 - one bad cycle must not end the loop
            # Loudly, and with the traceback. This used to log "Error executing
            # Jinja code" at INFO, where the recorder's WARNING+ log file never
            # showed it: a cycle that raised every fifteen seconds looked
            # exactly like a cycle that ran, and a restore that crashed the
            # elections was invisible for a day. Repeats of the same failure
            # are counted rather than repeated, so a persistent one does not
            # bury the log.
            global _cycle_error_last, _cycle_error_count
            message = f"{type(e).__name__}: {e}"
            if message == _cycle_error_last:
                _cycle_error_count += 1
                if _cycle_error_count % CYCLE_ERROR_REPEAT_EVERY == 0:
                    _LOGGER.error("Positioning cycle still failing (%d times): %s", _cycle_error_count, message)
            else:
                _cycle_error_last, _cycle_error_count = message, 1
                _LOGGER.exception("Positioning cycle failed: %s", message)

        await _wait_for_next_cycle()


# State strings that mean "not working" when a status/availability entity is read.
_OFFLINE_STATES = {
    "", "unavailable", "unknown", "none", "off", "false",
    "not_home", "offline", "disconnected", "no",
}


def _state_looks_online(state):
    """Whether a status/availability entity's state reads as online."""
    if state is None:
        return False
    return str(state).strip().lower() not in _OFFLINE_STATES


def _bermuda_distance_sensor_ids(hass):
    """Entity ids of the ``sensor.*_distance_to_*`` sensors that actually belong
    to the ``bermuda`` integration.

    Other integrations expose look-alike distance sensors — e.g. an ESPHome
    mmWave presence sensor's ``..._distance_to_detection_object`` — which are not
    thing-to-scanner distances and must never feed Sextant. Every place that
    enumerates distance sensors (device tracking, the receiver/beacon debug
    views, the receiver picker) goes through this, mirroring the same
    ``platform == "bermuda"`` guard ``sensor.get_filtered_entities`` already
    applies to the sensor-creation path.
    """
    # Prefer Bermuda's direct API when available. This used to prefer the
    # entity REGISTRY instead (which survives entities being disabled), but
    # that stops working entirely once a user sets `create_scanner_entities
    # = False` on Bermuda's side: with no entities being created, there is
    # nothing in the registry to find, disabled or not. The synthetic ids
    # below aren't real entity_ids - every caller here only ever parses them
    # for their (device, scanner) halves, never resolves them back to an
    # actual entity - so a live-snapshot source works exactly as well and
    # needs no registry at all.
    if bermuda_source.async_api_available(hass):
        pairs = bermuda_source.async_get_snapshot_distance_pairs(hass)
        if pairs is not None:
            return pairs

    ent_reg = er.async_get(hass)
    ids = []
    for st in hass.states.async_all("sensor"):
        eid = st.entity_id
        if "_distance_to_" not in eid:
            continue
        entry = ent_reg.async_get(eid)
        if entry is None or entry.platform != "bermuda":
            continue
        ids.append(eid)
    return ids


def _scanner_slugs_and_readings(hass):
    """Single pass over Bermuda distance sensors: every scanner slug Bermuda
    exposes, and the subset that currently has a live reading (for the heuristic
    tier)."""
    allowed = set(_bermuda_distance_sensor_ids(hass))
    slugs = {eid.split("_distance_to_", 1)[1] for eid in allowed}

    # Which scanners currently have a live reading. With the distance entities
    # disabled there are no states to inspect, so ask Bermuda directly: a
    # non-None distance is exactly what a non-unknown entity state meant.
    readings = bermuda_source.async_get_readings(hass)
    if readings is not None:
        with_reading = {
            scanner_slug
            for (_device_prefix, scanner_slug), reading in readings.items()
            if reading.get("distance") is not None
        }
        return slugs, with_reading

    with_reading = set()
    for st in hass.states.async_all("sensor"):
        eid = st.entity_id
        if eid not in allowed:
            continue
        if st.state not in (None, "", "unknown", "unavailable"):
            with_reading.add(eid.split("_distance_to_", 1)[1])
    return slugs, with_reading


def _suggest_scanner(placement_slug, stored_uid, candidates):
    """Best live scanner slug to re-link a stale placement to. Prefer a shared
    hardware token (an explicitly-stored uid, else the placement's own trailing
    token — the same physical scanner after a rename); otherwise fall back to
    plain string similarity. Returns a candidate slug or None.
    """
    token = stored_uid or _scanner_token(placement_slug)
    if token:
        tok_matches = [c for c in candidates if _scanner_token(c) == token]
        if len(tok_matches) == 1:
            return tok_matches[0]
    best, best_score = None, 0.0
    for c in candidates:
        score = difflib.SequenceMatcher(None, str(placement_slug), c).ratio()
        if score > best_score:
            best, best_score = c, score
    return best if best_score >= 0.55 else None


_MAC_SUFFIX_RE = re.compile(r"_([0-9a-f]{2}(?:_[0-9a-f]{2}){5})$")


def _mac_tail_matches(token, mac):
    """True when a placed slug's hex token is the tail of a MAC/uid."""
    if not token or not mac:
        return False
    return str(mac).lower().replace(":", "").endswith(str(token).lower())


def _resolve_receiver_addresses(layout, directory):
    """Give every placed receiver its scanner ADDRESS as identity.

    Receivers used to be identified by their Bermuda slug alone, which is a
    slugified DEVICE NAME: rename the device (or let Bermuda append a MAC to
    disambiguate it) and the placement silently unlinked, while the
    calibration and linking views grew heuristics to guess the match back.
    A scanner's address never changes, so it is the identity and the slug is
    just the label.

    For each receiver in ``layout`` (mutated in place):
      - a stored ``address`` present in ``directory`` is trusted, and the
        receiver's ``entity_id`` label is refreshed to that scanner's CURRENT
        slug, so a rename follows through everywhere the label is shown or
        used as a key;
      - otherwise the address is resolved by exact slug, then by the
        hardware token in the slug / ``scanner_uid`` against the scanners'
        BLE address, wifi mac and unique_id; only a unique candidate that no
        other placement already claims is taken.

    Returns ``(changed, unresolved)``: whether anything was written, and the
    slugs that could not be resolved (left as they were; slug lookups still
    work for them).
    """
    changed = False
    unresolved = []
    if not isinstance(layout, dict) or not isinstance(directory, dict):
        return changed, unresolved
    claimed = set()
    receivers = [
        r for fl in layout.get("floor") or [] if isinstance(fl, dict)
        for r in fl.get("receivers") or [] if isinstance(r, dict)
    ]
    for receiver in receivers:
        address = receiver.get("address")
        if isinstance(address, str) and address.lower() in directory:
            claimed.add(address.lower())
    for receiver in receivers:
        slug = str(receiver.get("entity_id") or "")
        address = receiver.get("address")
        address = address.lower() if isinstance(address, str) else None
        if address in directory:
            live_slug = directory[address].get("slug")
            if live_slug and live_slug != slug:
                receiver["entity_id"] = live_slug
                changed = True
            if receiver.get("address") != address:
                receiver["address"] = address
                changed = True
            continue
        if not slug:
            continue
        candidates = [a for a, s in directory.items() if s.get("slug") == slug and a not in claimed]
        if not candidates:
            # Bermuda disambiguates duplicate scanner names by appending the
            # MAC, e.g. "sewing_room_rrn00_01021c_aa_bb_cc_01_02_1e". That
            # suffix IS the address; and once the duplicate is gone Bermuda
            # drops it again, so the plain token must be tried on the slug
            # with the suffix stripped.
            mac_suffix = _MAC_SUFFIX_RE.search(slug)
            if mac_suffix:
                mac = mac_suffix.group(1).replace("_", ":")
                if mac in directory and mac not in claimed:
                    candidates = [mac]
            base_slug = slug[: mac_suffix.start()] if mac_suffix else slug
            token = receiver.get("scanner_uid") or _scanner_token(base_slug)
            # Only when the suffix gave no exact answer: the BLE and wifi MAC
            # tails differ, so the token can miss (or double-match) an address
            # the suffix names outright.
            if token and not candidates:
                candidates = [
                    a for a, s in directory.items()
                    if a not in claimed and (
                        _mac_tail_matches(token, a)
                        or _mac_tail_matches(token, s.get("address_wifi_mac"))
                        or _mac_tail_matches(token, s.get("unique_id"))
                        or _scanner_token(s.get("slug") or "") == token
                    )
                ]
        if len(candidates) == 1:
            found = candidates[0]
            receiver["address"] = found
            claimed.add(found)
            live_slug = directory[found].get("slug")
            if live_slug and live_slug != slug:
                receiver["entity_id"] = live_slug
            changed = True
        else:
            unresolved.append(slug)
    return changed, unresolved


async def async_resolve_receiver_addresses(hass) -> bool:
    """Resolve/refresh receiver addresses against Bermuda and persist changes.

    Cheap when nothing changed (a dict walk over the placements), so it runs
    at startup and again every liveness tick: Bermuda may not have known a
    scanner yet at boot, and a rename should be picked up within seconds.
    """
    directory = bermuda_source.async_get_scanner_directory(hass)
    if not directory:
        return False
    layout = get_layout(hass)
    if not isinstance(layout, dict):
        return False
    # Only receivers' own keys are written, so a receivers-only copy is a
    # safe probe; a deepcopy of the whole layout (rooms, bias grids, pins)
    # every liveness tick was the real cost of this "cheap" check.
    probe = _thing_layout(layout)
    changed, _unresolved = _resolve_receiver_addresses(probe, directory)
    if not changed:
        return False
    async with LAYOUT_LOCK:
        data = get_layout_for_edit(hass)
        if not isinstance(data, dict):
            return False
        changed, unresolved = _resolve_receiver_addresses(data, directory)
        if not changed:
            return False
        await save_layout(hass, data)
    _LOGGER.info(
        "Receiver identities refreshed from Bermuda (%s unresolved: %s)",
        len(unresolved), ", ".join(unresolved) if unresolved else "none",
    )
    return True


def _placed_receivers(coordinates_json):
    """Placed receivers as (floor_name, entity_id slug, stored scanner_uid, address).

    ``coordinates_json`` is the layout as a dict, or as a JSON string.

    Parsed defensively: a malformed or hand-edited bpsdata.txt yields [] rather
    than raising into a caller (a bad layout must never break the diagnostics). Each
    entity_id must be a non-empty string — a non-string slug isn't a real
    scanner name and would be unhashable when callers build a set of slugs.
    """
    placed = []
    try:
        parsed = json.loads(coordinates_json) if isinstance(coordinates_json, (str, bytes)) else coordinates_json
        floors = parsed.get("floor") if isinstance(parsed, dict) else None
        for fl in floors if isinstance(floors, list) else []:
            if not isinstance(fl, dict):
                continue
            receivers_ = fl.get("receivers")
            for rec in receivers_ if isinstance(receivers_, list) else []:
                if isinstance(rec, dict) and isinstance(rec.get("entity_id"), str) and rec["entity_id"]:
                    address = rec.get("address")
                    placed.append((fl.get("name"), rec["entity_id"], rec.get("scanner_uid"),
                                   address.lower() if isinstance(address, str) else None))
    except Exception:
        return []
    return placed


# Distance-sensor states that mean "no distance right now" (as opposed to a
# real numeric reading). Shared by the diagnostics and the linking debug view.
_NO_DISTANCE_STATES = (None, "", "unknown", "unavailable")


def _scanner_diagnostics(hass, coordinates_json):
    """Compare placed receivers against the scanner slugs Bermuda actually
    exposes, to flag naming mismatches (issue #64):
      - unmatched_receivers: a placed slug that has NO matching distance sensor
        (a genuinely wrong/stale name), each with a suggested live scanner.
      - unplaced_scanners: scanner slugs currently reporting a distance that
        aren't placed on any floor.
    """
    slugs, with_reading = _scanner_slugs_and_readings(hass)
    placed = _placed_receivers(coordinates_json)
    placed_slugs = {p[1] for p in placed}
    directory = bermuda_source.async_get_scanner_directory(hass) or {}
    # Candidates for a re-link: live scanner slugs not already correctly placed.
    free = [s for s in slugs if s not in placed_slugs]
    unmatched = []
    for fname, slug, uid, address in placed:
        if address and address in directory:
            continue  # identified by address: linked whatever its label says
        if slug in slugs:
            continue  # a real sensor exists (offline is a separate concern)
        unmatched.append({
            "entity_id": slug,
            "floor": fname,
            "suggested": _suggest_scanner(slug, uid, free),
        })
    unplaced = sorted(with_reading - placed_slugs)
    return {"unmatched_receivers": unmatched, "unplaced_scanners": unplaced}


def _scanner_linking(hass, coordinates_json):
    """Debug view for issue #64: for every placed receiver, the Bermuda distance
    sensors that feed it and each one's current state.

    This distinguishes the two failure modes Alex couldn't tell apart from the
    map alone: a receiver correctly linked but simply not reporting a distance
    right now ("silent" — usually just no recent BLE contact), versus one whose
    name matches no distance sensor at all ("unmatched" — a real naming
    mismatch). Reads live HA state directly, so it does not depend on a device
    being actively tracked. Returns:
      - placed:   one row per placed receiver with its status and per-device
                  readings (the exact `<device>_distance_to_<slug>` sensors
                  update_receiver_radii looks up).
      - unplaced: scanner slugs that have distance sensors but no placement,
                  for context (a superset of the diagnostics' "reporting" list).
    """
    by_slug = {}
    readings = bermuda_source.async_get_readings(hass)
    if readings is not None:
        # Prefer live readings over hass.states: with the distance entities
        # disabled (or, since create_scanner_entities=False, not created at
        # all) there is no entity state to read regardless of what
        # _bermuda_distance_sensor_ids returns. A reading exists here for
        # every (device, scanner) pair Bermuda has EVER built an advert for,
        # with distance=None once that reading times out - which is exactly
        # the "silent" (linked but not reporting) signal below, the same as
        # a disabled entity holding its last state indefinitely used to be.
        for (device_slug, scanner_slug), reading in readings.items():
            eid = f"sensor.{device_slug}_distance_to_{scanner_slug}"
            state = None if reading.get("distance") is None else str(reading["distance"])
            by_slug.setdefault(scanner_slug, []).append({"device": device_slug, "entity_id": eid, "state": state})
    else:
        allowed = set(_bermuda_distance_sensor_ids(hass))
        for st in hass.states.async_all("sensor"):
            eid = st.entity_id
            if eid not in allowed:
                continue
            device_part, slug = eid.split("_distance_to_", 1)
            device = device_part[len("sensor."):] if device_part.startswith("sensor.") else device_part
            state = None if st.state is None else str(st.state)
            by_slug.setdefault(slug, []).append({"device": device, "entity_id": eid, "state": state})

    def _reporting(sensors):
        return [s for s in sensors if s["state"] not in _NO_DISTANCE_STATES]

    placed = _placed_receivers(coordinates_json)
    placed_slugs = {p[1] for p in placed}
    rows = []
    directory = bermuda_source.async_get_scanner_directory(hass) or {}
    for fname, slug, uid, address in placed:
        # Identified by address: read the sensors under the scanner's CURRENT
        # slug, so a placement whose label lags a rename still shows as linked.
        live_slug = directory.get(address, {}).get("slug") if address else None
        sensors = sorted(by_slug.get(live_slug or slug) or by_slug.get(slug, []), key=lambda s: s["device"])
        reporting = _reporting(sensors)
        if not sensors and not (address and address in directory):
            status = "unmatched"
        elif reporting:
            status = "live"
        else:
            status = "silent"
        rows.append({
            "entity_id": slug,
            "floor": fname,
            "scanner_uid": uid,
            "address": address,
            "token": _scanner_token(slug),
            "status": status,
            "sensor_count": len(sensors),
            "reporting_count": len(reporting),
            "sensors": sensors,
        })
    unplaced = []
    for slug, sensors in by_slug.items():
        if slug in placed_slugs:
            continue
        unplaced.append({
            "entity_id": slug,
            "token": _scanner_token(slug),
            "sensor_count": len(sensors),
            "reporting_count": len(_reporting(sensors)),
        })
    unplaced.sort(key=lambda u: u["entity_id"])
    return {"placed": rows, "unplaced": unplaced}


def _beacon_links(hass):
    """Debug view: for every tracked device (beacon), the receivers currently
    detecting it, sorted closest -> farthest. The inverse of _scanner_linking
    (grouped by the tracked device instead of by the scanner). Distances are
    normalized to metres only for sorting — Bermuda reports per-entity feet or
    metres — while the value is shown in its own unit. A beacon with no live
    reading still appears (empty list) so a device that's gone dark is visible.
    """
    beacons = {}  # device -> [{scanner, distance, unit}]
    readings = bermuda_source.async_get_readings(hass)
    if readings is not None:
        # Prefer live readings over hass.states - see _scanner_linking for
        # why hass.states cannot work here at all once entities are disabled
        # or, with create_scanner_entities=False, never created. The API
        # reports distance in metres always, so no unit conversion is needed.
        for (device_slug, scanner_slug), reading in readings.items():
            beacons.setdefault(device_slug, [])
            distance = reading.get("distance")
            if distance is None:
                continue
            beacons[device_slug].append({
                "scanner": scanner_slug,
                "distance": round(distance, 2),
                "unit": "m",
                "_m": distance,
            })
    else:
        allowed = set(_bermuda_distance_sensor_ids(hass))
        for st in hass.states.async_all("sensor"):
            eid = st.entity_id
            if eid not in allowed:
                continue
            device_part, slug = eid.split("_distance_to_", 1)
            device = device_part[len("sensor."):] if device_part.startswith("sensor.") else device_part
            beacons.setdefault(device, [])
            if st.state in _NO_DISTANCE_STATES:
                continue
            try:
                val = float(st.state)
            except (ValueError, TypeError):
                continue
            unit = st.attributes.get("unit_of_measurement")
            meters = val * 0.3048 if unit == "ft" else val
            beacons[device].append({
                "scanner": slug,
                "distance": round(val, 2),
                "unit": unit if isinstance(unit, str) and unit else "m",
                "_m": meters,
            })
    out = []
    for device in sorted(beacons):
        recs = sorted(beacons[device], key=lambda r: r["_m"])
        for r in recs:
            r.pop("_m", None)  # internal sort key only
        out.append({"device": device, "receivers": recs})
    return out


def _refresh_dump_ages(hass, dom, devices):
    """Update the cached per-scanner Bermuda-liveness ages from a dump payload.

    last_seen is monotonic (seconds since HA boot), not epoch; the freshest
    stamp in the payload is "now" on that clock. Re-anchor only when the payload
    aged forward — if newest didn't advance (every scanner stopped hearing
    adverts, a real fleet-wide outage) keep the previous ages so they grow with
    wall time and cross the timeout; a large backward jump is a monotonic clock
    reset (HA reboot), so accept it.
    """
    newest = 0.0
    for dev in devices.values():
        ls = dev.get("last_seen") if isinstance(dev, dict) else None
        if isinstance(ls, (int, float)) and ls > newest:
            newest = ls
    prev_newest = dom.get("rl_newest")
    now = time.time()
    if not (prev_newest is not None and prev_newest - 60 < newest <= prev_newest):
        ages = {}
        for dev in devices.values():
            if not isinstance(dev, dict) or dev.get("_is_scanner") is not True:
                continue
            slug = slugify(str(dev.get("name") or ""))
            if not slug:
                continue
            ls = dev.get("last_seen")
            ages[slug] = (newest - ls) if isinstance(ls, (int, float)) else float("inf")
        dom["rl_newest"] = newest
        dom["rl_anchor_wall"] = now
        dom["rl_ages"] = ages


def _iter_registry_devices(dev_reg):
    """Every DeviceEntry in the device registry, on any supported HA core.

    ``dev_reg.devices.values()`` is deprecated (removed in HA 2027.9): the
    registry's ``devices`` is now a view whose supported use is plain
    iteration, which yields entries. On cores older than that view, iterating
    yields device ids (it was a mapping), so those are resolved through the
    mapping - which on such cores is not deprecated.
    """
    devices = dev_reg.devices
    for item in devices:
        if isinstance(item, str):
            yield devices[item]
        else:
            yield item


def _build_device_availability(hass):
    """Maps for the device-availability tier: slug -> device, device -> entities.

    A device slug that isn't unique is dropped (ambiguous) so a stale/duplicate
    device can't decide a receiver's status.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    slug_to_device = {}
    ambiguous = set()
    for d in _iter_registry_devices(dev_reg):
        if any(i[0] == DOMAIN for i in (getattr(d, "identifiers", None) or ())):
            continue  # Sextant's own room/floor/thing devices share proxy-like names ("Kitchen") and are never a proxy
        name = d.name_by_user or d.name
        if not name:
            continue
        slug = slugify(name)
        if not slug:
            continue
        if slug in slug_to_device and slug_to_device[slug] != d.id:
            ambiguous.add(slug)
        else:
            slug_to_device[slug] = d.id
    for slug in ambiguous:
        slug_to_device.pop(slug, None)
    device_entities = {}
    for ent in ent_reg.entities.values():
        if ent.device_id:
            device_entities.setdefault(ent.device_id, []).append(ent.entity_id)
    return slug_to_device, device_entities


async def update_receiver_liveness(hass):
    """Recompute the set of offline receivers, mirroring the Lovelace card's
    tiered status so the panel and the card agree.

    For each receiver slug Bermuda exposes, the first tier that resolves wins:
      1. Bermuda scanner liveness — last advert heard within RECEIVER_OFFLINE_SECS.
         Proximity-independent: the probes advertise iBeacons the scanners hear
         from each other, so a live scanner ages fresh even with no tracked
         device home. But Bermuda drops a downed proxy from the scanner list, so
         this tier can't see it at all — hence the fallbacks below.
      2. A `binary_sensor.<slug>_status` connectivity sensor.
      3. The receiver's HA device: online while any of its entities is not
         `unavailable`; a connectivity entity on the device is authoritative.
      4. Distance heuristic (last resort): working if some thing got a reading
         through it recently. Only reached for a scanner with no liveness and no
         mapped device (6 of this install's receivers, whose device name doesn't
         slugify to the receiver id). An *up* scanner is caught by tier 1, so
         this can't misfire when every tracked device leaves home — it only
         decides a scanner that is both absent from the dump and deviceless.
    A receiver no tier can resolve at all is left ONLINE (never flagged).
    """
    dom = hass.data.setdefault(DOMAIN, {})
    # Receivers are identified by scanner address; keep the placements'
    # addresses and labels in step with Bermuda (a rename, or a scanner
    # Bermuda only learned about after Sextant started).
    try:
        await async_resolve_receiver_addresses(hass)
    except Exception as e:  # identity upkeep must never stop liveness
        _LOGGER.debug("Receiver identity refresh failed: %s", e)
    # Tier 1's ages come straight from Bermuda's scanner set when its API
    # exposes them: one small dict, already relative to "now", no service
    # call. The dump_devices path below is the fallback for a Bermuda build
    # without that feature - it serialises every scanner's whole advert
    # table on every poll just to reach one last_seen per scanner.
    api_ages = bermuda_source.async_get_scanner_ages(hass)
    if api_ages is not None:
        dom["rl_ages"] = api_ages
        dom["rl_anchor_wall"] = time.time()
        dom["rl_newest"] = None  # not a dump; nothing to re-anchor against
    else:
        try:
            devices = await wait_for(
                hass.services.async_call(
                    "bermuda", "dump_devices", {"configured_devices": True},
                    blocking=True, return_response=True,
                ),
                timeout=DUMP_DEVICES_TIMEOUT_S,
            ) or {}
        except TimeoutError:
            _LOGGER.warning(
                "Receiver liveness: bermuda.dump_devices timed out after %ss; "
                "skipping this refresh", DUMP_DEVICES_TIMEOUT_S,
            )
            devices = None
        except Exception as e:
            _LOGGER.info(f"Receiver liveness: dump_devices unavailable: {e}")
            devices = None

        if isinstance(devices, dict):
            _refresh_dump_ages(hass, dom, devices)
    ages = dom.get("rl_ages", {})
    elapsed = max(0.0, time.time() - dom["rl_anchor_wall"]) if dom.get("rl_anchor_wall") else 0.0

    receivers, with_reading = _scanner_slugs_and_readings(hass)
    # Built on first use: only a receiver that falls through tiers 1 and 2
    # needs the registry walk, and then once per call.
    availability = []
    # Placed receivers by address: the placement's own label is what the
    # panel and card match on, so the offline list stays keyed by it, but
    # the liveness lookup goes through the address when there is one.
    directory = bermuda_source.async_get_scanner_directory(hass) or {}
    placed_address = {}
    layout = get_layout(hass)
    if isinstance(layout, dict):
        for fl in layout.get("floor") or []:
            for rec in (fl.get("receivers") or []) if isinstance(fl, dict) else []:
                if isinstance(rec, dict) and isinstance(rec.get("entity_id"), str) and isinstance(rec.get("address"), str):
                    placed_address[rec["entity_id"]] = rec["address"].lower()
        receivers = set(receivers) | set(placed_address)

    def device_online(slug):
        if not availability:
            availability.append(_build_device_availability(hass))
        slug_to_device, device_entities = availability[0]
        device_id = slug_to_device.get(slug)
        if not device_id:
            return None
        eids = device_entities.get(device_id)
        if not eids:
            return None
        # A connectivity entity reports link state directly and is authoritative:
        # ESPHome keeps its status sensor available with state "off" when the
        # proxy disconnects, so "any entity not unavailable" would miss it.
        for eid in eids:
            st = hass.states.get(eid)
            if st and st.attributes.get("device_class") == "connectivity" and st.state is not None:
                return _state_looks_online(st.state)
        saw_state = False
        for eid in eids:
            st = hass.states.get(eid)
            if st is None or st.state is None:
                continue
            saw_state = True
            if st.state != "unavailable":
                return True
        return False if saw_state else None

    # Offline verdicts that are a guess, good enough for a badge but not for
    # a repair (_update_receiver_issues): see the two places that add to it.
    guessed = set()

    def is_online(slug):
        address = placed_address.get(slug)
        if address and address in directory:
            age = directory[address].get("last_seen_age")
            if isinstance(age, (int, float)):
                return age <= RECEIVER_OFFLINE_SECS
        age = ages.get(slug)
        if age is not None:
            if api_ages is None:
                guessed.add(slug)  # the dump's ages only grow while dump_devices is failing
            return (age + elapsed) <= RECEIVER_OFFLINE_SECS
        st = hass.states.get(f"binary_sensor.{slug}_status")
        if st and st.attributes.get("device_class") == "connectivity":
            return _state_looks_online(st.state)
        resolved = device_online(slug)
        if resolved is not None:
            return resolved
        # tier 4: distance heuristic (last resort). Matches the card: a receiver
        # here is online only while some thing reads a distance through it.
        # No reading says little: nothing tracked may be near. Unless Bermuda
        # lists its scanners and has dropped this one, which it does to a
        # proxy that is down.
        if not (address and directory and address not in directory):
            guessed.add(slug)
        return slug in with_reading

    dom["rl_offline"] = sorted(s for s in receivers if not is_online(s))
    dom["rl_offline_guessed"] = sorted(guessed)
    try:
        _update_receiver_issues(hass, layout if isinstance(layout, dict) else {}, time.time())
    except Exception as e:  # noqa: BLE001 - a repair must never stop liveness
        _LOGGER.debug("Dead-receiver repairs not updated: %s", e)


# A placed receiver is called dead - a repair - once the liveness above has
# had it offline for this long without a break: an hour rides out a firmware
# update or a reboot. Counted from when Sextant first saw it offline, so a
# restart of Home Assistant starts the hour again.
DEAD_RECEIVER_AFTER_S = 3600.0
DEAD_RECEIVER_ISSUE_PREFIX = "dead_receiver_"


def _update_receiver_issues(hass, layout, now):
    """One repair per placed receiver that has been offline (rl_offline) for
    DEAD_RECEIVER_AFTER_S; gone again once it is online, ignored
    (ignored_scanners) or off the plan. Unplaced receivers never get one, nor
    does one whose offline is only a guess (rl_offline_guessed): a proxy with
    no tag near it and no device to ask is not known to be down."""
    from .ws import ignored_scanners  # noqa: PLC0415 - ws imports this module

    dom = hass.data.setdefault(DOMAIN, {})
    was = dom.get("rl_offline_since") or {}
    offline = set(dom.get("rl_offline") or []) - set(dom.get("rl_offline_guessed") or [])
    since = dom["rl_offline_since"] = {slug: was.get(slug, now) for slug in offline}
    ignored = ignored_scanners(layout)
    directory = bermuda_source.async_get_scanner_directory(hass) or {}
    dead = {}
    for floor in layout.get("floor") or []:
        for rx in (floor.get("receivers") or []) if isinstance(floor, dict) else []:
            slug = rx.get("entity_id") if isinstance(rx, dict) else None
            address = str(rx.get("address") or "").lower() if slug else ""
            if not isinstance(slug, str) or address in ignored or now - since.get(slug, now) < DEAD_RECEIVER_AFTER_S:
                continue
            info = directory.get(address) or {}
            dead[slug] = {
                "name": info.get("name") or slug,
                "where": ", ".join(str(v) for v in (info.get("area_name"), floor.get("name")) if v) or "the plan",
                "age": _ago(now - since[slug]),
            }
    for slug, placeholders in dead.items():
        ir.async_create_issue(
            hass, DOMAIN, DEAD_RECEIVER_ISSUE_PREFIX + slug, is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key="dead_receiver", translation_placeholders=placeholders,
        )
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(DEAD_RECEIVER_ISSUE_PREFIX) and issue_id[len(DEAD_RECEIVER_ISSUE_PREFIX):] not in dead:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


def _ago(age):
    """"3 days", "2 hours" or "under an hour", for a repair's text: coarse, so it is rewritten hourly at most."""
    n, unit = (int(age // 86400), "day") if age >= 86400 else (int(age // 3600), "hour")
    return f"{n} {unit}{'' if n == 1 else 's'}" if n else "under an hour"


async def update_receiver_radii(hass, eids):
    """Update receiver 'r' values (pixels) and raw 'distance' (meters) for an entity"""
    thing_h = _thing_height(eids["data"], eids["entity"])
    thing_factor = _thing_distance_factor(eids["data"], eids["entity"]) * _applied_range_scale(eids["data"], eids["entity"])
    max_age = _reading_max_age(eids["data"])
    use_median = _tuning(eids["data"], "distance_estimator") == "median"
    median_window = _tuning(eids["data"], "median_window_secs")
    median_min = _tuning(eids["data"], "median_min_samples")
    stale_factor = _tuning(eids["data"], "stale_interval_factor")
    close_fade = _close_fade_params(eids["data"])
    # Prefer Bermuda's direct API: it serves the same per-scanner readings from
    # memory without any of the distance_to entities existing, which avoids
    # thousands of recorder writes and websocket state_changed fan-outs. None
    # when Bermuda is absent or too old, in which case we scrape entities as
    # before. Fetched once per call, not per receiver.
    # Address-keyed readings need no slug map and cannot drift on a rename;
    # the slug-keyed dict remains for placements not yet resolved, and is
    # only built (a device x scanner join) once one of those is met.
    by_address = bermuda_source.async_get_readings_by_address(hass, include_history=use_median)
    readings = None
    readings_built = by_address is None
    if readings_built:
        readings = bermuda_source.async_get_readings(hass, include_history=use_median)
    for floor in (f for f in eids["data"]["floor"] if f["scale"] is not None):
        for receiver in floor["receivers"]:
            if not _placed(receiver):
                # Not placed (or placed with a coordinate that is not a
                # number, from a hand-edited store): no circle to size, and
                # one such proxy must not break the solve for every thing.
                receiver.pop("distance", None)
                continue
            entity_id = "sensor." + eids["entity"] + "_distance_to_" + receiver["entity_id"]
            reading = None
            address = receiver.get("address")
            if by_address is not None and isinstance(address, str) and address:
                reading = by_address.get((eids["entity"], address.lower()))
            if reading is None and not readings_built:
                readings_built = True
                readings = bermuda_source.async_get_readings(hass, include_history=use_median)
            if reading is None and readings is not None:
                reading = readings.get((eids["entity"], receiver["entity_id"]))
            # Per-point reliability of this reading in (0, 1]; only the
            # median estimator has a basis to rate one below 1.
            quality = 1.0
            if reading is not None:
                # Direct path. Distance is already metres (the API never uses
                # the user's display units), and age is seconds since the
                # scanner last actually HEARD the device rather than since the
                # value last changed - a stronger stuck-reading signal than the
                # entity path can give. A None distance is Bermuda's own
                # "this scanner can no longer hear it" timeout.
                distance_m = reading["distance"]
                bermuda_m = distance_m  # before the median estimate, for near_only_m
                age = reading["age"]
                if use_median and distance_m is not None:
                    estimate = _median_distance(reading, median_window, median_min)
                    if estimate is not None:
                        distance_m, quality = estimate
                if distance_m is None:
                    receiver.pop("distance", None)
                    continue
            else:
                rec_value = hass.states.get(entity_id)
                if rec_value is None:
                    continue
                age = _reading_age_secs(rec_value)
                try:
                    distance_m = float(rec_value.state)
                except (TypeError, ValueError):
                    continue
                # Bermuda's distance_to sensors can report in feet or
                # meters, chosen per entity. The floor scale and the
                # calibration corrections are both in meters, so normalize
                # to meters first — otherwise a feet sensor reads ~3.28x too
                # far (treated as metres), inflating its circle and pulling
                # the trilateration toward it.
                unit = rec_value.attributes.get("unit_of_measurement")
                if unit in DistanceConverter.VALID_UNITS and unit != UnitOfLength.METERS:
                    distance_m = DistanceConverter.convert(distance_m, unit, UnitOfLength.METERS)
                bermuda_m = distance_m

            # A distance must be a positive, finite number of metres: -1 is a
            # common "no reading" sentinel, and a NaN would carry through the
            # solve into the Kalman state and stay there. A raw range under
            # INVALID_RANGE_M is one too: a wall tablet read a phone across the
            # house at ~0 m, and each one anchored the phone to the tablet.
            if not (isinstance(distance_m, (int, float)) and math.isfinite(distance_m) and distance_m >= INVALID_RANGE_M):
                receiver.pop("distance", None)
                continue

            # Drop a STUCK reading: when a scanner stops hearing the
            # thing its distance sensor keeps the last value instead of
            # going unavailable, and that frozen radius would anchor the
            # fix to a receiver that can no longer see the device. Removing
            # "distance" takes this receiver out of the cycle's candidate
            # solve (see extract_candidate_floors).
            limit = _stale_limit(reading, max_age, stale_factor)
            if limit and age is not None and age > limit:
                receiver.pop("distance", None)
                _LOGGER.debug(
                    "Ignoring stale distance for %s (%.0fs old, max %.0fs)",
                    entity_id, age, limit,
                )
                continue
            # Near-only proxy (``near_only_m`` on the receiver, "Counts only
            # within" on the Edit page): a wall tablet or phone panel that
            # reads things metres away as under a metre is only trusted when
            # someone stands right at it. Past the cut-off - on Bermuda's own
            # distance, before any correction or trim - it drops out of the
            # solve, the floor election and the anchor, like a missed reading.
            near_only = receiver.get("near_only_m")
            if isinstance(near_only, (int, float)) and not isinstance(near_only, bool) and near_only > 0 and bermuda_m >= near_only:
                receiver.pop("distance", None)
                continue
            try:
                distance = distance_m
                # Per-receiver correction factor learned by the
                # calibration (calibration.py); equivalent to a
                # per-scanner RSSI offset in Bermuda's exponential model.
                correction = receiver.get("correction")
                if isinstance(correction, (int, float)) and correction > 0:
                    distance = distance * _close_range_correction(float(correction), distance, eids["data"], close_fade)
                # Per-THING ref-power trim (issue #92): a tag whose
                # transmit power differs from Bermuda's configured
                # ref_power reads consistently long or short from EVERY
                # receiver, which no per-receiver correction can fix.
                # Applied before the slant leg so the height geometry sees
                # the trimmed range, and included in the election distance
                # below (a per-thing constant, so cross-floor ordering
                # for this thing is unchanged).
                distance = distance * thing_factor
                # Known mount height: the estimate is a slant range, so
                # remove the vertical leg (mount height vs the assumed
                # thing height) to get the horizontal distance the 2D
                # solve actually needs. A slant shorter than the vertical
                # leg means "practically underneath" — horizontal ~ 0; the
                # solver's MIN_WEIGHT_RADIUS_M clamp keeps such a near-zero
                # radius from monopolizing the fit. The range guard also
                # rejects NaN/Infinity from a hand-edited data file (NaN
                # fails both comparisons), which would otherwise poison
                # every solve on the floor.
                horizontal = distance
                height = receiver.get("height")
                if isinstance(height, (int, float)) and 0 <= height <= 10:
                    dz = float(height) - thing_h
                    # Floored: sqrt(d^2 - dz^2) has a singularity at
                    # d -> dz where its sensitivity blows up, and any
                    # d <= dz collapsed to EXACTLY 0. Bermuda's filtered
                    # distances are sustainedly biased low, so a filtered
                    # slant could sit below dz for many cycles and the
                    # collapsed radius (clamped to min weight radius at
                    # ~100x the weight of a 5 m receiver) dragged the fix
                    # onto that receiver — the 1.7.0 accuracy regression.
                    # The floor never exceeds the raw slant itself, so a
                    # receiver at ~thing height (dz ~ 0, no singularity)
                    # keeps honest sub-floor readings like the no-height
                    # path does.
                    floor_sq = min(distance * distance,
                                   MIN_WEIGHT_RADIUS_M * MIN_WEIGHT_RADIUS_M)
                    horizontal = math.sqrt(max(distance * distance - dz * dz, floor_sq))
                receiver["cords"]["r"] = floor["scale"] * horizontal
                # Raw SLANT distance for the floor election: radii are in
                # per-floor pixel scales and must not be compared across
                # floors — and the dz correction must not leak in here
                # either. sqrt(d^2 - dz^2) is only valid when the thing
                # is on the receiver's own floor, which is exactly what
                # the election hasn't decided yet: electing on corrected
                # values lets a high-mounted probe hearing the thing
                # through the slab shrink its through-floor slant and
                # steal the election from the correct floor.
                receiver["distance"] = distance
                receiver["raw_distance"] = distance_m  # before correction and trim, for truth marks
                receiver["quality"] = quality
            except ValueError:
                #_LOGGER.info(f"Invalid numerical value: {rec_value.state}")
                pass

async def update_trilateration_and_zone(hass, new_global_data, entity):
    """Trilateration with floor hypothesis competition, soft radius-jump
    weighting and Kalman position smoothing.

    The floor used to be elected by the single nearest receiver before any
    position existed — one noisy reading through a ceiling could steal the
    thing for a cycle (issue #94). Now the top FLOOR_CANDIDATES floors (by
    nearest receiver) are each SOLVED, scored by how well the fix explains
    that floor's whole receiver ensemble, folded into smoothed per-floor
    probabilities, and elected with incumbent hysteresis. The winning floor's
    fix continues into the unchanged Kalman/zone/publish pipeline.
    """
    global apitricords

    # Store last r-values per sensor and entity (for soft radius-jump weighting).
    if not hasattr(update_trilateration_and_zone, "last_r_values"):
        update_trilateration_and_zone.last_r_values = {}
    if not hasattr(update_trilateration_and_zone, "last_floor"):
        update_trilateration_and_zone.last_floor = {}
    _start_released(entity, time.time())

    candidates = extract_candidate_floors(new_global_data, entity)

    if not candidates:
        # No receiver reports any distance for this device: it is out of
        # range. The zone/floor sensors keep their last value (historical
        # behavior), but nearest-zone explicitly reports unknown.
        update_sextant_sensor_state(hass, f"sensor.{entity}_sextant_nearest_room", "unknown")
        return

    # Get previous r-values for this entity
    last_r = update_trilateration_and_zone.last_r_values.get(entity, {})

    # Remember radii for EVERY floor with data — not only the ones solved
    # below — so a floor stays jump-gated even while unelected or briefly
    # pushed out of the candidate cut (keys include the floor: radii are in
    # per-floor pixel scales and must not be compared across floors).
    new_last_r = {}
    for cand in candidates:
        new_last_r.update({(cand["name"], pt[0], pt[1]): pt[2] for pt in cand["cords"]})

    incumbent = update_trilateration_and_zone.last_floor.get(entity)

    # Only floors with enough receivers to trilaterate compete for the solve
    # slots: an unsolvable floor whose single through-slab receiver reads
    # short must not consume a slot and push the only solvable floor out.
    # The incumbent, when solvable, ALWAYS defends its title — even ranked
    # below the cut — so nearest-slant noise alone can never evict it.
    layout = _layout_for(new_global_data, entity)
    estimator = _thing_estimator(layout, entity)
    refs_by_floor = {}
    thing_vec = {}
    fp_gain = 1.0
    own_weight = _thing_fp_weight(layout, entity)
    if estimator != "geometric":
        _seed_thing_gain(layout, entity)
        fp_gain = _tuning(layout, "fingerprint_ref_gain")
        if _tuning(layout, "fingerprint_auto_gain"):
            fp_gain *= _fingerprint_db.gain_for(entity)
        refs_by_floor = fingerprint.build_references(layout, _fingerprint_db.vectors(), fp_gain, extra=_mark_refs(layout, entity))
        thing_vec = fingerprint.thing_vector(layout)
    # A floor with references can compete on its fingerprint with a single
    # receiver hearing the thing; trilateration alone needs three. Only with
    # that receiver close, though: one or two far ones say "within 10 m of
    # the garage", and the best match for that put a phone still out in the
    # drive on the Couch.
    solvable = [
        c for c in candidates
        if len(c["cords"]) >= 3
        or (thing_vec and c["name"] in refs_by_floor and c["nearest_m"] <= FP_ONLY_MAX_NEAREST_M)
    ]
    to_solve = solvable[:FLOOR_CANDIDATES]
    if incumbent is not None and not any(c["name"] == incumbent for c in to_solve):
        inc_cand = next((c for c in solvable if c["name"] == incumbent), None)
        if inc_cand is not None:
            to_solve.append(inc_cand)

    # Phase 1 (event loop): prepare every candidate floor's solve inputs.
    # Phase 2 (executor): the solves themselves - the only real CPU work in
    # the cycle - run off the loop, all of this thing's floors in one job.
    # Phase 3 (event loop): election, filter, zones, publish.
    jobs = []
    for cand in to_solve:
        floor_name, cords = cand["name"], cand["cords"]

        # Physical floor for the geometric weight and the jump comparison, in
        # this floor's pixels. Slant correction (known mount heights) makes
        # near-zero radii a normal reading, and 1/r^2 must not hand one such
        # receiver the whole fit.
        scale = _floor_scale(new_global_data, entity, floor_name)
        min_wr = MIN_WEIGHT_RADIUS_M * scale if scale else 1e-3

        # Soft radius-jump weighting (replaces the old hard 50% discard). A
        # receiver whose radius jumped versus its previous update is
        # DOWN-WEIGHTED rather than dropped, so the solver keeps enough points
        # to fix a position even while every distance is legitimately changing
        # during movement. The measured slant (px) rides along as each point's
        # weight radius, so the solver's 1/r^2 weight reflects what was
        # MEASURED — a projection collapsed to the minimum can't buy influence.
        weighted = []
        min_jump_w = 1.0
        for pt in cords:
            x, y, r, slant_px = pt[0], pt[1], pt[2], pt[3]
            quality = pt[4] if len(pt) > 4 else 1.0
            w = _jump_weight(r, last_r.get((floor_name, x, y)), min_wr)
            # The reading's own reliability (sample count behind a median)
            # multiplies the temporal gate: both are "how much to trust this
            # radius", from independent evidence.
            weighted.append((x, y, r, w * quality, slant_px))
            min_jump_w = min(min_jump_w, w)

        # The device cannot be outside the floor: bound the solver to the
        # extent of the floor's receivers and zones (with some margin) so the
        # fitted position is the best point WITHIN the map, not a runaway fix
        # that would need clamping afterwards.
        zone_polys = _floor_zone_polygons(hass, new_global_data, entity, floor_name)
        xs = [p[0] for p in weighted]
        ys = [p[1] for p in weighted]
        for _zone_id, polygon, _buffer_size, _no_go in zone_polys:
            minx, miny, maxx, maxy = polygon.bounds
            xs.extend((minx, maxx))
            ys.extend((miny, maxy))
        margin = 0.1 * max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
        floor_bounds = (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)

        # Nothing here has moved much since last cycle (every receiver's jump
        # weight says so) and last cycle settled on this same floor: try
        # continuing from there first instead of a fresh multi-start battery.
        # See STABLE_HINT_MIN_JUMP_WEIGHT and trilaterate()'s stable_hint.
        kf_state = _kf_position_state.get(entity)
        stable_hint = None
        if (
            min_jump_w >= STABLE_HINT_MIN_JUMP_WEIGHT
            and kf_state is not None
            and kf_state.get("floor") == floor_name
        ):
            stable_hint = (float(kf_state["x"][0]), float(kf_state["x"][1]))

        jobs.append({
            "floor": floor_name, "weighted": weighted, "bounds": floor_bounds,
            "heard": cand.get("heard") or [],
            "min_wr": min_wr, "stable_hint": stable_hint, "scale": scale,
            "zone_polys": zone_polys,
            "no_vote": cand.get("no_vote") or set(),
            "fingerprint": None if not thing_vec or floor_name not in refs_by_floor else {
                "mode": estimator,
                "thing": thing_vec,
                "refs": refs_by_floor[floor_name],
                "k": _tuning(layout, "fingerprint_k"),
                "missing_m": _tuning(layout, "fingerprint_missing_m"),
                "weight": own_weight if own_weight is not None else _tuning(layout, "fingerprint_weight"),
                "floor_weight": own_weight if own_weight is not None else _tuning(layout, "fingerprint_floor_weight"),
                "gain": fp_gain,
            },
        })
    # Keep this cycle's inputs so a truth mark can re-solve it under other settings.
    # The other floors' proxies as points on each floor's plan: kept with the
    # mark's inputs, and solved as a shadow below while the election log records.
    # Donors are every floor that heard it, not just the solved ones: one
    # basement light is exactly the reading worth borrowing.
    borrowed = {}
    if jobs:
        try:
            borrowed = _cross_floor_points(layout, _floor_frames(hass, layout), to_solve, candidates, _thing_height(layout, entity))
        except Exception as e:  # noqa: BLE001 - a comparison must never cost the thing its position
            _LOGGER.debug("Cross-floor points skipped for %s: %s", entity, e)
        _truth_buffer.remember(entity, jobs, thing_vec if estimator != "geometric" else fingerprint.thing_vector(layout), fp_gain, estimator,
                               raw_vec=_raw_vector(layout), cross=borrowed)

    solved = {}  # floor name -> everything the publish pipeline needs
    if jobs:
        # asyncio.gather of synchronous work is sequential: with the solves
        # inline, every thing's fits ran back to back on the event loop in
        # one burst per cycle. On a Pi that burst visibly stalled HA; this is
        # why the upstream interval had to go from 1 s to 15 s.
        results = await hass.async_add_executor_job(_solve_floor_jobs, jobs)
    else:
        results = []
    # Shadow only, and only while the election log records: what each floor's
    # fix would be with the other floors' proxies helping. Nothing reads it.
    shadows = {}
    if results and borrowed and _tuning(layout, "election_log_hours") > 0:
        try:
            shadows = await hass.async_add_executor_job(_solve_cross_floor, jobs, results, borrowed)
        except Exception as e:  # noqa: BLE001 - a log line must never cost the thing its position
            _LOGGER.debug("Cross-floor shadow fix skipped for %s: %s", entity, e)
    for job, outcome in zip(jobs, results, strict=False):
        if outcome is None:
            continue  # this floor's readings don't converge; not a contender
        fix, conf, rms_m, fp = outcome
        floor_name, weighted, floor_bounds = job["floor"], job["weighted"], job["bounds"]
        zone_polys, scale = job["zone_polys"], job["scale"]
        solved[floor_name] = {
            "fix": fix,
            "weighted": weighted,
            "heard": job.get("heard") or [],   # (proxy, metres) behind this floor's solve
            "bounds": floor_bounds,
            "zone_polys": zone_polys,
            "scale": scale,
            "conf": conf,
            "rms_m": rms_m,     # kept for the elected floor's telemetry payload
            "fp": fp,           # fingerprint match telemetry (None when unused)
        }

    # Store current r-values for next time
    update_trilateration_and_zone.last_r_values[entity] = new_last_r

    if not solved:
        # No candidate floor has three converging receivers (historical
        # behavior: sensors keep their last value until pruned).
        return

    valid_floors = {f["name"] for f in (layout or {}).get("floor", [])}

    # The elected floor was renamed or deleted in the data file: that is a
    # change of world, not a dark blip — routing it into the grace below
    # would freeze the ghost name for the grace period and then elect
    # whichever OTHER floor inherited the stale probability mass. Reset the
    # whole election state instead (exactly like a prune), so this cycle's
    # fresh scores elect the renamed floor immediately.
    if incumbent is not None and incumbent not in valid_floors:
        _floor_probability.pop(entity, None)
        _floor_probability_at.pop(entity, None)
        _floor_challenge.pop(entity, None)
        _floor_dark_cycles.pop(entity, None)
        _floor_since.pop(entity, None)
        update_trilateration_and_zone.last_floor.pop(entity, None)
        incumbent = None

    # Dark-incumbent grace: the elected floor blipping below three receivers
    # (or its solve failing) for a few cycles is a sensor hiccup, not
    # evidence the thing moved — hold everything frozen: last published
    # values stand, probabilities are NOT updated (a competitor must not
    # accumulate election lead from the incumbent's blind cycles), and no
    # other floor inherits incumbency by forfeit. Only a disappearance
    # longer than the grace lapses the incumbency, and then the best solved
    # floor is adopted on its merits.
    if incumbent is not None and incumbent not in solved \
            and incumbent in _floor_probability.get(entity, {}):
        dark_since = _floor_dark_cycles.setdefault(entity, time.time())
        _behind_since.pop(entity, None)  # a blind cycle breaks the "led every cycle" run _door_let_out needs
        if time.time() - dark_since < FLOOR_DARK_GRACE_S:
            return
        incumbent = None  # dark beyond grace: incumbency lapses
    _floor_dark_cycles.pop(entity, None)
    # Fit quality alone cannot separate floors joined by an open space: a
    # phone in the office below a catwalk is explained about as well by the
    # upstairs receivers around the void as by the office ones (measured
    # live at 0.54 / 0.46, incumbent never challenged). The floor whose
    # receivers are physically nearest gets the benefit of the doubt.
    prox_scores = _proximity_weighted_scores(
        {f: s["conf"] for f, s in solved.items()},
        {c["name"]: c.get("near_k_m", c.get("nearest_m")) for c in candidates},
        _tuning(layout, "floor_proximity_weight"),
        _tuning(layout, "floor_proximity_blend"),
        {c["name"]: c.get("near_k_any_m") for c in candidates},
    )
    # The floor's own prior (layout floor["bias"], default 1): in a house the
    # ground floor is where things usually are, and a phone on the kitchen
    # counter must not tie with the bedroom directly above it. Shaped by the
    # floor's bias field at where THIS floor's solve put the thing, so the
    # prior can differ beside a void from what it is over a slab.
    biases = {f: _floor_bias(layout, f, solved[f]["fix"]) for f in prox_scores}
    # The access point the owner's phone or watch is joined to, through its
    # learned footprint (wifi.py): a floor that access point never means
    # scores less. Only for the owner's phones and watches; see wifi_floor_weight.
    wifi_factors = {f: _wifi_floor_factor(entity, layout, f) for f in prox_scores}
    # Where this thing usually is at this hour (habits.py), when switched on for it.
    habit_factors = _habit_floor_factors(hass, layout, entity, list(prox_scores))
    scores = {f: s * biases[f] * wifi_factors[f] * habit_factors.get(f, 1.0) for f, s in prox_scores.items()}
    # Every contender's own fix and how its score was built, not just the
    # winner's. A bias field is tuned against exactly this: where did each
    # floor's solve land, and what did the election make of it. The published
    # odds are smoothed and the losing floors' fixes were never published, so
    # without this a wrong election cannot be replayed under another field.
    # Where the floors are registered against each other (registration.py)
    # each fix is also given in the shared house frame, in metres. Two floors
    # that both hear a thing line-of-sight should put it in the same place;
    # how far apart they put it is evidence no single floor's fit contains.
    frames = _floor_frames(hass, layout)
    floor_cands = {
        f: {
            "fix": [round(float(solved[f]["fix"][0]), 1), round(float(solved[f]["fix"][1]), 1)],
            **_house_position(frames.get(f), solved[f]["fix"]),
            "conf": round(solved[f]["conf"], 4),
            "prox": round(prox_scores[f], 4),
            "bias": round(biases[f], 4),
            "wifi": round(wifi_factors[f], 4),
            **({"habit": round(habit_factors[f], 4)} if f in habit_factors else {}),
            "score": round(scores[f], 4),
            # Which proxies said what, per floor. The scores alone cannot tell
            # a floor that lost from a floor that was not listening: Meg's
            # catwalk went from eight receivers to three and the floor below
            # won on what was left, and no telemetry said so.
            "heard": [[name, metres] for name, metres in (solved[f].get("heard") or [])],
            # The shadow fix with the other floors' proxies borrowed (logged only).
            **({"cross": shadows[f]} if f in shadows else {}),
        }
        for f in scores
    }
    probs = _update_floor_probabilities(entity, scores, valid_floors)
    now = time.time()
    # The incumbent's required lead grows with how long it has held the floor
    # (up to floor_tenure_bonus at floor_tenure_full_secs), so a floor that
    # has been right for ten minutes is not unseated by one geometry fluke.
    tenure = max(0.0, now - _floor_since.get(entity, now))
    margin = _tuning(layout, "floor_switch_margin") + _tuning(layout, "floor_tenure_bonus") * min(
        1.0, tenure / _tuning(layout, "floor_tenure_full_secs")
    )
    zs = _zone_state.get(entity) or {}   # last cycle's room, on the incumbent floor
    switch_secs = _tuning(layout, "floor_switch_secs")
    # Shut in a room on this floor (_elect_zone forgets it when the door opens): no stairs
    # behind a shut door, so only a strong lead held for door_leave_secs moves it.
    # Only while still in that room: one let out into the hall may take the stairs.
    _door_let_out(entity, incumbent, scores, now)
    shut_in = _floor_held_by_door(entity, incumbent)
    if shut_in:
        margin = max(margin, _tuning(layout, "door_floor_margin"))
        switch_secs = max(switch_secs, _tuning(layout, "door_leave_secs"))
    lowest_floor_name, challenge = _elect_floor(
        probs, incumbent, solved, _floor_challenge.get(entity),
        now=now, switch_secs=switch_secs, margin=margin, scores=scores,
        held=bool(zs.get("locked")) and zs.get("still_since") is not None, shut_in=shut_in,
    )
    if challenge is None:
        _floor_challenge.pop(entity, None)
    else:
        _floor_challenge[entity] = challenge
    if lowest_floor_name is None:
        return  # nothing electable this cycle: keep last values

    came_from = update_trilateration_and_zone.last_floor.get(entity)
    if came_from != lowest_floor_name:
        # The Kalman state holds pixel coordinates in the previously elected
        # floor's map space; it must not carry over to the newly elected floor.
        # Neither may the zone election: its polygons are that floor's.
        _kf_position_state.pop(entity, None)
        _zone_state.pop(entity, None)
        _subzone_state.pop(entity, None)
        _anchor_state.pop(entity, None)
        _floor_since[entity] = now
        update_trilateration_and_zone.last_floor[entity] = lowest_floor_name

    elected = solved[lowest_floor_name]
    # The elected floor's match is the one whose thing-vs-reference range
    # ratio says something about the probe gain; fold it in (slowly).
    fp_tel = elected.get("fp")
    if fp_tel and fp_tel.get("ratio") and _tuning(layout, "fingerprint_auto_gain"):
        _fingerprint_db.learn(fp_tel["ratio"], fp_tel.get("conf") or 0.0, entity=entity)
    weighted = elected["weighted"]
    _learn_range_scale(entity, _range_ratio(elected["fix"], weighted, elected["scale"]), elected["conf"],
                       _applied_range_scale(layout, entity))
    _persist_fp_gains(hass, now)
    zone_polys = elected["zone_polys"]
    floor_bounds = elected["bounds"]
    scale = elected["scale"]
    tricords = elected["fix"]
    # A thing sitting on a proxy is placed on the proxy (see _elect_anchor).
    anchor = _elect_anchor(entity, lowest_floor_name, _floor_receivers(layout, lowest_floor_name), layout, now=now)
    if anchor is not None and tricords is not None:
        tricords = (anchor["x"], anchor["y"])
        elected["conf"] = max(elected["conf"], ANCHOR_CONF)
    # The Bluetooth answer, kept as "raw" even when a radar target replaces
    # it: the radar pairing is made against it, so it must not become the
    # target it was paired with, or a thing would stick to a target for good.
    # A fix that is not a pair of finite numbers (a NaN from a bad input
    # upstream) is no fix: fed to the filter it would stay in its state and
    # spoil every position after it.
    if tricords is not None and not _finite_xy(tricords):
        _LOGGER.debug("Dropping a non-finite fix for %s on %s", entity, lowest_floor_name)
        tricords = None
    ble_fix = tricords
    radar_claim = _radar_claim(entity, lowest_floor_name, layout)
    if radar_claim is not None and tricords is not None:
        tricords = tuple(radar_claim["cords"])
        elected["conf"] = max(elected["conf"], ANCHOR_CONF)

    if tricords is not None:
        # Constant-velocity Kalman smoothing of the published position. The RAW
        # trilaterated fix feeds the filter (so the estimate is never biased by
        # the zone snapping applied below); the filtered output is clipped to the
        # floor bounds inside the helper.
        avg_x, avg_y = _kalman_position_update(
            entity, lowest_floor_name, tricords, scale, floor_bounds
        )

        # A fix outside every zone is physically implausible (BLE noise pushed
        # it into a wall or off the apartment): publish the nearest point on
        # the zone union instead. Snapping is applied to the filter OUTPUT only;
        # the filter state keeps the raw fix, so smoothing is not biased toward
        # the boundary.
        test_point = Point(float(avg_x), float(avg_y))
        # Out of a void, stay on the side the thing is already on.
        zst = _zone_state.get(entity)
        incumbent_room = zst.get("zone") if isinstance(zst, dict) and zst.get("floor") == lowest_floor_name else None
        outside_m = None
        valid = zone_polys.snap[0] if isinstance(zone_polys, _FloorZones) else None
        # Cats stay in: a cat's fix is only ever snapped into the nearest room.
        # Only the ground floor has a way out: a fix past an upstairs wall is BLE noise, not a balcony.
        walk_out = _ground_floor(layout, lowest_floor_name)
        if walk_out and valid is not None and thing_class(layout, entity) != "cat" and isinstance(scale, (int, float)) and scale > 0:
            outside_m = float(valid.distance(test_point)) / scale
        # The unsmoothed fix's distance too: the filter clips to the floor's
        # bounds, which can hide how far out a thing really is.
        outside_raw_m = None
        if outside_m is not None and ble_fix is not None:
            outside_raw_m = float(valid.distance(Point(float(ble_fix[0]), float(ble_fix[1])))) / scale
        n_prox = len(weighted)
        nearest_m = (round(min(pt[2] for pt in weighted) / scale, 2) if weighted and scale else None)
        # A dog in the garden is heard faintly, by few: its second way out.
        faint = None
        if walk_out and thing_class(layout, entity) == "dog" and _tuning(layout, "outside_faint_prox") > 0:
            faint = _faint_signal(n_prox, nearest_m, _tuning(layout, "outside_faint_prox"),
                                  _tuning(layout, "outside_faint_m"), _tuning(layout, "outside_near_m"))
        is_outside = _outside_election(entity, outside_m, _tuning(layout, "outside_margin_m"),
                                       _tuning(layout, "outside_secs"), now, faint)
        snapped = snap_point_into_zones(
            zone_polys, test_point, prefer=incumbent_room,
            prefer_margin_px=NO_GO_SNAP_STICK_M * (scale if isinstance(scale, (int, float)) and scale > 0 else 0.0),
        )
        if snapped is not None:
            test_point = snapped
            avg_x, avg_y = float(snapped.x), float(snapped.y)
        # The instantaneous zone of the published point, and the nearest zone
        # no matter how far - both raw, cycle-by-cycle answers, still exposed
        # (nearest_zone as its own sensor, zone_raw in the API) for anything
        # that wants them.
        instant_zone = find_zone_for_point(hass, new_global_data, entity, lowest_floor_name, test_point)
        nearest_zone = find_nearest_zone(hass, new_global_data, entity, lowest_floor_name, test_point)
        # The PUBLISHED zone gets the same treatment floors already had:
        # membership probabilities smoothed over cycles, a margin and a
        # wall-clock dwell before a change, and a lock while the thing is
        # demonstrably still. Half of all zone changes in a 24 h sample were
        # A->B->A flips at a median dwell of 21 s; this is where they went.
        # An anchored thing's position is certain (it is on that proxy):
        # elect its room and spot from the point, not the filter's old
        # uncertainty ellipse, which would keep a small spot from ever winning.
        kf_for_election = None if anchor is not None else _kf_position_state.get(entity)
        closed = _closed_rooms(hass, zone_polys, layout, now)
        if closed:
            closed -= _companion_rooms(hass, layout, entity, lowest_floor_name, now)
        doors_shut = _doors_shut(hass, zone_polys)
        activity = _activity(entity, _tag_beacons.get(entity))
        zone, zone_locked, zone_speed = _elect_zone(
            entity, lowest_floor_name, instant_zone, test_point,
            kf_for_election, zone_polys, scale, layout, now=now,
            hold=(_floor_challenge.get(entity) or {}).get("since") is not None,  # a margin challenge, not a small lead
            anchor_point=Point(anchor["x"], anchor["y"]) if anchor is not None else None,
            closed=closed, doors_shut=doors_shut,
            new_floor=came_from is not None and came_from != lowest_floor_name,
            still=_still_hold(entity, activity, now, layout),
        )
        # Sub-zone: only the elected zone's own sub-zones are eligible, with
        # membership smoothing, exit hysteresis, dwell and the zone lock (see
        # _elect_subzone). parent_zone always names the enclosing main zone.
        sub_zone, parent_zone = _elect_subzone(
            entity, lowest_floor_name, zone, zone_locked, test_point, kf_for_election,
            _floor_sub_zone_polygons(hass, new_global_data, entity, lowest_floor_name), scale, layout, now=now,
            fp=elected.get("fp"),
        )
        # Spot habits: the same step _elect_zone just counted into this spot's room, and only then.
        step = _habits_step.pop(entity, None)
        if (step and step[0] == now and step[2] == _habit_zone(lowest_floor_name, zone)
                and sub_zone and sub_zone != "unknown" and not is_outside):
            habits_mod.learn(_habits, entity, habits_mod.spot_key(step[2], sub_zone), now, step[1], _local_tz, field="s")
        # After the election: its stillness clock now includes this cycle.
        if not is_outside:
            _keep_pins_fresh(hass, entity, lowest_floor_name, now)
        # Back from outside: the room and spot times start then, not when the election last moved.
        back_at = (_outside_state.get(entity) or {}).get("back_at")
        room_since, spot_since = ((_zone_state.get(entity) or {}).get("since"), (_subzone_state.get(entity) or {}).get("since"))
        if back_at is not None:
            room_since, spot_since = (None if t is None else max(t, back_at) for t in (room_since, spot_since))
        row = {
                "ent": entity,
                "cords": [avg_x, avg_y],
                "zone": zone,
                "zone_raw": instant_zone,
                "closed": sorted(closed),   # rooms shut to it this cycle, for the replay
                # Beyond every room for long enough: "Outside", not the nearest room.
                "outside": is_outside,
                # What the fit looked like: proxies used, nearest one in metres
                # (a thing outside is heard faintly, by few).
                "n_prox": n_prox,
                "nearest_m": nearest_m,
                "outside_m": None if outside_m is None else round(outside_m, 2),
                "outside_raw_m": None if outside_raw_m is None else round(outside_raw_m, 2),
                "zone_locked": zone_locked,
                # Shut in its room behind a closed door (_shut_in): the floor holds against a lead.
                "shut_in": _floor_held_by_door(entity, lowest_floor_name),
                # A motion collar's "still" / "moving" this cycle (_activity), else None.
                "activity": activity,
                # When this room and this spot were entered: kept across a
                # restart, where the sensors' own timestamps are not.
                # Outside: when the spell outside began (not kept over a restart: the election starts again).
                "since": (_outside_state.get(entity) or {}).get("outside_at") if is_outside else room_since,
                "spot_since": spot_since,
                "sub_zone": sub_zone,
                # Smoothed sub-zone membership shares (name -> share, plus
                # "unknown"), the sub-zone counterpart of "floors" below.
                "sub_zones": _subzone_probs(entity),
                # The proxy the thing is anchored to (near-field), or None.
                "anchor": None if anchor is None else anchor["slug"],
                "speed": None if zone_speed is None else round(zone_speed, 2),
                "floor": lowest_floor_name,
                # The exact solver input (post-correction, post-filter), for
                # the panel's trilateration circles and signal lines: proxy x,
                # y, distance (px), and the weight the solver gave it.
                "radii": [[float(pt[0]), float(pt[1]), float(pt[2]), _solver_weight(pt, scale)] for pt in weighted],
                # Smoothed floor-election probabilities, for debugging "why
                # did it pick this floor" (issue #94).
                "floors": {f: round(p, 3) for f, p in probs.items()},
                # This cycle's raw contenders behind those smoothed odds: each
                # floor's own fix, fit, proximity-weighted score, bias (scalar
                # x field) and final score. What a bias field is tuned from.
                "floor_cands": floor_cands,
                # Positioning telemetry for the eval harness (tools/sextant_eval.py)
                # and the debug tab: the pre-Kalman, pre-snap trilaterated fix
                # next to the published (filtered + snapped) `cords`, so solver
                # bias can be told apart from filter lag; plus this fix's
                # weighted RMS residual (m) and the elected floor's confidence.
                # Both frontends read named fields, so these keys are inert.
                "raw": [round(float(ble_fix[0]), 2), round(float(ble_fix[1]), 2)],
                # The mmWave radar this thing was placed by this cycle, or None.
                "radar": None if radar_claim is None else radar_claim.get("radar_name"),
                "rms_m": None if elected["rms_m"] is None else round(elected["rms_m"], 3),
                "conf": round(elected["conf"], 3),
                # This thing's learned range scale (applied only with range_auto_scale).
                "range_scale": round(_range_scale.get(entity, 1.0), 3),
                # Fingerprint fusion telemetry: which estimator ran, the
                # fingerprint's own fix and confidence, and the reference
                # receivers it was averaged from (see fingerprint.py).
                "estimator": estimator,
                "fp": elected.get("fp"),
                "updated": time.time(),
        }
        apitricords = update_or_add_entry(apitricords, row)
        await update_apitricords(hass, apitricords)
        # Opt-in: keep this cycle's election for replay (election_log.py).
        if _tuning(layout, "election_log_hours") > 0:
            # With what the thing's latest iBeacon frame said: a collar's Shake or Fall slot sends its own minor.
            beacon = _tag_beacons.get(entity)
            election_log.get(hass).add({**row, "beacon": beacon} if beacon else row, row["updated"])
        # Feed the position history. Stored in METRES in this floor's frame, so
        # a later map re-export (which changes every pixel) cannot move the
        # past; the pixel projection happens at render time. A floor with no
        # scale has no metric frame, so its fixes are not recordable.
        if scale:
            try:
                get_position_history(hass).record(
                    entity, time.time(), avg_x / scale, avg_y / scale,
                    lowest_floor_name, scale, zone, sub_zone)
            except Exception as e:  # history must never break tracking
                _LOGGER.debug("Position history record failed for %s: %s", entity, e)
        # Just heard: presence "here", and the moment it was heard.
        here = _presence_attrs(time.time(), time.time(), layout)
        _presence_published[entity] = "here"
        loc_state, loc_attrs = _location_state(zone, sub_zone, parent_zone, lowest_floor_name, layout)
        if is_outside:
            loc_state, loc_attrs = "Outside", {**loc_attrs, "kind": "outside", "spot": None}
            zone = "Outside"
        loc_attrs = {**loc_attrs, **{k: row.get(k) for k in persons_mod.FIT_KEYS if row.get(k) is not None}}
        u_floor, u_room, u_spot = _usual_attrs(layout, entity, now)
        shown = _shown(entity, activity, now)
        moving = {"activity": shown} if shown else {}
        update_sextant_sensor_state(hass, f"sensor.{entity}_sextant_room", zone,
                                    {"area_id": room_area(layout, lowest_floor_name, zone)[0], **here, **u_room, **moving})
        update_sextant_sensor_state(hass, f"sensor.{entity}_sextant_nearest_room", nearest_zone, dict(here))
        update_sextant_sensor_state(hass, f"sensor.{entity}_sextant_floor", lowest_floor_name, {**here, **u_floor})
        update_sextant_sensor_state(hass, f"sensor.{entity}_sextant_spot", sub_zone, {"room": parent_zone, **here, **u_spot})
        loc_attrs = {**loc_attrs, **here, **moving}
        if (settled := rooms_mod.settled_conf_of(loc_attrs, row["updated"])) is not None:
            loc_attrs["settled_conf"] = settled
        else:
            loc_attrs.pop("settled_conf", None)
        update_sextant_sensor_state(hass, f"sensor.{entity}_sextant_location", loc_state, loc_attrs)

def room_area(layout, floor_name, room_name):
    """(area_id, floor_id): the Home Assistant area a room is linked to, and
    the Home Assistant floor its Sextant floor is linked to. None where unlinked.

    A room is a shape on a plan and an area is a grouping of devices; linked,
    an automation can act on the area a thing is in ("the lights where Alex
    is") without a lookup table of its own.
    """
    floors = layout.get("floor") if isinstance(layout, dict) else None
    for floor in floors or []:
        if isinstance(floor, dict) and floor.get("name") == floor_name:
            floor_id = floor.get("floor_id") if isinstance(floor.get("floor_id"), str) else None
            for zone in floor.get("zones") or []:
                if zone.get("entity_id") == room_name and not zone.get("no_go"):
                    area = zone.get("area_id")
                    return (area if isinstance(area, str) and area else None), floor_id
            return None, floor_id
    return None, None


def _location_state(zone, sub_zone, parent_zone, floor, layout=None):
    """(state, attributes) for the fused location sensor: the finest place known.

    The state is the spot when the thing is in one and the room when it is
    not, so one entity answers "where is it" at whatever resolution is
    available. Which of the two it is matters to some automations and is not
    recoverable from the string - "Couch" and "Office" look alike - so `kind`
    says, and `room` is always filled in. A spot's room comes from the spot's
    parent rather than from the elected room: they can disagree for a cycle
    while a thing crosses a boundary, and the room containing the spot is the
    one that matches the state being published.
    """
    known = sub_zone and sub_zone != "unknown"
    # The spot's own room first; failing that (a spot drawn outside every
    # room has no parent) the elected room, which is still a better answer
    # than "unknown" for a thing whose room IS known.
    parent = parent_zone if known and parent_zone and parent_zone != "unknown" else None
    room = parent or zone or "unknown"
    area_id, floor_id = room_area(layout, floor, room)
    return (
        (sub_zone if known else (zone or "unknown")),
        {
            "kind": "spot" if known else "room",
            "room": room,
            "spot": sub_zone if known else None,
            "floor": floor or "unknown",
            # The linked Home Assistant area and floor (None where unlinked).
            "area_id": area_id,
            "floor_id": floor_id,
        },
    )


def _solve_floor_jobs(jobs):
    """Run one thing's candidate-floor solves. Pure CPU; executor-safe.

    Each job carries everything the fit needs (see the phase comments in
    update_trilateration_and_zone); nothing here touches hass or the
    election state. Returns, per job, ``(fix, confidence, rms_m)`` or None
    when that floor's readings do not converge.
    """
    out = []
    for job in jobs:
        fix = conf = rms_m = None
        if len(job["weighted"]) >= 3:
            fix = trilaterate(
                job["weighted"], bounds=job["bounds"],
                min_weight_radius=job["min_wr"], stable_hint=job["stable_hint"],
            )
        if fix is not None:
            # Position-only proxies helped place the fix but don't vouch for the floor.
            # job["heard"] is (entity_id, m) in the same order as weighted.
            no_vote = job.get("no_vote") or ()
            conf, rms_m, _coverage = _score_floor_fit(fix, job["weighted"], job["scale"])
            if no_vote:
                voters = [p for p, h in zip(job["weighted"], job.get("heard") or ()) if h[0] not in no_vote]
                if voters:
                    conf = _score_floor_fit(fix, voters, job["scale"])[0]  # rms_m stays the whole solve's
            # A fit landing in this floor's no-go zone is physically impossible
            # here (issue #60): down-weight it so the competition prefers the
            # floor where that spot is a real room. Down-weight, not eliminate -
            # a sole candidate still wins and is snapped out by the caller.
            conf *= _no_go_factor(fix, job["zone_polys"], job["scale"])
        geometric = fix is not None
        fix, conf, fp = _fuse_fingerprint(job.get("fingerprint"), fix, conf)
        # A fingerprint-only fix has no geometry to check it, so check it
        # against the nearest receiver: two garage proxies reading 2 m put
        # phones on the Couch, 13 m away, off a match that fitted nothing.
        if fix is not None and not geometric and job["weighted"] and job.get("scale"):
            x, y, r = min(job["weighted"], key=lambda pt: pt[2])[:3]
            if math.hypot(fix[0] - x, fix[1] - y) > r + FP_ONLY_MAX_NEAREST_M * job["scale"]:
                fix = None
        if fix is None:
            out.append(None)
            continue
        out.append((fix, conf, rms_m, fp))
    return out


def _fuse_fingerprint(spec, geo_fix, geo_conf):
    """Blend the geometric fit with the fingerprint match for one floor.

    Returns (fix, conf, telemetry). With no fingerprint inputs the geometric
    answer passes through. In "fingerprint" mode the match replaces the
    fit (the fit is the fallback where no reference matched); in "fused"
    mode the fix is the weighted blend of the two and the confidence
    likewise, so a floor that only one estimator can place still competes
    on that estimator alone.
    """
    if spec is None:
        return geo_fix, geo_conf, None
    m = fingerprint.match(spec["thing"], spec["refs"], k=spec["k"], missing_m=spec["missing_m"])
    telemetry = None if m is None else {
        "fix": [round(m["x"], 1), round(m["y"], 1)],
        "conf": round(m["conf"], 3),
        "score": round(m["score"], 3),
        "refs": m["refs"],
        # Thing/reference range ratio over the receivers both were heard
        # by (>1: references read short), and the gain the references were
        # built with - the auto-gain loop's input and output.
        "ratio": None if m.get("ratio") is None else round(m["ratio"], 3),
        "gain": round(float(spec.get("gain", 1.0)), 3),
        # The geometric end of the blend, so a client can show both ends of the slider.
        "geo": None if geo_fix is None else [round(float(geo_fix[0]), 1), round(float(geo_fix[1]), 1)],
    }
    if m is None:
        return geo_fix, geo_conf, None
    if spec["mode"] == "fingerprint" or geo_fix is None:
        return (m["x"], m["y"]), m["conf"], telemetry
    # A match whose scale disagrees with the thing (its own gain still being learned, or a radio
    # unlike the probes) is trusted less: the Office Tile read 1.5x its best reference and the
    # fingerprint half of every fix dragged it two rooms over.
    trust = fingerprint.trust(m.get("ratio"))
    telemetry["trust"] = round(trust, 2)
    w, wf = spec["weight"] * trust, spec["floor_weight"] * trust
    fix = ((1.0 - w) * geo_fix[0] + w * m["x"], (1.0 - w) * geo_fix[1] + w * m["y"])
    conf = (1.0 - wf) * geo_conf + wf * m["conf"]
    return fix, conf, telemetry


def update_or_add_entry(data, new_entry):
    """Replace the entry for new_entry["ent"] in place, or append it.

    Every field is refreshed (the caller always builds a complete entry), so
    a new telemetry key needs no change here.
    """
    for item in data:
        if item["ent"] == new_entry["ent"]:  # Check if "ent" already exists
            item.update(new_entry)
            return data

    # If "ent" was not found, add as new post
    data.append(new_entry)
    return data


def _forget_thing_state(ent, keep_sighting=False):
    """Drop what the tracking loop remembers about one thing: the Kalman state
    (a returning thing re-seeds fresh rather than predicting velocity across
    the absence), the room, spot, anchor and Outside elections, and the whole
    floor election - probabilities, pending challenge and the incumbency
    itself, since it may come back on another floor and an hours-stale
    incumbent must not enjoy hysteresis against it. Jump-gate radii from
    before the absence are equally meaningless.

    keep_sighting leaves the last sighting and the published presence, so the
    stale-position prune can still say "away since". For a thing forgotten on
    purpose (ws_thing_forget) that memory is the point, and its radar pin,
    robot and error bookkeeping go too."""
    tables = [_kf_position_state, _zone_state, _shut_in, _let_out, _behind_since, _outside_state, _subzone_state, _anchor_state, _floor_probability,
              _floor_probability_at, _floor_challenge, _floor_dark_cycles, _floor_since, _arrivals]
    if not keep_sighting:
        tables += [_last_seen, _presence_published, _radar_still, _radar_last_pin, _robot_state, _thing_error_counts]
    for table in tables:
        table.pop(ent, None)
    getattr(update_trilateration_and_zone, "last_floor", {}).pop(ent, None)
    getattr(update_trilateration_and_zone, "last_r_values", {}).pop(ent, None)


# Things released (release_thing) that their next cycle has yet to start afresh.
_released = set()


def release_thing(hass, ent):
    """Let a thing go from a room or floor it is wrongly held in - a stationary lock, or shut in
    behind a door whose opening no cycle saw - so the next cycle elects both afresh. Its sighting,
    history and settings stay. False for a thing Sextant has no sensors for. The Live page's
    Release, the sextant.release action and each thing's Release button all come here."""
    ent = str(ent or "").strip()
    if not ent or f"sensor.{ent}_sextant_room" not in (hass.data.get("sextant_sensors") or {}):
        return False
    _forget_thing_state(ent, keep_sighting=True)
    # Again when its next cycle starts: one already solving it would write the old floor back.
    _released.add(ent)
    _LOGGER.info("Released %s: its room and floor are elected afresh", ent)
    return True


def _start_released(entity, now):
    """At the start of a released thing's cycle: forget it again, and let it in as one arriving
    from another floor, which cannot be placed in a shut room (nor shut in it) on the first pick."""
    if entity in _released:
        _released.discard(entity)
        _forget_thing_state(entity, keep_sighting=True)
        _zone_state[entity] = _new_zone_state(None, now)


async def prune_stale_positions(hass):
    """Drop things not detected by any receiver for the timeout period.

    Without this, a person who left home stayed on the map at their last
    position forever, and the zone/floor sensors kept the stale values.
    """
    global apitricords
    timeout = STALE_POSITION_SECS
    layout = get_layout(hass)
    if isinstance(layout, dict):
        configured = layout.get("position_timeout")
        if isinstance(configured, (int, float)) and configured > 0:
            timeout = configured

    now = time.time()
    stale_ents = {e["ent"] for e in apitricords if now - e.get("updated", now) > timeout}
    # State restored over a restart for a thing not heard since has no row
    # here, and would otherwise keep its incumbency (and be saved again)
    # forever. It is as old as the last time the thing was seen.
    live = {e["ent"] for e in apitricords}
    restored = (set(_kf_position_state) | set(_zone_state) | set(_subzone_state)
                | set(getattr(update_trilateration_and_zone, "last_floor", {}))) - live
    stale_ents |= {
        ent for ent in restored
        if now - ((_last_seen.get(ent) or {}).get("updated") or 0) > timeout
    }
    if not stale_ents:
        return
    if live & stale_ents:
        apitricords = [e for e in apitricords if e["ent"] not in stale_ents]
        await update_apitricords(hass, apitricords)
    # History is deliberately NOT pruned with the live entry: the point of it is
    # to survive the absence. Just break the line so the scrubber does not draw
    # a straight segment across the gap.
    try:
        hist = get_position_history(hass)
        for ent in stale_ents:
            hist.mark_gap(ent)
    except Exception as e:
        _LOGGER.debug("Position history gap mark failed: %s", e)
    for ent in sorted(stale_ents):
        _forget_thing_state(ent, keep_sighting=True)
        _LOGGER.info("Thing %s not seen for %ss; clearing its position", ent, timeout)
        gone = _presence_attrs((_last_seen.get(ent) or {}).get("updated"), now, layout if isinstance(layout, dict) else {})
        _presence_published[ent] = gone["presence"]
        loc_state, loc_attrs = _location_state("unknown", "unknown", "unknown", "unknown")
        # No usual_* here: only presence is patched while it is away, so they would freeze at this hour.
        update_sextant_sensor_state(hass, f"sensor.{ent}_sextant_room", "unknown", {"area_id": None, **gone})
        update_sextant_sensor_state(hass, f"sensor.{ent}_sextant_floor", "unknown", dict(gone))
        update_sextant_sensor_state(hass, f"sensor.{ent}_sextant_nearest_room", "unknown", dict(gone))
        update_sextant_sensor_state(hass, f"sensor.{ent}_sextant_spot", "unknown", {"room": "unknown", **gone})
        update_sextant_sensor_state(hass, f"sensor.{ent}_sextant_location", loc_state, {**loc_attrs, **gone})

# How long a slug Bermuda no longer tracks keeps its settings before the
# sweep below forgets it: a Bermuda reload or restart, and an untrack undone
# within the hour (debugging), must cost a thing nothing - but a slug Bermuda
# has left for good (a rename, an IRK swap, a Tile whose ID rotated) is a
# ghost after that, and nothing else ever removes it.
ORPHAN_GRACE_S = 3600.0


def _thing_settings_tables(layout):
    """The layout's per-thing tables, minus thing_ids.

    thing_ids is the memory of which slug was which device (see
    carry_renamed_thing_settings), not settings: it is written by the rename
    carry, read to answer "is this the same device?", and deliberately never
    swept - an old name's identity is exactly what a future rename needs.
    """
    return {key: table for key, table in (layout or {}).items()
            if key.startswith("thing_") and key != "thing_ids" and isinstance(table, dict)}


async def carry_renamed_thing_settings(hass, tracked, ids):
    """A device Bermuda renamed takes its settings to the new slug.

    Bermuda names a device after whatever it can resolve - its beacon id, or
    a name the beacon advertises - and which of those wins can change across
    a restart: the same beacon has been tracked under three slugs in a week,
    and every rename stranded its name, class, colour and owner on the old
    one until someone set them up again by hand.

    ``ids`` is Bermuda's current ``{slug: unique_id}`` for the tracked set
    (bermuda_source.async_get_tracked_unique_ids); the unique_id is the
    device, constant across every rename. Each sighting of a slug is
    remembered against it in the layout's ``thing_ids``. When a tracked slug
    carries no settings of its own and an untracked slug with the same
    unique_id has some - the same device's previous name - they move across,
    remembered sighting and learned gains included, and the old name's state
    is forgotten. A rename costs one cycle instead of a re-setup; without
    this the sweep would delete the old name's settings once its grace ran
    out, and the device would start from scratch under the new one.
    """
    # Every slug Bermuda reports now counts as tracked, even one the caller's set
    # has not caught up with, or one two devices share (its id is None).
    tracked = set(tracked) | set(ids)
    shared = {u for u in ids.values() if u and list(ids.values()).count(u) > 1}

    def plan(layout):
        """(identities to remember, {receiver: donors}) for this layout."""
        # shortcut: thing_ids keeps every slug ever seen and never shrinks; prune it if a layout ever nears MAX_ITEMS_PER_LIST-sized tables.
        known = {s: u for s, u in (layout.get("thing_ids") or {}).items() if isinstance(s, str) and isinstance(u, str)}
        seated = {ent for table in _thing_settings_tables(layout).values() for ent in table}
        # A slug still holding another device's settings keeps that device's
        # identity until they have moved: relabelling it would hand them to the newcomer.
        fresh = {slug: uid for slug, uid in ids.items()
                 if uid and known.get(slug) != uid and not (slug in seated and slug in known)}
        # Matched by the identity each slug had when its settings were made (the
        # memory, before this cycle's update): a slug another device has since
        # taken still hands its settings to the device they belong to.
        by_uid: dict[str, list[str]] = {}
        for slug, uid in {**{s: u for s, u in ids.items() if u}, **known}.items():
            by_uid.setdefault(uid, []).append(slug)
        moves, taken = {}, set()
        for slug in sorted(tracked & set(ids)):
            if slug in seated or not ids.get(slug) or ids[slug] in shared:
                continue   # it has settings of its own, no identity, or one two slugs claim
            donors = sorted(s for s in by_uid.get(ids[slug], ()) if s != slug and s in seated and s not in taken
                            and (s not in tracked or (ids.get(s) and ids[s] != known.get(s))))
            if donors:
                moves[slug] = donors
                taken.update(donors)
        return fresh, moves

    # Cheap look first, so a cycle with nothing to do never takes the lock.
    layout = get_layout(hass)
    if not isinstance(layout, dict) or not any(plan(layout)):
        return
    async with LAYOUT_LOCK:
        layout = get_layout_for_edit(hass)
        if not isinstance(layout, dict):
            return
        # Planned again from the layout the lock protects: whatever was saved
        # while this waited (a name set by hand, a restore) is what it decides on.
        fresh, moves = plan(layout)
        if not fresh and not moves:
            return
        table = dict(layout.get("thing_ids") or {})
        table.update(fresh)
        # A slug whose old settings do move out now is the newcomer's from now on.
        table.update({d: ids[d] for donors in moves.values() for d in donors if d in tracked and ids.get(d)})
        layout["thing_ids"] = table
        for receiver, donors in moves.items():
            for settings in _thing_settings_tables(layout).values():
                for donor in donors:
                    if donor in settings:
                        settings[receiver] = settings.pop(donor)
            # The sighting and the learned scales are the same device's; the
            # newest sighting wins if more than one old name carried one. A
            # donor still tracked is another device's now: its live state is that one's.
            donors = [d for d in donors if d not in tracked]
            seen = max((_last_seen[d] for d in donors if d in _last_seen),
                       key=lambda s: s.get("updated") or 0, default=None)
            if seen is not None:
                _last_seen[receiver] = dict(seen)
            for donor in donors:
                for runtime in (_fingerprint_db.thing_gain, _range_scale, _minor_counts):
                    if donor in runtime and receiver not in runtime:
                        runtime[receiver] = runtime.pop(donor)
                _forget_thing_state(donor)
            _LOGGER.info("%s is a device Bermuda renamed (%s); its settings followed it across",
                         receiver, ", ".join(donors))
        await save_layout(hass, layout)
    if moves:
        # Its pins are the same device's too.
        renamed = {d: r for r, donors in moves.items() for d in donors}
        async with TRUTH_LOCK:
            store = await load_truth(hass)
            hit = [m for m in store.get("marks", []) if m.get("entity") in renamed]
            for m in hit:
                m["entity"] = renamed[m["entity"]]
            if hit:
                # shortcut: a failed write here leaves these pins on the old slug for good (the layout has already moved); add a retry if it is ever seen.
                await save_truth(hass, store)
                _set_truth_marks(store["marks"])


def _findmy_not_all_tracked(hass):
    """True while the sweep must hold: Bermuda only puts a FindMy accessory in
    its tracked set once it has heard it, so after a restart an AirTag that is
    away is configured but not tracked - and must not be taken for a ghost.
    Also true when Bermuda cannot say (no management API)."""
    accessories = bermuda_source.async_get_findmy_accessories(hass)
    devices = bermuda_source.async_get_tracked_devices(hass)
    if accessories is None or devices is None:
        return True
    have = {str(addr).lower() for addr in devices}
    return any(str(acc.get("address") or "").lower() not in have for acc in accessories)


async def forget_thing_settings(hass, ents):
    """Drop what Sextant keeps for things whose identity has gone: learned
    fingerprint gain, learned range scale and every thing_* layout entry. The
    one place that knows the list, for the Forget button (ws_thing_forget) and
    the orphan sweep alike. Returns the thing_* tables an entry was dropped from.
    """
    had = [t.pop(ent, None) for ent in ents for t in (_fingerprint_db.thing_gain, _range_scale)]
    for ent in ents:   # a new tag under the same name must not inherit a collar's motion slots
        for t in (_minor_counts, _last_moving, _shown_activity, _activity_at):
            t.pop(ent, None)
    if any(v is not None for v in had):
        # Saved now, not at the next periodic save: a reload before then would
        # read the old values back, and a thing re-added under the same name
        # must start from its seed, not from a ghost's learning.
        snap = _fp_gain_snapshot()
        _persist_fp_gains.saved = snap
        try:
            await save_fp_gains(hass, snap)
        except Exception as e:  # noqa: BLE001 - the in-memory forget still stands
            _LOGGER.debug("Fingerprint gains not saved after forgetting %s: %s", ", ".join(ents), e)
    dropped = []
    async with LAYOUT_LOCK:
        layout = get_layout_for_edit(hass)
        if isinstance(layout, dict):
            for ent in ents:
                for key, table in layout.items():
                    if key.startswith("thing_") and key != "thing_ids" and isinstance(table, dict) and ent in table:
                        del table[ent]
                        dropped.append(key)
            if dropped:
                await save_layout(hass, layout)
    return dropped


async def sweep_untracked_things(hass, tracked):
    """Forget things whose slug is outside Bermuda's tracked set, after a grace.

    The Live page lists every key of the layout's thing_classes, so a device
    whose slug changed lived on there as an "away" row for ever - pinned to
    its owner, invisible on the Things page (which lists what Bermuda tracks
    now) and survived by nothing but its settings. The sensors of such an
    orphan are already reconciled away (prune_sensors_for_untracked); this
    sweep finishes what the Forget button does by hand (ws_thing_forget):
    settings, remembered sighting, history and learned gain all go.

    ``tracked`` must be Bermuda's FULL tracked set plus Sextant's own robot
    things (the caller unions them, as for prune_sensors_for_untracked). An
    empty set sweeps nothing (a Bermuda reload reports nothing for a moment),
    nothing is swept while a configured FindMy accessory is still outside the
    set (_findmy_not_all_tracked), and each orphan is only forgotten once it has been outside the set for
    ORPHAN_GRACE_S without a break; the stamps live in hass.data, so a restart
    of Home Assistant restarts the grace, which errs towards keeping a ghost
    for another hour over losing a live thing's settings. Returns the things
    forgotten.
    """
    if not tracked:
        return []
    layout = get_layout(hass)
    # Every robot is Sextant's own thing, lined up with a floor yet or not.
    tracked = set(tracked) | {robot_thing(v) for v in _robots(layout)}
    candidates = {ent for ent in _last_seen if ent}
    if isinstance(layout, dict):
        candidates.update(ent for table in _thing_settings_tables(layout).values()
                          for ent in table if isinstance(ent, str))
    orphans = {ent for ent in candidates if ent not in tracked}
    dom = hass.data.setdefault(DOMAIN, {}) if isinstance(getattr(hass, "data", None), dict) else {}
    since = dict(dom.get("orphan_since") or {})
    for ent in set(since) - orphans:
        since.pop(ent, None)   # back in the set: a later departure starts a fresh grace
    now = time.time()
    for ent in sorted(orphans):
        since.setdefault(ent, now)
    dom["orphan_since"] = since
    due = sorted(ent for ent in orphans if now - since[ent] >= ORPHAN_GRACE_S)
    # The hold comes after the stamps: a thing back in the set during a hold
    # still gets its fresh grace.
    if not due or _findmy_not_all_tracked(hass):
        return []
    for ent in due:
        _forget_thing_state(ent)
    await forget_thing_settings(hass, due)
    try:
        hist = get_position_history(hass)
        async with _history_lock(hass):
            for ent in due:
                hist.forget(ent)
                await hass.async_add_executor_job(history_mod.drop_entity, history_dir(hass), ent)
    except Exception as e:  # noqa: BLE001 - the settings are the point; history is a bonus
        _LOGGER.debug("Position history not dropped after the orphan sweep: %s", e)
    from .sensor import remove_sensors_for_things  # noqa: PLC0415 - sensor imports this package

    try:
        remove_sensors_for_things(hass, due, reason="no longer tracked")
    except Exception as e:  # noqa: BLE001 - the reconcile usually did this already
        _LOGGER.debug("Sensors not removed after the orphan sweep: %s", e)
    try:
        await _save_runtime(hass)   # so a restart does not bring the sightings back
    except Exception as e:  # noqa: BLE001 - the in-memory forget still stands
        _LOGGER.debug("Runtime not saved after the orphan sweep: %s", e)
    _LOGGER.info("Forgot %d thing(s) Bermuda no longer tracks: %s", len(due), ", ".join(due))
    dom["orphan_since"] = {ent: stamp for ent, stamp in since.items() if ent not in set(due)}
    return due


# How often the state a restart would lose is written out. On a clean stop
# it is written again anyway; this is for the power cut that is not clean.
RUNTIME_SAVE_EVERY_S = 60.0
_runtime_saved_at = 0.0


async def update_apitricords(hass, new_data):
    """Update apitricords in hass.data"""
    global _runtime_saved_at
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["apitricords"] = new_data
    # Remember where each thing was last heard, so a thing that goes quiet
    # can still say where and when (see runtime.py).
    for row in new_data or []:
        if isinstance(row, dict) and row.get("ent") and isinstance(row.get("updated"), (int, float)):
            _last_seen[row["ent"]] = {
                "zone": row.get("zone"), "spot": row.get("sub_zone"), "floor": row.get("floor"),
                "updated": row["updated"], "cords": row.get("cords"),
            }
    now = time.time()
    if not _runtime_saved_at:
        # The first cycle after a start has one thing in it; there is nothing
        # worth writing yet, and a clean stop writes whatever is current.
        _runtime_saved_at = now
    elif now - _runtime_saved_at >= RUNTIME_SAVE_EVERY_S:
        _runtime_saved_at = now
        await _save_runtime(hass)


def _sensor_is_live(hass, entity_id):
    """Whether a cached Sextant sensor object is actually attached to HA.

    sensor.py creates the entity objects and caches them before
    async_add_entities runs. An entity the user has DISABLED in the registry
    is never added, so it stays in the cache with ``hass`` unset forever -
    writing state to it raises ("Attribute hass is None"), which the
    accuracy sensor did every self-test cycle.
    """
    sensors_cache = hass.data.get("sextant_sensors")
    if not sensors_cache:
        return False
    sensor = sensors_cache.get(entity_id)
    return sensor is not None and getattr(sensor, "hass", None) is not None


# last_heard moves every cycle a thing is heard. Written every time on all
# five of a thing's sensors, that was 97 % of Sextant's state changes and a
# fifth of the whole house's (7.3 a second of 36): a new State, Context and
# Event each, for a timestamp. And although it is left out of the recorded
# attributes, every write is still a recorder row - once a minute it was
# 189k rows a day, nine in ten identical to the one before.
#
# So it is carried by one sensor per thing, the location sensor (what the
# recipes read it from), and when it is ALL that changed the write waits
# until the last one is this old. Anything else - the state, the presence,
# any other attribute - is written at once, with the exact last_heard of that
# moment.
#
# The fit quality (FIT_ATTRIBUTES: rms, confidence, the nearest proxy) is the
# same kind of thing: a centimetre of BLE noise changes it every cycle. Put
# on the location sensors in 2026.10.20.6 it undid the saving - 33 sensors
# rewritten every cycle, 190k recorder rows a day - so it rides with
# last_heard: written at once when anything else changes, otherwise topped
# up with it every LAST_HEARD_WRITE_S.
LAST_HEARD_WRITE_S = 300.0
LAST_HEARD_SENSOR_SUFFIX = "_sextant_location"
NOISY_ATTRIBUTES = frozenset({"last_heard", *FIT_ATTRIBUTES})
_NOT_WRITTEN = object()


def _without_last_heard(attributes):
    if not isinstance(attributes, dict) or "last_heard" not in attributes:
        return attributes
    return {k: v for k, v in attributes.items() if k != "last_heard"}


def _steady(attributes):
    """The attributes without the ones that move every cycle; the same object
    when there are none to drop."""
    if not isinstance(attributes, dict) or NOISY_ATTRIBUTES.isdisjoint(attributes):
        return attributes
    return {k: v for k, v in attributes.items() if k not in NOISY_ATTRIBUTES}


def update_sextant_sensor_state(hass, entity_id, state, attributes=None, now=None):
    """Update state (and optional extra attributes) on a registered Sextant SensorEntity."""
    sensors_cache = hass.data.get("sextant_sensors")
    if not sensors_cache:
        return
    sensor = sensors_cache.get(entity_id)
    if sensor is None:
        return
    carries_last_heard = str(entity_id).endswith(LAST_HEARD_SENSOR_SUFFIX)
    if not carries_last_heard:
        # Only the location sensor says when the thing was last heard; on the
        # room, spot, floor and nearest-room sensors it only cost writes.
        attributes = _without_last_heard(attributes)
    sensor._updated = True
    if getattr(sensor, "hass", None) is None:
        # Not added to HA (disabled in the registry, or not yet added). The
        # value is kept on the object so it is current if the entity is
        # enabled later; there is just no state machine to write to yet.
        sensor._state = state
        if attributes is not None:
            sensor._attrs = attributes
        return
    now = time.time() if now is None else now
    attrs = attributes if attributes is not None else getattr(sensor, "_attrs", None)
    steady = _steady(attrs)
    noisy = steady is not attrs  # it carries last_heard or the fit quality
    written = getattr(sensor, "_written", _NOT_WRITTEN)
    if (written is not _NOT_WRITTEN and written[0] == state and written[1] == steady
            and (not noisy or 0 <= now - written[2] < LAST_HEARD_WRITE_S)):
        # Nothing to say: a sensor with nothing noisy is written only when
        # what it says changes; one carrying last_heard or the fit quality
        # tops them up once LAST_HEARD_WRITE_S has passed.
        # Only the noisy attributes moved, and they were written within
        # LAST_HEARD_WRITE_S. The entity keeps what was written: Home
        # Assistant polls a sensor every 30 s and writes whatever it holds,
        # so holding the newer timestamp here put the write straight back
        # (measured: one every ~30 s).
        return
    sensor._state = state
    if attributes is not None:
        sensor._attrs = attributes
    sensor._written = (state, steady, now)
    sensor.async_write_ha_state()

async def process_single_entity(hass, new_global_data, eids):
    """Process a single entity: first receivers, then trilateration"""
    await update_receiver_radii(hass, eids)  # Wait for the receivers to update
    await update_trilateration_and_zone(hass, new_global_data, eids["entity"])  # When it is complete → perform trilateration

def _thing_layout(layout):
    """One thing's working copy of the layout: only what a cycle writes to.

    Each thing gets its own copy because the cycle writes that thing's readings
    onto the receivers (``distance``, ``quality``, ``cords.r``). That is ALL it
    writes, so that is all that needs copying. This used to be a deepcopy of
    the whole layout per thing per cycle - rooms, spots, pins, bias-field grids,
    every thing's name and class - eighteen times over, in one synchronous
    block on the event loop, and it got heavier with every feature that stored
    something on a floor. Everything but the receivers is shared and must be
    treated as read-only here, as it already was.
    """
    out = dict(layout)
    floors = []
    for floor in layout.get("floor", []):
        own = dict(floor)
        own["receivers"] = [
            {**r, "cords": dict(r["cords"])} if isinstance(r.get("cords"), dict) else dict(r)
            for r in floor.get("receivers") or []
        ]
        floors.append(own)
    out["floor"] = floors
    return out


async def process_entities(hass, new_global_data):
    """Process every thing, one at a time, letting the event loop run in between.

    This used to gather all of them. Each thing's work up to its first real
    await - reading the receivers, building the solver jobs - is synchronous,
    and asyncio runs every ready task before it polls for I/O again, so a
    gather of eighteen things ran eighteen of those back to back: a 200-330 ms
    stall of the whole of Home Assistant, measured, on every cycle. Nothing
    was gained for it either - the solves go to the executor but the rest
    holds the GIL, so the things never really ran in parallel.

    One at a time, the longest the loop waits on Sextant is a single thing's
    chunk. The cycle takes a little longer end to end and has fifteen seconds
    to do it in.
    """
    for eids in new_global_data:
        ent = eids.get("entity")
        try:
            await process_single_entity(hass, new_global_data, eids)
            _thing_error_counts.pop(ent, None)
        except Exception:  # noqa: BLE001 - one thing's bad data must not stop the rest
            n = _thing_error_counts[ent] = _thing_error_counts.get(ent, 0) + 1
            # Named, not printed whole: eids["data"] is this thing's copy of
            # the layout, tens of KB, and bad data fails every 15 s cycle. The
            # first failure and every CYCLE_ERROR_REPEAT_EVERY-th after it.
            if n == 1 or n % CYCLE_ERROR_REPEAT_EVERY == 0:
                _LOGGER.exception("Positioning failed for %s (%d cycle%s in a row)", ent, n, "" if n == 1 else "s")
        await asyncio.sleep(0)  # a thing with nothing to solve never awaits: yield for it
    _update_people(hass)
    _maintain_dead_issues(hass)
    try:
        layout = get_layout(hass)
        # No layout to read the setting from is not "off": off deletes the files.
        await election_log.get(hass).flush(
            _tuning(layout, "election_log_hours") if isinstance(layout, dict) and layout else None)
    except Exception as e:  # noqa: BLE001 - a log must never stop the things'
        _LOGGER.debug("Election log not flushed: %s", e)
    try:
        await _robot_cycle(hass, get_layout(hass))
    except Exception as e:  # noqa: BLE001 - a vacuum must never stop the things'
        _LOGGER.debug("Robots not placed: %s", e)


# --- Robot vacuums (robots.py) ------------------------------------------------
#
# A robot is configured per vacuum entity in the layout's "robots" map:
# {"floor", "fit" (robots.fit, with the transform), "dock_map" (the dock in
# the robot's map, millimetres), "dock_plan" (where the user marked it)}. It
# is published as a thing of its own, vacuum.rocky -> "vacuum_rocky", with
# the same sensors and Live row as any other; its position is not solved but
# asked of the robot, and put through the fitted transform.

# The vacuum states in which a robot is somewhere other than its dock.
ROBOT_OUT_STATES = frozenset({"cleaning", "returning", "paused", "idle", "error"})
# vacuum entity -> {"inflight", "last_poll", "map" (x, y) mm, "at", "fails" (in a row),
# "reads_ok", "reads_failed" (since start), "last_error"}
_robot_state = {}


def _new_robot_state():
    return {"inflight": False, "last_poll": 0.0, "map": None, "at": None, "fails": 0,
            "reads_ok": 0, "reads_failed": 0, "last_error": None}


# --- mmWave radars (radars.py) ---------------------------------------------------
#
# A floor's "radars" are placed on the Edit page: {"radar_id", "device_id",
# "cords", "heading", "flip", "height_m", "room", "mount", "z_ref"}. On its
# own clock (_radar_loop, every mmwave_tick_s), Sextant reads every placed
# radar's targets, puts them on the plan, drops the ones in a no-go area,
# merges the ones two radars see of one person, follows them as tracks
# (radars.Tracker: smoothed, verified, held), and pairs them with the
# things whose Bluetooth fix (last cycle's "raw") is nearest. A paired
# thing is placed on its track; an unpaired track is someone Sextant has
# no device for. A room with a track in it is occupied (_publish_rooms).

RADAR_SPECS_TTL_S = 60.0
RADAR_IDLE_S = 5.0            # between looks for a placed radar when there is none
RADAR_FRESH_S = 30.0          # a thing's last fix older than this cannot claim a target
AUTO_PIN_STILL_S = 60.0       # both still this long before a pin is taken
AUTO_PIN_EVERY_S = 1800.0     # at most one automatic pin per thing per half hour
AUTO_PIN_MIN_GAP_M = 1.0      # nor one within a metre of that thing's last
AUTO_PIN_KEEP = 30            # automatic pins kept per thing, newest first
AUTO_PIN_SOURCE = "mmwave"
_radar_specs_cache = {"at": 0.0, "specs": {}}
# The last reading's tracks and claims: {"t", "targets": [...], "claims": {thing: track}}
_radar_frame = {"t": 0.0, "targets": [], "claims": {}}
_radar_tracker = radars_mod.Tracker()
_radar_pushed = None          # what the subscribers were last sent, to send only changes
# thing -> {"radar", "cords", "since"} while one target and that thing stay still
_radar_still = {}
_radar_last_pin = {}


def _radar_specs(hass, now=None):
    """Every device that reports mmWave target coordinates: {device_id: spec}.

    Found from the registries (no configuration): any device with
    target_N_x / target_N_y entities, cached for a minute.
    """
    now = time.time() if now is None else now
    if now - _radar_specs_cache["at"] < RADAR_SPECS_TTL_S and _radar_specs_cache["specs"]:
        return _radar_specs_cache["specs"]
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    by_device = {}
    for entry in ent_reg.entities.values():
        if entry.device_id and not entry.disabled_by:
            by_device.setdefault(entry.device_id, []).append(entry.entity_id)
    specs = {}
    for device_id, ids in by_device.items():
        spec = radars_mod.device_spec(ids)
        if spec is None:
            continue
        dev = dev_reg.async_get(device_id)
        spec["name"] = (dev.name_by_user or dev.name or device_id) if dev else device_id
        spec["model"] = dev.model if dev else None
        spec["area_id"] = dev.area_id if dev else None
        specs[device_id] = spec
    _radar_specs_cache.update(at=now, specs=specs)
    return specs


def _radar_claim(entity, floor_name, layout):
    """The target this thing claimed this cycle, if fusion is on and it is fresh."""
    if not _tuning(layout, "mmwave_fusion"):
        return None
    t = (_radar_frame.get("claims") or {}).get(entity)
    if not t or t.get("floor") != floor_name or time.time() - _radar_frame.get("t", 0) > RADAR_FRESH_S:
        return None
    return t


# What an mmWave target can be: a person or an animal - the radar sees bodies,
# not objects. So only a thing that goes with one can claim a target: a phone
# or a watch, a person, a pet (and an unclassified thing, which is usually a
# phone nobody classed). An AirPods case or a Tile on the office desk sits a
# metre from whoever is at the desk, and used to be the nearest fix to them:
# it would claim the person, be moved onto them, and could become a pin.
RADAR_CLAIM_CLASSES = frozenset({"", "phone", "watch", "person", "man", "woman", "child", "paw", "dog", "cat"})

# A sensor this close to a room (it is usually on the wall) is in that room;
# a target this far outside its room still counts, since the walls are drawn
# by hand and the radar's fixes jitter.
RADAR_ROOM_AUTO_M = 0.5
RADAR_ROOM_MARGIN_M = 0.3


def _radar_room(hass, layout, floor, radar):
    """The room a radar's targets are kept to: (name, polygon), or (None, None)
    for no limit.

    The radar's ``room`` is "*" for no limit, a room's name, or unset for the
    room the sensor is in. This radar model sees through drywall: without the
    limit, someone on the couch behind the office wall is a target too.
    """
    want = radar.get("room")
    if want == "*":
        return None, None
    if want == "auto":
        want = None
    scale = floor.get("scale")
    polys = [(name, poly) for name, poly, _b, no_go in _floor_zone_polygons(
        hass, [{"entity": "_radar", "data": layout}], "_radar", floor.get("name")) if not no_go]
    if want:
        for name, poly in polys:
            if name == want:
                return name, poly
    if not polys or not isinstance(scale, (int, float)) or scale <= 0:
        return None, None
    at = Point(float(radar["cords"]["x"]), float(radar["cords"]["y"]))
    dist, name, poly = min(((poly.distance(at), name, poly) for name, poly in polys), key=lambda t: t[0])
    return (name, poly) if dist <= RADAR_ROOM_AUTO_M * scale else (None, None)


def _radar_targets(hass, layout, floor, radar, spec):
    """One radar's targets on the plan, each marked ``outside`` when it is
    beyond the radar's room (see _radar_room)."""
    scale = floor["scale"]
    room, poly = _radar_room(hass, layout, floor, radar)
    margin = RADAR_ROOM_MARGIN_M * scale
    out = []
    for index, x, y, speed, z in radars_mod.read_targets(spec, hass.states.get):
        px, py = radars_mod.to_plan(radar, x, y, scale, z, three_d=bool(spec.get("has_z")))
        outside = poly is not None and poly.distance(Point(px, py)) > margin
        height = radars_mod.target_height_m(radar, z)
        out.append({"index": index, "cords": [round(px, 1), round(py, 1)], "x_m": round(x, 2), "y_m": round(y, 2),
                    "z_m": None if z is None else round(z, 2),
                    "height_m": None if height is None else round(height, 2), "posture": radars_mod.posture(height),
                    "speed": speed, "outside": outside, "limit": room})
    return out


def _radar_names(target):
    """Display names, with stable IDs for unnamed radar members."""
    members = target.get("radars") or [target.get("radar")]
    names = target.get("radar_names") or [target.get("radar_name")]
    return [str(name or (members[i] if i < len(members) else None) or "radar")
            for i, name in enumerate(names)]


def _merge_radar_targets(layout, targets):
    """One target per person: the targets two or more radars on a floor see
    within mmwave_merge_m of each other become one - unless the radars are
    kept to different rooms - at their mean, with every
    radar that saw it in ``radars`` (and ``radar_names``). Its speed is the
    fastest of theirs (still only if all agree), its height their mean."""
    radius_m = _tuning(layout, "mmwave_merge_m")
    out = []
    for floor in dict.fromkeys(t["floor"] for t in targets):
        scale = next((f.get("scale") for f in layout["floor"] if f.get("name") == floor), None) or 1.0
        mine = [(i, t["radar"], tuple(t["cords"]), t.get("limit")) for i, t in enumerate(targets) if t["floor"] == floor]
        for keys in radars_mod.merge(mine, radius_m * scale):
            group = [targets[i] for i in keys]
            first = group[0]
            speeds = [t["speed"] for t in group if t["speed"] is not None]
            heights = [t["height_m"] for t in group if t.get("height_m") is not None]
            height = round(sum(heights) / len(heights), 2) if heights else None
            out.append({**first,
                        "cords": [round(sum(t["cords"][0] for t in group) / len(group), 1),
                                  round(sum(t["cords"][1] for t in group) / len(group), 1)],
                        "speed": max(speeds) if speeds else None,
                        "height_m": height, "posture": radars_mod.posture(height),
                        "radars": [t["radar"] for t in group], "radar_names": [_radar_names(t)[0] for t in group]})
    return out


async def _radar_loop(hass):
    """Read the radars on their own clock, every mmwave_tick_s: a person
    crossing a room is a different thing to watch than a phone's Bluetooth
    fix, and the 15 s cycle would show every third step. Idles while no
    radar is placed."""
    while True:
        layout = get_layout(hass)
        tick = _tuning(layout, "mmwave_tick_s")
        try:
            placed = await _radar_cycle(hass, layout)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a radar must never stop the loop
            _LOGGER.debug("Radars not read: %s", e)
            placed = True
        await asyncio.sleep(tick if placed else max(tick, RADAR_IDLE_S))


def _radar_push(hass, tracks):
    """Send the subscribers the tracks alone, when they changed since the
    last send: the rows go with the cycle, and a walk is a dozen readings
    between cycles."""
    global _radar_pushed
    shape = tuple((t["id"], t["state"], t["cords"][0], t["cords"][1], t.get("thing"), t.get("room")) for t in tracks)
    if shape == _radar_pushed:
        return
    _radar_pushed = shape
    try:
        async_dispatcher_send(hass, SIGNAL_BPS_UPDATE, {"stamp": time.time(), "radar": True, "radar_targets": tracks})
    except Exception as e:  # noqa: BLE001 - the picture is never the point
        _LOGGER.debug("Radar tracks not pushed: %s", e)


# (floor, room) -> when the room's presence sensor last read on (radars.presence_rooms).
_room_presence_on = {}


async def _radar_cycle(hass, layout, now=None):
    """One reading: every placed radar's targets, followed as tracks and
    paired with things; the untracked count, the rooms and the subscribers
    told; automatic pins taken. True when a radar is placed."""
    global _radar_frame
    now = time.time() if now is None else now
    if not isinstance(layout, dict):
        return False
    placed = [(f, r) for f in layout.get("floor", []) for r in (f.get("radars") or [])
              if isinstance(r, dict) and r.get("device_id") and isinstance(r.get("cords"), dict)]
    if not placed:
        if _radar_frame["targets"] or _radar_tracker.tracks:
            _radar_frame = {"t": now, "targets": [], "claims": {}}
            _radar_tracker.clear()
            update_sextant_sensor_state(hass, UNTRACKED_ENTITY_ID, 0, {"rooms": [], "targets": []})
            hass.data["sextant_radar_rooms"] = {}
            _publish_rooms(hass)
            _radar_push(hass, [])
        return False
    specs = _radar_specs(hass, now)
    plan = [{"entity": "_radar", "data": layout}]
    targets = []
    # How many targets each radar sees - through the wall too, and before two
    # radars' views of one person become one: an automatic pin needs a
    # sensor that sees only them (a thing beside its owner on the other side
    # of the wall could otherwise claim the one inside).
    seen_by = {}
    for floor, radar in placed:
        scale = floor.get("scale")
        spec = specs.get(radar["device_id"])
        if spec is None or not isinstance(scale, (int, float)) or scale <= 0:
            continue
        zone_polys = _floor_zone_polygons(hass, plan, "_radar", floor.get("name"))
        for t in _radar_targets(hass, layout, floor, radar, spec):
            seen_by[radar.get("radar_id")] = seen_by.get(radar.get("radar_id"), 0) + 1
            if t["outside"]:
                continue                     # behind a wall: someone else's room
            if _point_in_no_go(t["cords"], zone_polys):
                continue                     # the stairwell, or the garden through the window
            targets.append({"floor": floor["name"], "radar": radar.get("radar_id"), "radar_name": spec.get("name") or radar["device_id"],
                            "index": t["index"], "cords": t["cords"], "speed": t["speed"],
                            "height_m": t["height_m"], "posture": t["posture"], "limit": t["limit"], "thing": None})
    targets = _merge_radar_targets(layout, targets)
    for t in targets:
        t["room"] = find_zone_for_point(hass, plan, "_radar", t["floor"], Point(*t["cords"]))
    # Follow them as tracks; a room's own Hold keeps a lost track longer.
    _radar_tracker.verify_s = _tuning(layout, "mmwave_verify_s")
    _radar_tracker.hold_s = _tuning(layout, "mmwave_hold_s")
    scales = {f.get("name"): f["scale"] for f in layout["floor"] if isinstance(f.get("scale"), (int, float)) and f["scale"] > 0}
    holds = {(f.get("name"), z.get("entity_id")): float(z["hold_s"]) for f in layout["floor"] for z in (f.get("zones") or [])
             if isinstance(z, dict) and not z.get("no_go") and isinstance(z.get("hold_s"), (int, float)) and z["hold_s"] >= 0}
    tracks = _radar_tracker.update(targets, now, scales, holds)
    # Pair per floor, against each thing's Bluetooth fix from the last cycle.
    rows = [r for r in apitricords if isinstance(r, dict) and now - (r.get("updated") or 0) <= RADAR_FRESH_S]
    radius_m = _tuning(layout, "mmwave_pair_m")
    for floor in {t["floor"] for t in tracks}:
        scale = scales.get(floor) or 1.0
        mine = [(i, tuple(t["cords"])) for i, t in enumerate(tracks) if t["floor"] == floor]
        things = [(r["ent"], tuple(r.get("raw") or r.get("cords"))) for r in rows
                  if r.get("floor") == floor and (r.get("raw") or r.get("cords"))
                  and (r.get("robot") or thing_class(layout, r["ent"]) in RADAR_CLAIM_CLASSES)]
        pairs, _free = radars_mod.pair(mine, things, radius_m * scale)
        for i, ent in pairs.items():
            tracks[i]["thing"] = ent
    robots = {r["ent"] for r in rows if r.get("robot")}
    claims = {t["thing"]: t for t in tracks if t["thing"] and t["thing"] not in robots}
    _radar_frame = {"t": now, "targets": tracks, "claims": claims}
    # Counted: the verified tracks, held ones included. A new one may yet be
    # a reflection, so it is drawn but not counted.
    counted = [t for t in tracks if t["state"] != "new"]
    untracked = [t for t in counted if not t["thing"]]
    update_sextant_sensor_state(hass, UNTRACKED_ENTITY_ID, len(untracked), {
        "rooms": sorted(set(t["room"] for t in untracked if t.get("room") and t["room"] != "unknown")),
        "targets": [{"room": t.get("room"), "floor": t["floor"], "radar": ", ".join(_radar_names(t)),
                     **({"posture": t["posture"]} if t.get("posture") else {}),
                     **({"held": True} if t["state"] == "held" else {})} for t in untracked],
    })
    by_room = {}
    if _tuning(layout, "mmwave_rooms"):
        for t in counted:
            if t.get("room") and t["room"] != "unknown":
                seen = by_room.setdefault((t["floor"], t["room"]), {"count": 0, "held": 0, "unknown": 0})
                seen["count"] += 1
                seen["held"] += t["state"] == "held"
                seen["unknown"] += not t["thing"]   # no phone, watch, pet tag or robot accounts for it
        # shortcut: read on the radar's clock, so a room's presence sensor counts only while some radar is placed; give it its own tick if one is wanted without.
        sensors = {(f.get("name"), z.get("entity_id")): getattr(hass.states.get(z["presence_entity"]), "state", None) == "on"
                   for f in layout["floor"] for z in (f.get("zones") or [])
                   if isinstance(z, dict) and not z.get("no_go") and isinstance(z.get("presence_entity"), str) and z["presence_entity"]}
        by_room = radars_mod.presence_rooms(by_room, sensors, _room_presence_on, now, holds, _radar_tracker.hold_s)
    hass.data["sextant_radar_rooms"] = by_room
    _publish_rooms(hass)       # every reading: a hold or "extended" runs out with nothing else changing
    _radar_push(hass, tracks)
    if _tuning(layout, "mmwave_auto_pins"):
        await _radar_auto_pins(hass, layout, tracks, rows, now, seen_by)
    return True


async def _radar_auto_pins(hass, layout, targets, rows, now, seen_by=None):
    """A location pin wherever a person is the only target of every radar
    that sees them, one thing has claimed them, and both have been still for
    AUTO_PIN_STILL_S. ``seen_by`` is each radar's target count, through the
    wall included and before merging (without it, the targets given count)."""
    if seen_by is None:
        seen_by = {}
        for t in targets:
            for r in t.get("radars") or [t["radar"]]:
                seen_by[r] = seen_by.get(r, 0) + 1
    still_speed = _tuning(layout, "stationary_speed")
    row_of = {r["ent"]: r for r in rows}
    seen = set()
    for t in targets:
        members = t.get("radars") or [t["radar"]]
        if any(seen_by.get(r, 0) != 1 for r in members) or not t["thing"] or row_of.get(t["thing"], {}).get("robot"):
            continue
        radar = tuple(sorted(str(r) for r in members))
        ent = t["thing"]
        row = row_of.get(ent) or {}
        scale = next((f.get("scale") for f in layout["floor"] if f.get("name") == t["floor"]), None) or 1.0
        still = (row.get("speed") is not None and row["speed"] < still_speed) and (t["speed"] is None or t["speed"] < 0.15)
        prev = _radar_still.get(ent)
        if not still:
            _radar_still.pop(ent, None)
            continue
        seen.add(ent)
        if not prev or prev["radar"] != radar or math.hypot(prev["cords"][0] - t["cords"][0], prev["cords"][1] - t["cords"][1]) > 0.5 * scale:
            _radar_still[ent] = {"radar": radar, "cords": t["cords"], "since": now}
            continue
        if now - prev["since"] < AUTO_PIN_STILL_S or now - _radar_last_pin.get(ent, 0.0) < AUTO_PIN_EVERY_S:
            continue
        if await _add_auto_pin(hass, ent, t, scale, now):
            _radar_last_pin[ent] = now
    for ent in [e for e in _radar_still if e not in seen]:
        _radar_still.pop(ent, None)


async def _add_auto_pin(hass, ent, target, scale, now):
    """Record an automatic location pin at a radar target. False when there
    are too few recent cycles to pin, or a recent pin is already that close."""
    samples = _truth_buffer.samples(ent, since=now - truth_mod.DEFAULT_WINDOW_SECS, floor=target["floor"])
    if len(samples) < truth_mod.MIN_SAMPLES:
        return False
    x, y = target["cords"]
    async with TRUTH_LOCK:  # the Tune page edits the same file
        store = await load_truth(hass)
        marks = store.setdefault("marks", [])
        mine = [m for m in marks if m.get("entity") == ent and str(m.get("source") or "").startswith(AUTO_PIN_SOURCE)]
        if any(m.get("floor") == target["floor"] and math.hypot(m["x"] - x, m["y"] - y) < AUTO_PIN_MIN_GAP_M * scale for m in mine[-5:]):
            return False
        mark = {"id": int(store.get("next_id") or 1), "entity": ent, "floor": target["floor"], "x": round(float(x), 2),
                "y": round(float(y), 2), "t": now, "samples": samples,
                "source": f"{AUTO_PIN_SOURCE}:{'+'.join(_radar_names(target))}"}
        store["next_id"] = mark["id"] + 1
        marks.append(mark)
        loose = [m for m in mine if not m.get("keep")]   # a pin kept fresh is the user's, not the cap's
        extra = len(loose) + 1 - AUTO_PIN_KEEP
        if extra > 0:
            drop = {id(m) for m in loose[:extra]}
            store["marks"] = [m for m in marks if id(m) not in drop]
        await save_truth(hass, store)
        _set_truth_marks(store["marks"])
    _LOGGER.info("mmWave pin for %s on %s at (%.0f, %.0f) from %s", ent, target["floor"], x, y,
                 ", ".join(_radar_names(target)))
    return True


def robot_thing(vacuum_entity_id):
    """The thing a robot is published as: vacuum.rocky -> vacuum_rocky."""
    return str(vacuum_entity_id).replace(".", "_")


def _robots(layout):
    robots = layout.get("robots") if isinstance(layout, dict) else None
    return robots if isinstance(robots, dict) else {}


def robot_things(layout):
    """The things of every robot that has been lined up with a floor."""
    return [robot_thing(v) for v, cfg in _robots(layout).items()
            if isinstance(cfg, dict) and (cfg.get("fit") or {}).get("transform") and cfg.get("floor")]


async def _robot_cycle(hass, layout):
    """Place every lined-up robot: at its dock while docked, else where it last
    said it was, asking again every robot_poll_secs (in the background, so a
    slow map fetch never holds up the cycle)."""
    if not isinstance(layout, dict):
        return
    now = time.time()
    for vac, cfg in _robots(layout).items():
        if not isinstance(cfg, dict) or not (cfg.get("fit") or {}).get("transform") or not cfg.get("floor"):
            continue
        st = hass.states.get(vac)
        state = st.state if st is not None else None
        rs = _robot_state.setdefault(vac, _new_robot_state())
        if state == "docked" and cfg.get("dock_map"):
            await _publish_robot(hass, layout, vac, cfg, cfg["dock_map"], now, state)
            continue
        if state not in ROBOT_OUT_STATES:
            continue  # unavailable or unknown: publish nothing, and it goes quiet
        if not rs["inflight"] and now - rs["last_poll"] >= _tuning(layout, "robot_poll_secs"):
            rs["inflight"], rs["last_poll"] = True, now
            hass.async_create_background_task(_robot_poll(hass, vac), f"sextant robot poll {vac}")
        if rs["map"] is not None and rs["at"] is not None:
            await _publish_robot(hass, layout, vac, cfg, rs["map"], rs["at"], state)


async def _robot_poll(hass, vac):
    """Ask one robot where it is (the Roborock integration's
    get_vacuum_current_position) and remember the answer."""
    rs = _robot_state.setdefault(vac, _new_robot_state())
    try:
        resp = await hass.services.async_call(
            "roborock", "get_vacuum_current_position", {"entity_id": vac},
            blocking=True, return_response=True,
        )
        pos = (resp or {}).get(vac) if isinstance(resp, dict) else None
        if isinstance(pos, dict) and isinstance(pos.get("x"), (int, float)) and isinstance(pos.get("y"), (int, float)):
            rs["map"], rs["at"], rs["fails"] = (float(pos["x"]), float(pos["y"])), time.time(), 0
            rs["reads_ok"] = rs.get("reads_ok", 0) + 1
        else:
            rs["reads_failed"] = rs.get("reads_failed", 0) + 1
            rs["last_error"] = "no position in the answer"
    except Exception as e:  # noqa: BLE001 - a failed map fetch keeps the last position
        rs["fails"] = rs.get("fails", 0) + 1
        rs["reads_failed"] = rs.get("reads_failed", 0) + 1
        rs["last_error"] = str(e)[:200]
        if rs["fails"] in (1, 10) or rs["fails"] % 100 == 0:
            _LOGGER.info("Robot %s: position not read (%d in a row): %s", vac, rs["fails"], e)
    finally:
        rs["inflight"] = False


async def _publish_robot(hass, layout, vac, cfg, map_xy, at, state):
    """A robot's map position on the plan, published like any placed thing."""
    global apitricords
    thing = robot_thing(vac)
    floor = cfg["floor"]
    scale = next((f.get("scale") for f in layout.get("floor", []) if f.get("name") == floor), None)
    x, y = robots_mod.apply(cfg["fit"]["transform"], map_xy)
    data = [{"entity": thing, "data": layout}]
    point = Point(float(x), float(y))
    zone_polys = _floor_zone_polygons(hass, data, thing, floor)
    previous = next((r.get("zone") for r in apitricords if r.get("ent") == thing), None)
    snapped = snap_point_into_zones(
        zone_polys, point, prefer=previous,
        prefer_margin_px=NO_GO_SNAP_STICK_M * (scale if isinstance(scale, (int, float)) and scale > 0 else 0.0),
    )
    if snapped is not None:
        point = snapped
    zone = find_zone_for_point(hass, data, thing, floor, point)
    nearest = find_nearest_zone(hass, data, thing, floor, point)
    sub_zone, parent_zone = find_sub_zone_for_point(hass, data, thing, floor, point)
    cords = [float(point.x), float(point.y)]
    row = {
        "ent": thing, "cords": cords, "zone": zone, "zone_raw": zone, "zone_locked": False,
        "since": None, "spot_since": None, "sub_zone": sub_zone, "sub_zones": None, "anchor": None,
        "speed": None, "floor": floor, "radii": [], "floors": {floor: 1.0}, "floor_cands": {},
        "raw": [round(float(x), 2), round(float(y), 2)], "rms_m": (cfg.get("fit") or {}).get("rms_m"),
        "conf": 1.0, "estimator": "robot", "fp": None, "updated": float(at),
        # Which vacuum this is, and what it is doing: the Live page offers
        # "mark the dock" on a robot instead of "it's actually here".
        "robot": vac, "robot_state": state,
    }
    apitricords = update_or_add_entry(apitricords, row)
    await update_apitricords(hass, apitricords)
    from .sensor import ensure_sensors_for_things  # noqa: PLC0415 - sensor.py imports this package
    ensure_sensors_for_things(hass, [thing])
    if isinstance(scale, (int, float)) and scale > 0:
        try:
            get_position_history(hass).record(thing, float(at), cords[0] / scale, cords[1] / scale, floor, scale, zone, sub_zone)
        except Exception as e:  # noqa: BLE001 - history must never break placing
            _LOGGER.debug("Position history record failed for %s: %s", thing, e)
    here = _presence_attrs(float(at), time.time(), layout)
    _presence_published[thing] = here["presence"]
    loc_state, loc_attrs = _location_state(zone, sub_zone, parent_zone, floor, layout)
    update_sextant_sensor_state(hass, f"sensor.{thing}_sextant_room", zone, {"area_id": room_area(layout, floor, zone)[0], **here})
    update_sextant_sensor_state(hass, f"sensor.{thing}_sextant_nearest_room", nearest, dict(here))
    update_sextant_sensor_state(hass, f"sensor.{thing}_sextant_floor", floor, dict(here))
    update_sextant_sensor_state(hass, f"sensor.{thing}_sextant_spot", sub_zone, {"room": parent_zone, **here})
    update_sextant_sensor_state(hass, f"sensor.{thing}_sextant_location", loc_state, {**loc_attrs, **here, "vacuum_state": state})


# thing -> {"floor", "x", "y", "since", "away"}: where an owned thing has
# stayed (within persons.STAY_RADIUS_M) and since when, for persons.pick.
_arrivals = {}
# Where each thing was last heard, kept across restarts: {ent: last dict}.
# The Live page reads it to say "away since 5:32 PM" for a thing nothing is
# hearing, which the sensors cannot answer after a restart.
_last_seen = {}
_restored_at = 0.0   # when the saved sightings came back (0: none restored)
RESTORE_GRACE_S = 300   # after a restart a sighting from just before it counts as fresh this long
RESTORE_LOOKBACK_S = 600   # ...if it was heard within this long before the restart


def _graced(updated, now):
    """A sighting from just before a restart, read as heard just now for a few minutes
    (candidates only: presence stays honest, so a GPS departure still wins):
    the proxies need that long to hear the thing again and, until they do, the
    saved place is the best there is."""
    if (_restored_at and isinstance(updated, (int, float)) and updated < _restored_at
            and now - _restored_at <= RESTORE_GRACE_S and _restored_at - updated <= RESTORE_LOOKBACK_S):
        return now
    return updated
# ent -> the presence last written to its sensors ("here", "quiet", "away"),
# so a transition is written once, not every cycle (see _publish_presence).
_presence_published = {}
# person -> (thing, considered) that last placed them, held through a quiet spell.
_person_last = {}
# person -> the last_heard a location request was sent for (persons.should_ask_gps).
_gps_asked = {}
# tracker -> (its place, when that fix was made, the fix) (persons.usable_gps). Not kept over a
# restart; it holds one entry for each tracker listed since the start.
_gps_fixes = {}
# Each person's visit (persons.visit): {person: {"arrived", "departed"}}; saved with the runtime.
_person_visits = {}
# person -> when Wi-Fi first read them home in an unbroken run (persons.wifi_gate);
# person -> the key of the last row written to the person log (person_log.row).
_wifi_since = {}
_person_log_key = {}
# The visits the events were last told from (persons.visit_events), and when
# telling starts: a restart's first minutes, with GPS and Wi-Fi not loaded yet,
# can read someone away who never moved, and that must not run a routine.
_event_visits = None
# person -> (room, floor) while in a real room, now and as the events last saw it.
_person_places = {}
# person -> the night's time in each room (persons.sleep_tally), kept over a restart.
_person_sleep = {}
_event_places = {}
_place_pending = {}
_events_from = 0.0
EVENTS_SETTLE_S = 300.0
# What Wi-Fi association has taught (wifi.py): access-point footprints and
# tracker-to-person scores; saved with the runtime. _wifi_now is this cycle's
# view: {"candidates", "aps": {mac: {"name", "floor", "room", "area_id", "floor_id"}},
# "assigned": {person: {"entity", "how", "confidence"}}, "people": {person: wifi dict}}.
_wifi_store = wifi_mod.new_store()
# The Wi-Fi signal map (heat.py): samples pooled per metre cell, saved on its own.
_wifi_heat = heat_mod.new_store()
_wifi_heat_saved_at = 0.0
_wifi_heat_tick = 0.0
_wifi_now = {}


def _presence_of(updated, now, layout):
    """here / quiet / away from how long since the thing was heard, on the same
    two thresholds the Live page uses: quiet past stale_after_secs, away past
    away_after_secs (or never heard). An automation can read home/away off it
    and fall back to GPS when it says away."""
    if not isinstance(updated, (int, float)):
        return "away"
    age = max(0.0, now - updated)
    if age <= _tuning(layout, "stale_after_secs"):
        return "here"
    if age <= _tuning(layout, "away_after_secs"):
        return "quiet"
    return "away"


def _presence_attrs(updated, now, layout):
    """The two presence attributes every per-thing sensor carries."""
    iso = None
    if isinstance(updated, (int, float)) and updated > 0:
        iso = datetime.fromtimestamp(updated, timezone.utc).isoformat(timespec="seconds")
    return {"presence": _presence_of(updated, now, layout), "last_heard": iso}


def _heard_now(hass, readings, entity_ids):
    """Things with a live, fresh distance this cycle, by the solver's own
    staleness rule: a frozen value must not keep a departed phone "here"."""
    if readings is None:  # entity mode: a distance sensor with a value
        return {e.split("_distance_to_")[0].replace("sensor.", "") for e in entity_ids or []
                if (st := hass.states.get(e)) is not None and st.state not in ("unknown", "unavailable", "")}
    layout = get_layout(hass) or {}
    max_age, factor = _reading_max_age(layout), _tuning(layout, "stale_interval_factor")
    heard = set()
    for (prefix, _scanner), r in readings.items():
        if not isinstance(r, dict) or r.get("distance") is None:
            continue
        age, limit = r.get("age"), _stale_limit(r, max_age, factor)
        if not (limit and isinstance(age, (int, float)) and age > limit):
            heard.add(prefix)
    return heard


def _update_people(hass):
    """Person sensors, rooms and the things' quiet/away presence. Also run on a
    cycle with too few readings to solve: that is the house everyone has left,
    and nothing else would ever tell their sensors they went."""
    try:
        _update_person_sensors(hass)
    except Exception as e:  # noqa: BLE001 - a person's sensor must never stop the things'
        _LOGGER.warning("Person locations not updated: %s", e)
    _maintain_rooms(hass)
    try:
        layout = get_layout(hass)
        _publish_presence(hass, layout if isinstance(layout, dict) else {})
    except Exception as e:  # noqa: BLE001 - an attribute must never stop the things'
        _LOGGER.debug("Presence not published: %s", e)


def _publish_presence(hass, layout):
    """Write a presence transition (here -> quiet -> away) to the sensors of a
    thing the cycle did not hear. A thing that is heard gets its presence with
    its position; one that has gone quiet is not processed at all, so nothing
    else would ever tell its sensors."""
    now = time.time()
    # Every thing that has sensors, not only the remembered sightings: a
    # thing not heard since the sightings were first kept has none, and would
    # otherwise never be told it is away.
    suffix = "_sextant_location"
    with_sensors = {e[len("sensor."):-len(suffix)] for e in (hass.data.get("sextant_sensors") or {}) if e.endswith(suffix)}
    for ent in with_sensors | set(_last_seen):
        seen = _last_seen.get(ent)
        seen = seen if isinstance(seen, dict) else {}
        presence = _presence_of(seen.get("updated"), now, layout)
        # "here" is normally written with the position; a thing heard but not
        # located (too few proxies for a fix) never gets that write, so it is
        # covered here too. The published gate keeps it to one write.
        if _presence_published.get(ent) == presence:
            continue
        attrs = _presence_attrs(seen.get("updated"), now, layout)
        for suffix in THING_SENSOR_SUFFIXES:
            # A stay-lifted figure is a fit's, and presence moved on without one.
            _patch_sensor_attrs(hass, f"sensor.{ent}{suffix}", attrs, drop=("settled_conf",))
        _presence_published[ent] = presence


THING_SENSOR_SUFFIXES = ("_sextant_room", "_sextant_floor", "_sextant_nearest_room", "_sextant_spot", "_sextant_location")


def _patch_sensor_attrs(hass, entity_id, attrs, drop=()):
    """Change some attributes of a registered Sextant sensor, keeping the rest (minus ``drop``)."""
    sensor = (hass.data.get("sextant_sensors") or {}).get(entity_id)
    if sensor is None:
        return
    update_sextant_sensor_state(hass, entity_id, sensor._state, {k: v for k, v in {**(sensor._attrs or {}), **attrs}.items() if k not in drop})


# A thing is called dead - a repair, not a badge on a card nobody opened - in
# two cases. Its battery sensor reads this low (the Live page's
# BATTERY_CRITICAL) and it has gone away. Or its own home tracker
# (thing_home_entity: a car's or a phone's GPS) has said home for as long as
# it has been away to Sextant. Or it is always home (persons.always_home: a
# pet's tag by default) and has not been heard for a day. Silence alone says
# nothing for the rest: a phone, a car or a suitcase is away for days.
DEAD_AFTER_S = 86400.0
DEAD_BATTERY_PCT = 10.0
DEAD_ISSUE_PREFIX = "dead_thing_"


def _dead_things(hass, layout, now):
    """{thing: the repair's placeholders} for every thing that looks dead, on
    the same last-heard clock the presence uses (_last_seen). A thing never
    heard, or forgotten, has no sighting and is never dead."""
    from .ws import _thing_names  # noqa: PLC0415 - ws imports this module

    batteries = layout.get("thing_battery_entity") or {}
    classes = layout.get("thing_classes") or {}
    homes = layout.get("thing_home_entity") or {}
    dead = {}
    for ent, seen in _last_seen.items():
        updated = seen.get("updated") if isinstance(seen, dict) else None
        if not isinstance(updated, (int, float)) or _presence_of(updated, now, layout) != "away":
            continue
        level = None
        # The Battery sensor set for it, else the one Sextant reads from its adverts.
        for bid in (batteries.get(ent), f"sensor.{ent}_sextant_battery"):
            try:
                level = float(hass.states.get(bid).state)
                break
            except (AttributeError, TypeError, ValueError):  # no sensor, or nothing to say
                continue
        age = now - updated
        flat = level is not None and level <= DEAD_BATTERY_PCT
        # Home for as long as away_after_secs, not just now: a phone back from
        # a trip is home by GPS a minute before the first proxy hears it.
        tracker = hass.states.get(homes[ent]) if ent in homes else None
        try:
            home = tracker.state == "home" and now - tracker.last_changed.timestamp() >= _tuning(layout, "away_after_secs")
        except AttributeError:  # no such entity, or no time on it
            home = False
        if not flat and not home and not (age >= DEAD_AFTER_S and persons_mod.always_home(layout, ent, classes.get(ent))):
            # A sensor that cannot be read (Home Assistant starting, its
            # integration down) is no news: None keeps a repair already raised.
            if (ent in batteries and level is None) or (ent in homes and getattr(tracker, "state", None) in (None, "unknown", "unavailable")):
                dead[ent] = None
            continue
        where = ", ".join(str(seen[k]) for k in ("zone", "floor") if seen.get(k) and seen[k] != "unknown")
        dead[ent] = {
            "name": _thing_names(hass, [ent], layout).get(ent) or ent,
            "age": _ago(age),
            "where": where or "an unknown room",
            "battery": "" if level is None else f" Its battery last read {level:.0f}%.",
            "home": f" {tracker.attributes.get('friendly_name') or homes[ent]} says it is home." if home else "",
        }
    return dead


_dead_issues_from = 0.0


def _maintain_dead_issues(hass):
    """The dead-thing repairs after a cycle - or after one with nothing to
    solve, which is exactly what the house looks like once its last tag has
    died. Never lets a repair stop the things."""
    # The last-heard times restored at start are as old as the restart was
    # long: nothing is judged until the proxies have had time to report.
    global _dead_issues_from
    _dead_issues_from = _dead_issues_from or time.time() + EVENTS_SETTLE_S
    if time.time() < _dead_issues_from:
        return
    try:
        layout = get_layout(hass)
        _update_dead_issues(hass, layout if isinstance(layout, dict) else {})
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Dead-thing repairs not updated: %s", e)
    try:
        _update_sensor_issues(hass, layout if isinstance(layout, dict) else {})
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Room sensor repairs not updated: %s", e)


def _update_dead_issues(hass, layout):
    """One repair per dead thing, under a stable id; gone again as soon as the
    thing is heard or forgotten."""
    dead = _dead_things(hass, layout, time.time())
    for ent, placeholders in dead.items():
        if placeholders is None:  # unsure: neither raised nor cleared
            continue
        ir.async_create_issue(
            hass, DOMAIN, DEAD_ISSUE_PREFIX + ent, is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key="dead_thing", translation_placeholders=placeholders,
        )
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(DEAD_ISSUE_PREFIX) and issue_id[len(DEAD_ISSUE_PREFIX):] not in dead:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


SENSOR_ISSUE_PREFIX = "room_sensor_"
_sensor_bad_since: dict = {}   # entity id -> when it was first seen missing or unavailable
_sensor_on_since: dict = {}    # binary sensor -> when it turned on; both are kept over a restart
_SENSOR_TEXT = {"missing": "does not exist in Home Assistant", "gone": "has been unavailable for {age}",
                "stuck": "has read on for {age}, which keeps the room occupied"}


def _update_sensor_issues(hass, layout):
    """One repair per broken room sensor, under a stable id; gone as soon as it reads normally or leaves the room."""
    found = rooms_mod.sensor_problems(hass.data.get("sextant_room_keys") or [], hass.states.get, time.time(),
                                      _tuning(layout, "sensor_stuck_secs"), _tuning(layout, "sensor_gone_secs"), _sensor_bad_since, _sensor_on_since)
    for ent, p in found.items():
        ir.async_create_issue(
            hass, DOMAIN, SENSOR_ISSUE_PREFIX + ent.replace(".", "__"), is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key="room_sensor",
            translation_placeholders={"name": ent, "where": ", ".join(p["rooms"]), "problem": _SENSOR_TEXT[p["kind"]].format(age=_ago(p["age"]))},
        )
    live = {SENSOR_ISSUE_PREFIX + e.replace(".", "__") for e in found}
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(SENSOR_ISSUE_PREFIX) and issue_id not in live:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def _restore_runtime(hass):
    """Carry the last cycle's state over a restart (see runtime.py)."""
    # The restore has to happen before the first cycle, which puts it ahead of
    # the setup step that fills the layout cache - so it loads the layout
    # itself rather than reading an empty one. Its own window
    # (restore_state_secs) is a tuning key IN that layout: read too early, a
    # window Alex had set to twenty minutes was silently the five-minute
    # default, and a reboot that took five minutes ten seconds resumed nothing.
    layout = get_layout(hass)
    if not isinstance(layout, dict):
        layout = await load_layout(hass)
    if not isinstance(layout, dict):
        layout = {}
    try:
        data = await load_runtime(hass)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Saved runtime state not loaded: %s", e)
        return
    back = runtime_mod.restore(data, time.time(), _tuning(layout, "restore_state_secs"))
    _last_seen.update(back["last"])
    _sensor_bad_since.update(back["sensors"]["bad"])
    _sensor_on_since.update({e: [t, None] for e, t in back["sensors"]["on"].items()})
    global _restored_at
    _restored_at = time.time() if back["last"] else 0.0
    _seed_last_seen_from_history(hass)
    now = time.time()
    for entity, kf in back["kf"].items():
        # Stamped now, velocity dropped: the saved ts is the downtime old, and
        # _kalman_update resets anything past KF_MAX_GAP_S - any restart
        # longer than half a minute threw the restored filter straight away.
        x = np.array(kf["x"], dtype=float)
        x[2:] = 0.0
        _kf_position_state[entity] = {
            "x": x, "P": np.array(kf["P"], dtype=float),
            "ts": now, "floor": kf["floor"],
        }
    for entity, state in back["zone"].items():
        # Filled out against the live shape: a key the snapshot predates (or
        # never carried) has to read as "no value", not raise mid-election.
        _zone_state[entity] = {**_new_zone_state(state.get("floor"), now), **state}
    for entity, state in back["spot"].items():
        # The election stores its answer as a tuple; JSON made it a list.
        value = state.get("value")
        if isinstance(value, list) and len(value) == 2:
            state = {**state, "value": tuple(value)}
        # And so is the pending challenger's, inside (candidate, ts): left a
        # list it never equals the tuple candidate, so the dwell restarted.
        pending = state.get("pending")
        if (isinstance(pending, list) and len(pending) == 2
                and isinstance(pending[0], list) and len(pending[0]) == 2):
            state = {**state, "pending": (tuple(pending[0]), pending[1])}
        _subzone_state[entity] = {**_new_subzone_state(state.get("floor"), state.get("zone"), now), **state}
    _arrivals.update(back["arrivals"])
    # Near-field anchors: without them every anchored thing drops from 0.9 confidence until it has dwelt again.
    _anchor_state.update(back.get("anchors") or {})
    _person_visits.update(back.get("visits") or {})
    _person_sleep.update(back.get("sleep") or {})
    _gps_asked.update(back.get("asked") or {})
    _last_charging.update(back.get("charging") or {})
    for ent, counts in (back.get("collars") or {}).items():
        _minor_counts[ent] = collections.Counter(counts)   # the saved counts are the whole truth: a second restore must not add them again
    if back.get("wifi"):
        _wifi_store.update(back["wifi"])
    # The floor election, and with it the fact that this thing's floor is not
    # NEW. A cycle that finds no incumbent floor for a thing treats the one it
    # elects as a change, and a floor change clears the Kalman filter and the
    # room and spot elections - which is exactly what used to happen to every
    # restored thing on the first cycle after a restart, a second after the
    # restore had put it all back.
    _restore_floor_elections(back["floors"], gap=back["age"] or 0.0)
    if back["age"] is None:
        _LOGGER.info("No saved state to resume from; starting cold")
    elif back["kf"] or back["zone"]:
        _LOGGER.info("Resumed %d things after %.0f s down", len(back["zone"] or back["kf"]), back["age"])
    else:
        # A warning, not an info: state was thrown away, and the line says by
        # how much the window was missed - which is the one thing you want to
        # know when every thing comes back reading "here for 0 minutes".
        _LOGGER.warning(
            "Down for %.0f s, past the %.0f s restore window (restore_state_secs): "
            "elections start cold, keeping %d last sightings",
            back["age"], _tuning(layout, "restore_state_secs"), len(back["last"]),
        )


def _thing_floors():
    """``update_trilateration_and_zone.last_floor``, which the cycle creates lazily.

    The restore runs before the first cycle, so it has to be ready to make it.
    """
    if not hasattr(update_trilateration_and_zone, "last_floor"):
        update_trilateration_and_zone.last_floor = {}
    return update_trilateration_and_zone.last_floor


def _restore_floor_elections(saved, gap=0.0):
    """Put back each thing's elected floor, its tenure, its probabilities and any
    challenger's clock, moved on by ``gap`` (the downtime): nothing was heard then,
    so it must not count as a lead held."""
    last_floor = _thing_floors()
    for entity, state in (saved or {}).items():
        if not isinstance(state, dict):
            continue
        name, since, probs = state.get("name"), state.get("since"), state.get("probs")
        if isinstance(name, str):
            last_floor[entity] = name
        if isinstance(since, (int, float)):
            _floor_since[entity] = float(since)
        if isinstance(probs, dict):
            kept = {f: float(p) for f, p in probs.items() if isinstance(p, (int, float))}
            if kept:
                _floor_probability[entity] = kept
        # The challenger's clock: without it a code reload restarted every floor change in progress.
        ch = state.get("challenge")
        if isinstance(ch, dict) and isinstance(ch.get("floor"), str) and isinstance(ch.get("led"), (int, float)):
            _floor_challenge[entity] = {"floor": ch["floor"], "led": float(ch["led"]) + gap,
                                        **({"since": float(ch["since"]) + gap} if isinstance(ch.get("since"), (int, float)) else {})}


def _floor_elections():
    """Each thing's elected floor, when it was elected, its smoothed
    probabilities and any challenger's clock: {ent: {"name", "since", "probs",
    "challenge"}}, for the snapshot."""
    last_floor = _thing_floors()
    return {
        entity: {"name": last_floor.get(entity), "since": _floor_since.get(entity),
                 "probs": _floor_probability.get(entity), "challenge": _floor_challenge.get(entity)}
        for entity in set(last_floor) | set(_floor_since) | set(_floor_probability)
    }


def _rows_with_last_seen(rows, last_seen):
    """The published rows, plus a row for every thing that has gone quiet but
    whose last sighting is still remembered - the snapshot builds its record
    of last sightings from these."""
    live = {r.get("ent") for r in rows}
    return rows + [
        {"ent": ent, "zone": v.get("zone"), "sub_zone": v.get("spot"), "floor": v.get("floor"),
         "updated": v.get("updated"), "cords": v.get("cords")}
        for ent, v in last_seen.items() if ent not in live and isinstance(v, dict)
    ]


def _seed_last_seen_from_history(hass):
    """Give a last sighting to anything the position history has seen and
    _last_seen has not: the history outlives any restart, so its last point is
    a real sighting, with the room and floor it was in.

    Called from the runtime restore AND again once the history has loaded. The
    restore runs first, ahead of the setup step that reads the history off
    disk, so on a real restart the history it asked was still empty and this
    fallback never once did anything - the same ordering trap as the restore
    window reading an unloaded layout.
    """
    try:
        hist = get_position_history(hass)
        for entity in hist.entities():
            if entity in _last_seen:
                continue
            span = hist.retained(entity)
            if not (span and isinstance(span.get("to"), (int, float))):
                continue
            seen = {"zone": None, "spot": None, "floor": None, "updated": span["to"], "cords": None}
            try:
                q = hist.query(entity, span["to"] - 1, span["to"] + 1, 4)
                if q.get("t"):
                    i = len(q["t"]) - 1
                    fi, zi, si = q["f"][i], q["z"][i], q["sp"][i]
                    seen["floor"] = q["floors"][fi] if isinstance(fi, int) and fi < len(q["floors"]) else None
                    seen["zone"] = (q["zones"][zi] or None) if isinstance(zi, int) and zi < len(q["zones"]) else None
                    seen["spot"] = (q["spots"][si] or None) if isinstance(si, int) and si < len(q["spots"]) else None
            except Exception:  # noqa: BLE001 - the time alone is still worth having
                pass
            _last_seen[entity] = seen
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("No history to date the last sighting from: %s", e)


async def _save_runtime(hass, final=False):
    """Write the state a restart would otherwise lose. The Wi-Fi signal map
    goes too, every ten minutes and on the way down (``final``): it is big
    next to the rest and changes slowly."""
    global _wifi_heat_saved_at
    now = time.time()
    if final or now - _wifi_heat_saved_at >= WIFI_HEAT_SAVE_EVERY_S:
        try:
            await save_habits(hass, _habits)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("Could not save the room habits: %s", e)
    if final or now - _wifi_heat_saved_at >= WIFI_HEAT_SAVE_EVERY_S:
        _wifi_heat_saved_at = now
        try:
            await save_wifi_heat(hass, _wifi_heat)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("Could not save the Wi-Fi signal map: %s", e)
    try:
        rows = [r for r in (hass.data.get(DOMAIN, {}).get("apitricords") or []) if isinstance(r, dict)]
        # A thing that has gone quiet is pruned out of the rows, but where it
        # was last heard is precisely what has to survive a restart - that is
        # the whole of "away since". Built from the rows alone, a stale thing's
        # sighting lasted one restart at most: Socks, silent since 5:42 AM on
        # a dying tag, was gone entirely after the 15:34 restart.
        rows = _rows_with_last_seen(rows, _last_seen)
        data = runtime_mod.snapshot(time.time(), kf=_kf_position_state, zones=_zone_state,
                                    spots=_subzone_state, arrivals=_arrivals, rows=rows, visits=_person_visits, sleep=_person_sleep, asked=_gps_asked, wifi=_wifi_store, charging=_last_charging, anchors=_anchor_state, collars=_minor_counts,
                                    floors=_floor_elections(), sensors={"bad": _sensor_bad_since, "on": {e: v[0] for e, v in _sensor_on_since.items()}})
        await save_runtime(hass, data)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Could not save the runtime state: %s", e)


def _history_arrival(hass, ent, floor, x, y, now):
    """When the position history says this thing came to stay within a couple
    of metres of (x, y), or None when it has nothing to say (yet).

    Reads the full-resolution track, newest first, through a view that makes
    each point only when it is reached: settled_since stops at the start of
    the stay, usually a few points back, and the decimated query could move a
    dropout mark onto a later point and stretch a restart's silence."""
    try:
        points = get_position_history(hass).recent_points(ent, now - 86400)
        if points is None:
            return None
        return persons_mod.settled_since(points, (floor, x, y))
    except Exception:  # noqa: BLE001 - no history is not an error
        return None


# How long after first seeing a thing the history is asked again when it had
# no answer: it is loaded from disk a little after the first cycle of a start.
ARRIVAL_RETRY_SECS = 600.0


_last_charging: dict = {}   # ent -> when its on-charger sensor last began to say charging
_watch_worn: dict = {}      # watch ent -> [worn, since, partial, restored] (watch_adverts.since)
_charging_asked: set = set()   # (thing, sensor) pairs whose charge sensor's history has been asked (once a run)
CHARGE_LOOKBACK_S = 3 * 86400.0


def _ask_last_charge(hass, ent, sensor, now):
    """A charge that finished before this run began (a restart, an upgrade) left no
    record, and a watch full on its puck then won over the phone its owner carries.
    Ask the recorder once for the sensor's last charging state."""
    if (ent, sensor) in _charging_asked:
        return
    _charging_asked.add((ent, sensor))

    async def ask():
        try:
            from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415
            start = datetime.fromtimestamp(now - CHARGE_LOOKBACK_S, timezone.utc)
            found = await get_instance(hass).async_add_executor_job(
                lambda: history.state_changes_during_period(
                    hass, start, None, sensor, no_attributes=True, include_start_time_state=False))
            began = persons_mod.last_charge_began(found.get(sensor))
            same = (get_layout(hass) or {}).get("thing_charging_entity", {}).get(ent) == sensor   # not re-pointed meanwhile
            if began is not None and same and _last_charging.get(ent) is None:   # a charge seen live meanwhile wins
                _last_charging[ent] = began
        except Exception as e:  # noqa: BLE001 - no recorder: the hold starts with the next charge
            _LOGGER.debug("Charge history for %s not read: %s", sensor, e)
            if "recorder" in hass.config.components:
                _charging_asked.discard((ent, sensor))   # the recorder was not ready: ask again next cycle
    hass.async_create_task(ask())


def _arrived_at(hass, layout, ent, row, now):
    """When this thing arrived within a couple of metres of where it is now.

    The position history decides, whenever a thing is first seen or has
    moved: it outlives restarts and passes over short absences, so neither a
    restart nor the wrong-floor fix that often follows one makes a thing that
    has sat on a nightstand all night look freshly arrived. Between moves the
    answer is kept. A history with nothing to say yet (it loads a little
    after the first cycle) is asked again rather than taken as "just now".
    """
    floor, cords = row.get("floor"), row.get("cords")
    scale = next((f.get("scale") for f in layout.get("floor") or [] if f.get("name") == floor), None)
    if not floor or not cords or not scale:
        return now
    x, y = float(cords[0]) / float(scale), float(cords[1]) / float(scale)
    st = _arrivals.get(ent)
    if st is not None and st["floor"] == floor and math.hypot(x - st["x"], y - st["y"]) <= persons_mod.STAY_RADIUS_M:
        st["away_since"] = None
        if st["provisional"] and now - st["first_seen"] <= ARRIVAL_RETRY_SECS:
            found = _history_arrival(hass, ent, floor, x, y, now)
            if found is not None:
                # Answered: take it if earlier, and stop asking either way (a
                # 24 h history query per owned thing per cycle otherwise).
                st["since"], st["provisional"] = min(found, st["since"]), False
        return st["since"]
    fallback = now
    if st is not None:
        # Elsewhere: a move only once it has lasted (a stray fix is not one).
        st["away_since"] = st.get("away_since") or now
        if now - st["away_since"] < persons_mod.MOVE_CONFIRM_SECS:
            return st["since"]
        fallback = st["away_since"]
    found = _history_arrival(hass, ent, floor, x, y, now)
    _arrivals[ent] = {"floor": floor, "x": x, "y": y, "since": found if found is not None else fallback,
                      "provisional": found is None, "first_seen": now, "away_since": None}
    return _arrivals[ent]["since"]


def _unifi_access_points(hass):
    """Every access point the UniFi Network integration's controller knows
    (wifi.access_points), for the Edit page to place: all of them, not only
    the ones some client is on now. None while no UniFi hub is set up (no
    integration, or Home Assistant still starting): the list is not known,
    which is not the same as a controller that lists none."""
    registry = {}
    try:
        from homeassistant.helpers import device_registry as dr  # noqa: PLC0415
        for device in _iter_registry_devices(dr.async_get(hass)):
            if not str(getattr(device, "manufacturer", "") or "").startswith("Ubiquiti"):
                continue
            for kind, value in getattr(device, "connections", None) or ():
                mac = wifi_mod.norm_mac(value) if kind == "mac" else None
                if mac:
                    registry[mac] = {"name": getattr(device, "name_by_user", None) or getattr(device, "name", None),
                                     "area_id": getattr(device, "area_id", None)}
    except Exception:  # noqa: BLE001 - no registry: the controller's names stand
        registry = {}
    raws, loaded = [], False
    for entry in hass.config_entries.async_entries("unifi"):
        devices = getattr(getattr(getattr(entry, "runtime_data", None), "api", None), "devices", None)
        try:
            raws.extend(getattr(d, "raw", None) for d in devices.values())
        except Exception:  # noqa: BLE001 - an entry not set up (yet): nothing from it
            continue
        loaded = True
    return wifi_mod.access_points(raws, registry) if loaded else None


_wifi_ap_cache = {"key": None, "at": 0.0, "out": None}
# A device moved to another HA area changes neither the layout version nor
# the registry size, so a cached answer is also dropped after this long.
WIFI_AP_CACHE_S = 60.0


def _wifi_access_points(hass, layout, macs):
    """_wifi_access_points_uncached, remembered while nothing it reads moved:
    the layout version, the wanted MACs and the device-registry size (plus a
    short age bound for an area edit). Callers get their own copy."""
    wanted = frozenset({wifi_mod._mac_key(m) for m in macs if m} - {None})
    if not wanted:
        return {}
    try:
        from homeassistant.helpers import device_registry as dr  # noqa: PLC0415
        reg_size = len(dr.async_get(hass).devices)
    except Exception:  # noqa: BLE001 - tests without registries
        reg_size = None
    try:
        version = get_layout_version(hass)
    except Exception:  # noqa: BLE001 - no layout bucket: do not cache
        version = None
    now = time.monotonic()
    key = (version, wanted, reg_size)
    cache = _wifi_ap_cache
    if version is not None and cache["key"] == key and 0 <= now - cache["at"] < WIFI_AP_CACHE_S:
        return {m: dict(v) for m, v in cache["out"].items()}
    out = _wifi_access_points_uncached(hass, layout, macs)
    cache.update(key=key, at=now, out={m: dict(v) for m, v in out.items()} if version is not None else None)
    return out


def _wifi_access_points_uncached(hass, layout, macs):
    """{ap mac: {"name", "floor", "room", "area_id", "floor_id", "placed"}} for
    the access points in ``macs`` (the ones some client is on).

    One placed on the plan (the Edit page's Wi-Fi tool) is on that floor, in
    the room it was placed in. Otherwise it is placed by the HA area its
    device is in: the Sextant room linked to that area when there is one,
    else the Sextant floor linked to the area's HA floor."""
    out = {}
    wanted = {wifi_mod._mac_key(m) for m in macs if m} - {None}
    if not wanted:
        return out
    placed = {m: p for m, p in wifi_mod.placed_access_points(layout).items() if m in wanted}
    rooms = _selftest_rooms(layout) if placed else {}
    names = {}
    for floor in layout.get("floor") or []:
        for ap in floor.get("access_points") or [] if isinstance(floor, dict) else []:
            mac = wifi_mod.norm_mac(ap.get("mac")) if isinstance(ap, dict) else None
            if mac and mac in placed and ap.get("name"):
                names.setdefault(mac, str(ap["name"]))

    def where(mac, info):
        p = placed.get(mac)
        if p is None:
            return {**info, "placed": False}
        return {**info, "floor": p["floor"], "room": _room_at(rooms.get(p["floor"]), p["x"], p["y"]), "placed": True}

    try:
        from homeassistant.helpers import area_registry as ar, device_registry as dr  # noqa: PLC0415
        dev_reg, area_reg = dr.async_get(hass), ar.async_get(hass)
    except Exception:  # noqa: BLE001 - tests without registries: only the plan places them
        dev_reg = area_reg = None
    if dev_reg is not None:
        rooms_by_area, floors_by_id = {}, {}
        for floor in layout.get("floor") or []:
            if isinstance(floor.get("floor_id"), str):
                floors_by_id[floor["floor_id"]] = floor["name"]
            for z in floor.get("zones") or []:
                if isinstance(z.get("area_id"), str) and z["area_id"] and not z.get("no_go"):
                    rooms_by_area.setdefault(z["area_id"], (floor["name"], z["entity_id"]))
        for device in _iter_registry_devices(dev_reg):
            found = [k for k in (wifi_mod._mac_key(c[1]) for c in (getattr(device, "connections", None) or ()) if c[0] == "mac") if k in wanted]
            if not found:
                continue
            area_id = getattr(device, "area_id", None)
            floor_name, room = rooms_by_area.get(area_id, (None, None))
            area = area_reg.async_get_area(area_id) if area_id else None
            floor_id = getattr(area, "floor_id", None)
            if floor_name is None and floor_id:
                floor_name = floors_by_id.get(floor_id)
            info = {"name": getattr(device, "name_by_user", None) or getattr(device, "name", None), "floor": floor_name, "room": room,
                    "area_id": area_id, "floor_id": floor_id}
            for mac in found:
                out[mac] = where(mac, info)
    for mac in placed:
        if mac not in out:
            out[mac] = where(mac, {"name": names.get(mac), "floor": None, "room": None, "area_id": None, "floor_id": None})
    return out


WIFI_HEAT_SAVE_EVERY_S = 600.0
# How fresh a thing's BLE fix must be to place its Wi-Fi reading, and the
# controller's reading itself; and how often the map is sampled at all.
WIFI_HEAT_FIX_S = 15.0
WIFI_HEAT_SEEN_S = 120.0
WIFI_HEAT_EVERY_S = 10.0


def _unifi_clients(hass):
    """{mac: raw} for every wireless client the UniFi controller has, or None
    while no UniFi hub is set up. All of them, whatever Home Assistant tracks:
    the signal map needs the proxies, which are not tracked."""
    out, loaded = {}, False
    for entry in hass.config_entries.async_entries("unifi"):
        clients = getattr(getattr(getattr(entry, "runtime_data", None), "api", None), "clients", None)
        try:
            raws = [getattr(c, "raw", None) for c in clients.values()]
        except Exception:  # noqa: BLE001 - an entry not set up (yet)
            continue
        loaded = True
        for raw in raws:
            if isinstance(raw, dict) and not raw.get("is_wired"):
                mac = wifi_mod.norm_mac(raw.get("mac"))
                if mac:
                    out[mac] = raw
    return out if loaded else None


def _wifi_reading(raw, now):
    """(access point, dBm, band) from a client's raw record when it is a
    current association, else None. The band is None when the record does
    not say (heat.band_of)."""
    if not isinstance(raw, dict):
        return None
    ap, signal, seen = wifi_mod.norm_mac(raw.get("ap_mac")), raw.get("signal"), raw.get("last_seen")
    if ap is None or not isinstance(signal, (int, float)) or isinstance(signal, bool) or not math.isfinite(signal):
        return None
    if isinstance(seen, (int, float)) and not isinstance(seen, bool) and now - seen > WIFI_HEAT_SEEN_S:
        return None
    return ap, float(signal), heat_mod.band_of(raw.get("radio"), raw.get("channel"))


def _wifi_heat_cycle(hass, layout, view, by_person, rows, classes, now):
    """Samples for the Wi-Fi signal map (heat.py): every placed proxy on the
    Wi-Fi, where it is (the reference), and each person's phone and watch
    where its BLE fix puts it this cycle."""
    global _wifi_heat_tick
    if 0 <= now - _wifi_heat_tick < WIFI_HEAT_EVERY_S:
        return
    _wifi_heat_tick = now
    clients = _unifi_clients(hass)
    if not clients:
        return
    floors = {f.get("name"): f for f in layout.get("floor") or [] if isinstance(f, dict) and f.get("name")}
    macs = set(clients)
    for name, floor in floors.items():
        scale = floor.get("scale")
        for rc in floor.get("receivers") or []:
            cords = rc.get("cords") if isinstance(rc, dict) else None
            mac = heat_mod.wifi_mac_for_proxy(rc.get("address"), macs) if isinstance(cords, dict) else None
            if mac is None or not heat_mod.due(_wifi_heat, mac, now):
                continue
            got = _wifi_reading(clients[mac], now)
            if got:
                heat_mod.add(_wifi_heat, name, cords.get("x"), cords.get("y"), scale, got[0], got[1], mac, now, reference=True, band=got[2])
    for person, things in by_person.items():
        for a in (view.get("assigned") or {}).get(person) or []:
            c = (view.get("candidates") or {}).get(a.get("entity")) or {}
            mac = c.get("mac")
            if not c.get("home") or not mac or mac not in clients or not heat_mod.due(_wifi_heat, mac, now):
                continue
            # Which of their things it is: a tracker called a watch is the
            # watch, anything else the phone. Only when exactly one such
            # thing has a fix this cycle - two phones, and the reading could
            # belong to either spot.
            kind = "watch" if "watch" in f"{c.get('name')} {a.get('entity')}".lower() else "phone"
            mine = [e for e in things if classes.get(e) == kind and isinstance((rows.get(e) or {}).get("updated"), (int, float))
                    and 0 <= now - rows[e]["updated"] <= WIFI_HEAT_FIX_S]
            if len(mine) != 1:
                continue
            row = rows[mine[0]]
            floor, cords = floors.get(row.get("floor")), row.get("cords")
            got = _wifi_reading(clients[mac], now)
            if floor and got and isinstance(cords, (list, tuple)) and len(cords) >= 2:
                heat_mod.add(_wifi_heat, row["floor"], cords[0], cords[1], floor.get("scale"), got[0], got[1], mac, now, band=got[2])


def wifi_heat_report(hass, layout, floor=None, band=None):
    """The signal map for the page: the cells of ``floor`` (none without
    one), every floor's rooms weakest first, and the access points' names."""
    rooms_by_floor = _selftest_rooms(layout)
    out = {"cell_m": heat_mod.CELL_M, "cells": [], "rooms": [], "aps": {}, "bias": {},
           "band": band, "bands": heat_mod.bands_present(_wifi_heat)}
    for a in _unifi_access_points(hass) or []:
        out["aps"][a["mac"]] = a["name"]
    for f in layout.get("floor") or []:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        cells = heat_mod.view(_wifi_heat, f["name"], f.get("scale"), band=band)
        if f["name"] == floor:
            out["cells"] = cells
        for r in heat_mod.rooms(cells, lambda x, y, fl=f["name"]: _room_at(rooms_by_floor.get(fl), x, y)):
            out["rooms"].append({"floor": f["name"], **r})
    out["rooms"].sort(key=lambda r: r["dbm"])
    # Offsets by whose device it is ("Sam's Watch"): the trackers' own
    # names are "iPhone" and "Watch" three times over.
    owner = {a.get("entity"): person for person, picks in (_wifi_now.get("assigned") or {}).items() for a in picks or []}
    names = {}
    for entity, c in (_wifi_now.get("candidates") or {}).items():
        if not c.get("mac"):
            continue
        person = owner.get(entity)
        st = hass.states.get(person) if person and getattr(hass, "states", None) is not None else None
        who = str((getattr(st, "attributes", None) or {}).get("friendly_name") or "").split(" ")[0]
        names[c["mac"]] = f"{who}'s {c.get('name')}" if who else c.get("name")
    bias = {}
    for key, v in (_wifi_heat.get("bias") or {}).items():
        mac, band = heat_mod.split_row(key)
        if mac in names:
            bias[f"{names[mac]}{f' {band} GHz' if band else ''}"] = round(v, 1)
    out["bias"] = bias
    out["samples"] = int(sum(row[0] for cell in (_wifi_heat.get("cells") or {}).values() for row in cell["aps"].values()))
    return out


# The fitted field (field.py) is cached: a fit every page load is waste, the
# samples change slowly. Refitted after this long, or when the plan changes.
WIFI_FIELD_EVERY_S = 300.0
_wifi_field_cache = {"at": 0.0, "key": None, "model": None}


def wifi_field_squares(layout):
    """Every floor's measured squares as field.fit_bands takes them: (floor,
    centre x px, centre y px, access point, mean dBm, samples, band or None),
    one per access point and band. Built on the event loop, where the store
    is written; the fit then runs in the executor."""
    out = []
    for f in layout.get("floor") or []:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        for c in heat_mod.view(_wifi_heat, f["name"], f.get("scale")):
            half = c["size"] / 2.0
            for key, (dbm, n) in c["rows"].items():
                ap, band = heat_mod.split_row(key)
                out.append((f["name"], c["x"] + half, c["y"] + half, ap, dbm, n, band))
    return out


def wifi_field(layout, floor, squares, now=None, band=None):
    """{"grid": field.grid_bands for ``floor`` (one band, or all), "models":
    {band: the fit}} - in the executor. The fits are reused for
    WIFI_FIELD_EVERY_S unless the plan changed."""
    from . import field as field_mod  # noqa: PLC0415 - numpy, and only when the field is asked for

    now = time.time() if now is None else now
    key = json.dumps([[f.get("name"), f.get("scale"), f.get("elevation"), f.get("level"), f.get("pins"),
                       f.get("access_points"), f.get("zones")] for f in layout.get("floor") or [] if isinstance(f, dict)],
                     sort_keys=True, default=str)
    cache = _wifi_field_cache
    if cache["key"] != key or not 0 <= now - cache["at"] < WIFI_FIELD_EVERY_S:
        cache.update(at=now, key=key, model=field_mod.fit_bands(layout, squares))
    models = cache["model"] or {}
    return {"grid": field_mod.grid_bands(layout, models, floor, squares, band) if models and floor else None, "models": models}


def _wifi_cycle(hass, layout, by_person):
    """This cycle's Wi-Fi view (see _wifi_now): the client trackers, the
    access points, and which tracker is whose - the People card's table
    first, Sextant's own suggestion where it has none."""
    states = [(st.entity_id, st.state, st.attributes) for st in hass.states.async_all("device_tracker")]
    # The access points are whatever some client is on, plus any router
    # tracker that is a Ubiquiti device itself (UniFi tracks its own access
    # points and switches as clients of nothing): neither is a phone.
    known = _wifi_store.setdefault("clients", {})
    infra = set()
    try:
        from homeassistant.helpers import device_registry as dr, entity_registry as er  # noqa: PLC0415
        ent_reg, dev_reg = er.async_get(hass), dr.async_get(hass)
        # The registry says which router trackers are clients before any has
        # shown an access point: a UniFi tracker whose device is not a
        # Ubiquiti device is a client; one whose device is, is the network.
        for entity_id, _state, attrs in states:
            if attrs.get("source_type") != wifi_mod.ROUTER:
                continue
            entry = ent_reg.async_get(entity_id)
            device = dev_reg.async_get(entry.device_id) if entry and entry.device_id else None
            if entry is None or entry.platform != "unifi" or device is None:
                continue
            mac = wifi_mod._mac_key(attrs.get("mac"))
            if str(getattr(device, "manufacturer", "") or "").startswith("Ubiquiti"):
                if mac:
                    infra.add(mac)
            else:
                known.setdefault(entity_id, {"mac": mac})
    except Exception:  # noqa: BLE001 - no registries: the referenced access points still rule themselves out
        pass
    first = wifi_mod.candidates(states, known=known)
    infra |= {c["ap"] for c in first.values() if c.get("ap")}
    aps = _wifi_access_points(hass, layout, infra)
    # The second pass candidates(states, infra, known) is the first minus the
    # trackers whose MAC is an access point: those share a MAC, so the
    # duplicate-merge inside candidates() never mixes them with the others.
    ap_keys = {wifi_mod._mac_key(m) for m in infra if m} - {None}
    cands = {e: c for e, c in first.items() if not (c["mac"] and c["mac"] in ap_keys)}
    wifi_mod.prune_matches(_wifi_store, time.time())
    _wifi_store["names"] = {e: c["name"] for e, c in cands.items()}
    # A pet is a person to Home Assistant but carries no phone: never a Wi-Fi owner.
    classes = layout.get("thing_classes") or {}
    people = [p for p, things in by_person.items() if not (things and all(classes.get(t) in rooms_mod.PET_CLASSES for t in things))]
    names = {p: (getattr(hass.states.get(p), "attributes", {}) or {}).get("friendly_name") or p.split(".", 1)[1] for p in people}
    manual = layout.get("person_wifi") if isinstance(layout.get("person_wifi"), dict) else {}
    # Several trackers per person (a phone and a watch): the table holds lists.
    assigned = {}
    for person, entities in manual.items():
        for e in (entities if isinstance(entities, list) else [entities]):
            if isinstance(e, str) and e:
                assigned.setdefault(person, []).append({"entity": e, "how": "manual", "confidence": 1.0})
    taken = {a["entity"] for lst in assigned.values() for a in lst}
    for tracker in cands:
        if tracker in taken:
            continue
        person, conf, why = wifi_mod.suggest(_wifi_store, tracker, names)
        if person is not None:
            assigned.setdefault(person, []).append({"entity": tracker, "how": why, "confidence": conf})
    return {"candidates": cands, "aps": aps, "assigned": assigned, "names": names, "people": set(people)}


def _wifi_for(person, view, skip=()):
    """The person's Wi-Fi word this cycle: {"entity", "home", "ap", "ap_name",
    "floor", "room", "area_id", "floor_id", "odds"} from the first of their
    trackers that is home (a phone before a watch is just list order), or None."""
    for a in (view.get("assigned") or {}).get(person) or []:
        c = (view.get("candidates") or {}).get(a["entity"])
        if not c or not c["home"] or a["entity"] in skip:
            continue
        ap = c.get("ap")
        info = (view.get("aps") or {}).get(ap) or {}
        floor, room = wifi_mod.best_place(_wifi_store, ap, (info.get("floor"), info.get("room")))
        return {"entity": a["entity"], "home": True, "ap": ap, "ap_name": info.get("name"), "floor": floor, "room": room,
                "area_id": info.get("area_id") if room == info.get("room") else None,
                "floor_id": info.get("floor_id") if floor == info.get("floor") else None,
                "odds": wifi_mod.floor_odds(_wifi_store, ap, info.get("floor"))}
    return None


def _carried(hass, layout, entity):
    """Whether a thing may be on its owner now: not charging, and not a watch off a wrist
    (either sits where it was put)."""
    charger = (layout.get("thing_charging_entity") or {}).get(entity)
    st = hass.states.get(charger) if isinstance(charger, str) else None
    if st is not None and persons_mod.charging_now(st.state):
        return False
    if (layout.get("thing_classes") or {}).get(entity) == "watch":
        from . import watch_adverts  # noqa: PLC0415
        if watch_adverts.worn_now(hass, entity, _tuning(layout, "stale_after_secs")) is False:
            return False
    return True


def _habit_floor_factors(hass, layout, entity, floors):
    """{floor: multiplier} from where this thing usually is at this hour (habits.floor_factors),
    or {} when off for its class or unlearned, and when the habit is not where the thing
    is now: it is charging, or it is a watch off a wrist, so it sits where it was put."""
    weight = habits_mod.gain_for(layout, entity, _tuning(layout, "habit_floor_weight"),
                                 table_key="class_habit_floor_weight", top=1.0, pets_off=False)
    now = time.time()
    if weight <= 0 or habits_mod.paused(layout, entity, now) or not _carried(hass, layout, entity):
        return {}
    return habits_mod.floor_factors(_habits, entity, floors, now, weight, _local_tz,
                                    min_share=_tuning(layout, "habit_floor_min_share"))


def _usual_attrs(layout, entity, now):
    """usual_* attributes for a thing's floor, room and spot sensors: where it usually is at
    this hour (habits.usual). Nothing while its slot has too little history or a pause runs."""
    if habits_mod.paused(layout, entity, now):
        return {}, {}, {}
    floors = [f.get("name") for f in (layout.get("floor") or []) if isinstance(f, dict) and isinstance(f.get("name"), str)]
    u = habits_mod.usual(_habits, entity, now, floors, _local_tz)
    floor = {"usual_floor": u["floor"][0], "usual_share": u["floor"][1]} if "floor" in u else {}
    room = {"usual_floor": u["room"][0], "usual_room": u["room"][1], "usual_share": u["room"][2]} if "room" in u else {}
    spot = ({"usual_floor": u["spot"][0], "usual_room": u["spot"][1], "usual_spot": u["spot"][2], "usual_share": u["spot"][3]}
            if "spot" in u else {})
    return floor, room, spot


def _wifi_floor_factor(entity, layout, floor_name):
    """The Wi-Fi hint's multiplier on one floor's election score for one thing:
    the access point the owner's phone or watch is joined to, through its
    footprint, for the owner's phones and watches only (wifi_floor_weight)."""
    weight = _tuning(layout, "wifi_floor_weight")
    if weight <= 0 or not _wifi_now:
        return 1.0
    owner = (layout.get("thing_owners") or {}).get(entity)
    cls = (layout.get("thing_classes") or {}).get(entity)
    if not owner or cls not in ("phone", "watch"):
        return 1.0
    wifi = (_wifi_now.get("by_person") or {}).get(owner)
    if not wifi or not wifi.get("odds"):
        return 1.0
    # A watch keeps the access point it joined, however far away: Michelle's
    # stayed on the garage one with her upstairs. Only a phone's says the floor.
    names = {e: c.get("name") for e, c in (_wifi_now.get("candidates") or {}).items()}
    if wifi_mod.is_watch(wifi.get("entity"), names.get(wifi.get("entity"))):
        # The first home tracker was a watch: a phone further down the list still counts.
        watches = {a["entity"] for a in (_wifi_now.get("assigned") or {}).get(owner) or []
                   if wifi_mod.is_watch(a["entity"], names.get(a["entity"]))}
        wifi = _wifi_for(owner, _wifi_now, skip=watches)
        if not wifi or not wifi.get("odds"):
            return 1.0
    return wifi_mod.floor_factor(wifi["odds"], floor_name, weight)


def _ask_phones_for_location(hass, layout, person):
    """Fire a request_location_update push at each of the person's companion-app
    phones. False when none was sent (no phone, or its notify service is not
    up yet), so the caller asks again next cycle."""
    ent_reg = er.async_get(hass)
    sent = False
    for eid in persons_mod.gps_sources(layout, person):
        try:
            entry = ent_reg.async_get(eid)
            if not entry or entry.platform != "mobile_app" or not entry.config_entry_id:
                continue
            cfg = hass.config_entries.async_get_entry(entry.config_entry_id)
            name = "mobile_app_" + slugify(str((cfg.data if cfg else {}).get("device_name") or ""))
            if hass.services.has_service("notify", name):
                hass.async_create_task(hass.services.async_call(
                    "notify", name, {"message": "request_location_update"}, blocking=False))
                sent = True
        except Exception:
            _LOGGER.debug("location request for %s failed", eid, exc_info=True)
    return sent


def _phone_ssids(hass, layout, person):
    """[(network, when it changed)] from the Wi-Fi network sensor of each of the person's
    companion-app phones (their GPS sources; iOS *_ssid, Android *_wifi_connection), for
    persons.ssid_left. None found, or the registry not up: [], which says nothing."""
    out = []
    try:
        ent_reg = er.async_get(hass)
        for eid in persons_mod.gps_sources(layout, person):
            entry = ent_reg.async_get(eid)
            if not entry or entry.platform != "mobile_app" or not entry.device_id:
                continue
            for e in er.async_entries_for_device(ent_reg, entry.device_id):
                if e.domain == "sensor" and e.entity_id.endswith(("_ssid", "_wifi_connection")):
                    st = hass.states.get(e.entity_id)
                    if st is not None:
                        out.append((st.state, st.last_changed.timestamp()))
    except Exception:  # noqa: BLE001 - a phone's network is a help, never a stop
        _LOGGER.debug("Phone networks for %s not read", person, exc_info=True)
    return out


# Outside door contacts (persons.exit_doors), when each was last seen open, and
# person -> the last sighting they went out after (so a later opening of the
# door does not bring them back in).
# shortcut: not saved, so someone who goes quiet just before a restart is held in the room, not Outside; save with _save_runtime if that shows up.
_exit_doors, _exit_door_opened, _exit_out = frozenset(), {}, {}


def note_exit_door(entity_id, state):
    """An outside door's new state, from the state listener (sensor.py): an
    opening is shorter than a cycle, so the cycle alone would miss it."""
    if entity_id in _exit_doors and state is not None and rooms_mod.door_closed(state.state) is False:
        _exit_door_opened[entity_id] = time.time()


def _update_person_sensors(hass):
    """Each owner's location from the thing that speaks for them (persons.py)."""
    layout = get_layout(hass)
    by_person = persons_mod.owners(layout)
    from . import sensor as sensor_mod  # noqa: PLC0415 - the platform imports this module

    # Someone who no longer owns anything loses their sensors; only looked at
    # when the set of owners changes, so steady state costs a comparison.
    owning = frozenset(by_person)
    if hass.data.get("sextant_person_owners") != owning:
        sensor_mod.prune_person_sensors(hass, owning)
        try:
            from . import device_tracker as tracker_mod  # noqa: PLC0415
            tracker_mod.prune_person_trackers(hass, owning)
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("Person trackers not pruned: %s", e)
        hass.data["sextant_person_owners"] = owning
    for ent in [e for e in _arrivals if not any(e in things for things in by_person.values())]:
        del _arrivals[ent]
    for person in [p for p in _person_visits if p not in by_person]:
        del _person_visits[person]
    for person in [p for p in _person_sleep if p not in by_person]:
        del _person_sleep[person]
    for person in [p for p in _person_log_key if p not in by_person]:
        _person_log_key.pop(person, None)
        _wifi_since.pop(person, None)
    log_rows = []
    if not by_person:
        return
    classes = layout.get("thing_classes") or {}
    pets = persons_mod.pet_persons(by_person, classes)
    sensor_mod.ensure_person_sensors(hass, list(by_person), pets)
    rows = {r.get("ent"): r for r in (hass.data.get(DOMAIN, {}).get("apitricords") or []) if isinstance(r, dict)}
    chargers = layout.get("thing_charging_entity") or {}
    from . import watch_adverts  # noqa: PLC0415
    now, stale = time.time(), _tuning(layout, "stale_after_secs")
    home = (getattr(hass.config, "latitude", None), getattr(hass.config, "longitude", None))
    gps_stale = _tuning(layout, "gps_stale_secs")
    trackers = hass.data.get("sextant_trackers") or {}
    try:
        from . import device_tracker as tracker_mod  # noqa: PLC0415 - the platform imports this module
        tracker_mod.ensure_person_trackers(hass, list(by_person), pets)
    except Exception as e:  # noqa: BLE001 - the sensors do not depend on the trackers
        _LOGGER.debug("Person trackers not ensured: %s", e)
    global _wifi_now
    try:
        view = _wifi_cycle(hass, layout, by_person)
    except Exception as e:  # noqa: BLE001 - Wi-Fi is a help, never a stop
        _LOGGER.debug("Wi-Fi view not built: %s", e)
        view = {}
    view["by_person"] = {}
    _wifi_now = view
    try:
        wifi_clients = _unifi_clients(hass) or {}
    except Exception:  # noqa: BLE001 - no last-seen times: Wi-Fi stands as it reads
        wifi_clients = {}
    global _event_visits, _events_from, _event_places, _place_pending, _exit_doors
    _exit_doors = frozenset(persons_mod.exit_doors(layout))
    for door in _exit_doors:
        note_exit_door(door, hass.states.get(door))   # a door standing open
    # The networks the router's clients are on: the house's own (persons.ssid_left).
    home_ssids = {c["ssid"] for c in (view.get("candidates") or {}).values() if c.get("ssid")}
    if _event_visits is None:
        _event_visits, _events_from = dict(_person_visits), now + EVENTS_SETTLE_S
    for person, things in by_person.items():
        candidates, heard, presence_by_ent, locked = [], {}, {}, set()
        for ent in things:
            if not persons_mod.locates_owner(layout, ent, classes.get(ent)):
                continue
            seen = _last_seen.get(ent) or {}
            presence_by_ent[ent] = _presence_of(seen.get("updated") if isinstance(seen, dict) else None, now, layout)
            if isinstance(seen, dict) and isinstance(seen.get("updated"), (int, float)):
                heard[ent] = seen["updated"]
            worn = watch_adverts.worn_now(hass, ent, stale) if classes.get(ent) == "watch" else None
            if worn is False:
                locked.add(ent)
            row = rows.get(ent)
            if not row:
                continue
            arrived = _arrived_at(hass, layout, ent, row, now)
            charging = False
            if chargers.get(ent):
                cst = hass.states.get(chargers[ent])
                if _last_charging.get(ent) is None:
                    _ask_last_charge(hass, ent, chargers[ent], now)
                changed = getattr(cst, "last_changed", None)
                reading = getattr(cst, "state", None)
                charging, _last_charging[ent] = persons_mod.still_on_charger(
                    persons_mod.charging_now(reading), arrived, _last_charging.get(ent),
                    changed.timestamp() if changed else now, full=persons_mod.on_charger(reading))
            else:
                _last_charging.pop(ent, None)   # no sensor named any more: nothing holds it
            candidates.append({
                "ent": ent, "cls": classes.get(ent), "updated": _graced(row.get("updated"), now),
                "arrived": arrived,
                "zone": row.get("zone"), "zone_raw": row.get("zone_raw"), "sub_zone": row.get("sub_zone"), "floor": row.get("floor"),
                "outside": bool(row.get("outside")), **{k: row.get(k) for k in persons_mod.FIT_KEYS},
                "activity": _shown(ent, None, now),   # past ACTIVITY_KEEP_S with no frame: none
                "area": room_area(layout, row.get("floor"), row.get("zone")),
                "on_charger": charging,
                "worn": worn,
                "in_use": watch_adverts.in_use_now(hass, ent, stale) if classes.get(ent) == "phone" else None,
            })
        # Their watches' lock state this cycle; not the held place's snapshot in considered.
        watches_now = {c["ent"]: c["worn"] for c in candidates if c.get("worn") is not None}
        phones_now = {c["ent"]: c["in_use"] for c in candidates if c.get("in_use") is not None}   # iPhones: in use or locked
        # A locked watch is on nobody's wrist (as in persons.pick): it says nothing of whether they are
        # home, unless it is all they have. The person log still shows it.
        logged_presence = presence_by_ent
        if locked and len(locked) < len(presence_by_ent):
            presence_by_ent = {e: p for e, p in presence_by_ent.items() if e not in locked}
            heard = {e: t for e, t in heard.items() if e not in locked}
        presences = list(presence_by_ent.values())
        slug = person.split(".", 1)[1]
        sources, ignored = persons_mod.usable_gps(hass.states.get, layout, person, now, gps_stale, _gps_fixes)
        last_heard = max(heard.values()) if heard else None
        # The first usable source, unless BLE has lost them and another has a newer fix
        # that shows them gone, or back (persons.choose_gps).
        gps = persons_mod.choose_gps(
            sources, persons_mod.presence_of_things(presences), last_heard, home, _tuning(layout, "gps_leave_m"))
        # A thing that came to rest before a GPS fix far from home was made did not
        # go with them: a watch left on the bedside table while the phone walks down
        # the road must not keep the person in the house (persons.gps_left, with the
        # thing's arrival standing for the last sighting).
        kept, left_behind = persons_mod.without_left_behind(candidates, gps, now, stale, home, _tuning(layout, "gps_leave_m"))
        if left_behind:
            gone = {c["ent"] for c in left_behind}
            placed = {c["ent"] for c in kept}
            # A thing heard at home but with no position row still says they are in:
            # then nothing is ruled out. Otherwise what is left speaks, or they are away.
            if any(p == "here" and e not in gone and e not in placed for e, p in presence_by_ent.items()):
                left_behind = []
            else:
                candidates = kept
                presences = [p for e, p in presence_by_ent.items() if e not in gone]
                # A watch left on the charger is still heard: it must not stand for their last
                # sighting, or the fix that shows the phone gone is older than it and never counts.
                last_heard = max((t for e, t in heard.items() if e not in gone), default=None)
        why = persons_mod.considered(candidates, now)
        presence = persons_mod.presence_of_things(presences)
        best = persons_mod.pick(candidates, now, stale, _tuning(layout, "watch_still_secs"))
        if best is not None:
            _person_last[person] = (best, why)
        elif left_behind:
            _person_last.pop(person, None)  # the held place would be the thing just ruled out
        # Quiet: the last place they were put stands until BLE either hears
        # them again or gives up (away), when GPS takes over. Heard but not
        # placed this cycle (too few proxies for a fix) holds the same way:
        # a person Sextant can hear has not left the house.
        held, held_why = _person_last.get(person, (None, None)) if best is None and presence in ("here", "quiet") else (None, None)
        # Except when GPS has already seen them leave: a quiet spell with a
        # fix made since the last sighting, outside the home zone and well
        # down the road, is a departure, not a pause, and the person is away
        # now rather than when away_after_secs runs out (persons.gps_left).
        if best is None and presence == "quiet" and persons_mod.gps_left(gps, last_heard, home, _tuning(layout, "gps_leave_m")):
            presence, held, held_why = "away", None, None
        # Or a phone of theirs has joined a network the house does not broadcast since: the
        # neighbour's Wi-Fi is gone, however close GPS puts it (persons.ssid_left).
        ssids = _phone_ssids(hass, layout, person)
        if best is None and presence == "quiet" and persons_mod.ssid_left(ssids, last_heard, home_ssids):
            presence, held, held_why = "away", None, None
        # Last heard in a room with an outside door, and quiet since: out of
        # it, not asleep in it. Every proxy losing a phone at once is a phone
        # leaving the house; one dying on the dryer reads Outside too. The last
        # fix's own room counts as well: walking out fast, the election can
        # still be holding the room before (Kitchen) when the phone goes quiet.
        # Not a cat: it does not let itself out, and a tag it sleeps on goes quiet.
        exit_secs = _tuning(layout, "exit_quiet_secs")
        if (best is None and presence == "quiet" and held and last_heard and exit_secs > 0
                and now - last_heard >= exit_secs and not (things and all(classes.get(t) == "cat" for t in things))
                and persons_mod.held_by_exit(layout, held)
                and (_exit_out.get(person) == last_heard or persons_mod.door_backs_exit(
                    layout, held, _exit_door_opened, last_heard,
                    # At least the quiet wait: an opening during the wait must not fall outside the window.
                    _tuning(layout, "exit_door_secs") and max(_tuning(layout, "exit_door_secs"), exit_secs)))):
            _exit_out[person] = last_heard
            held = {**held, "outside": True, "since": last_heard}
        if _tuning(layout, "gps_leave_m") > 0 and persons_mod.should_ask_gps(
                presence, best is not None, last_heard, _gps_asked.get(person)):
            if _ask_phones_for_location(hass, layout, person):
                _gps_asked[person] = last_heard
                # Saved now, not at the next periodic save: a crash in between
                # would ask again for the same spell.
                hass.async_create_task(_save_runtime(hass))
        wifi = _wifi_for(person, view)
        view["by_person"][person] = wifi
        # A router holds a client "home" for minutes after it last saw it: a
        # GPS fix down the road, newer than that, is the truer word (persons.wifi_outrun).
        wifi_home = wifi
        if wifi and presence == "away":
            # Each tracker on its own: the phone gone down the road does not
            # take a watch the access point saw five seconds ago with it.
            outrun = {
                a["entity"] for a in (view.get("assigned") or {}).get(person) or []
                if persons_mod.wifi_outrun(
                    gps, wifi_mod.seen_for_gps(wifi_clients.get(((view.get("candidates") or {}).get(a["entity"]) or {}).get("mac"))),
                    home, _tuning(layout, "gps_leave_m"))
            }
            if outrun:
                wifi_home = _wifi_for(person, view, outrun)
        wifi_raw = wifi_home
        _wifi_since[person], wifi_home = persons_mod.wifi_gate(
            wifi_home, _wifi_since.get(person), _person_visits.get(person), now,
            # Not while the events settle after a start: the baseline must see Wi-Fi's word, or the
            # hold ends after it and fires an arrival for someone who never left.
            0.0 if now < _events_from else _tuning(layout, "wifi_confirm_secs"))
        # Learning, from BLE's word: the access point each of their trackers
        # is on gets this floor and room in its footprint, and every candidate
        # tracker is scored against this person by whether its access point's
        # place agrees with where BLE has them.
        person_home = presence in ("here", "quiet")
        # Learning takes a fix made this cycle, never a held one: a place
        # carried over says nothing about where the access point reaches.
        if best and presence == "here":
            ble_floor, ble_room = best.get("floor"), best.get("zone")
            for a in (view.get("assigned") or {}).get(person) or []:
                c = (view.get("candidates") or {}).get(a["entity"])
                if c and c["home"] and c.get("ap"):
                    wifi_mod.footprint_update(_wifi_store, c["ap"], ble_floor, ble_room)
        else:
            ble_floor = None
        # Every candidate against this person, every cycle: whether both are
        # home or both away tells people apart (someone leaves, their phone's
        # Wi-Fi goes with them); on the same floor while home is the bonus.
        # Not for a pet: a cat owns no phone.
        for tracker, c in (view.get("candidates") or {}).items() if person in (view.get("people") or ()) else []:
            same_floor = None
            if c["home"] and c.get("ap") and ble_floor:
                info = (view.get("aps") or {}).get(c["ap"]) or {}
                ap_floor, _room = wifi_mod.best_place(_wifi_store, c["ap"], (info.get("floor"), info.get("room")))
                same_floor = (ap_floor == ble_floor) if ap_floor else None
            wifi_mod.match_update(_wifi_store, tracker, person, wifi_mod.agreement(c["home"], person_home, same_floor), now)
        for suffix, (state, attrs) in persons_mod.fuse(best, why if best else held_why, presence, held, gps, ignored, home, wifi_home,
                                                             dog=bool(things) and all(classes.get(t) == "dog" for t in things)).items():
            # What kind of thing speaks for them (phone, watch, cat...), so a card need not guess from its name.
            attrs["via_class"] = classes.get(attrs["via"]) if attrs.get("via") else None
            sensor_id = persons_mod.sensor_entity_id(slug, suffix, person in pets)
            if suffix == "sextant_person_location":
                prev = hass.states.get(sensor_id)
                attrs["watches"] = watches_now
                attrs["phones"] = phones_now
                attrs["watches_since"] = watch_adverts.since(_watch_worn, watches_now, now, prev.attributes if prev else None)
                # Away last cycle (a visit with no arrival): nothing from before carries over.
                visit = _person_visits.get(person)
                arrived = (visit.get("arrived") or now) if visit else None
                persons_mod.keep_since(prev.attributes if prev else None, attrs, arrived, now)
                if (settled := rooms_mod.settled_conf_of(attrs, now, arrived)) is not None:
                    attrs["settled_conf"] = settled
            update_sextant_sensor_state(hass, sensor_id, state, attrs)
            if suffix == "sextant_person_location":
                logged = (state, attrs.get("source"))
                # A dog's GPS Outside is no room to sleep in or move between.
                room_ok = attrs.get("room") not in (None, "unknown") and attrs.get("source") != "gps"
                _person_places[person] = (attrs["room"], attrs.get("floor")) if room_ok else None
        _person_visits[person] = persons_mod.visit(_person_visits.get(person), persons_mod.home_via(presence, gps, wifi_home), last_heard, now)
        _person_sleep[person] = persons_mod.sleep_tally(_person_sleep.get(person), _person_places.get(person), now, _local_tz,
                                                        _tuning(layout, "sleep_start_hour"), _tuning(layout, "sleep_end_hour"))
        update_sextant_sensor_state(hass, persons_mod.sensor_entity_id(slug, "sextant_person_sleep", person in pets),
                                    *persons_mod.sleep_state(_person_sleep[person]))
        try:
            if _tuning(layout, "person_log_hours") > 0:
                cand = {c["ent"]: c for c in candidates}
                trackers_in = [
                    {"e": a["entity"], "home": c.get("home"), "ap": c.get("ap"),
                     "seen_age": None if not isinstance(seen_at, (int, float)) else round(now - seen_at),
                     "idle": raw.get("idletime"),
                     "heard_age": None if heard is None else round(now - heard)}
                    for a in (view.get("assigned") or {}).get(person) or []
                    for c in [(view.get("candidates") or {}).get(a["entity"]) or {}]
                    for raw in [wifi_clients.get(c.get("mac")) or {}]
                    for seen_at in [raw.get("last_seen")]
                    for heard in [wifi_mod.heard_at(raw)]
                ]
                line, key = person_log_mod.row(
                    person, now, logged[1], presence, logged[0], _person_visits[person].get("arrived") is not None, wifi_raw, wifi_home,
                    None if last_heard is None else now - last_heard, (gps or {}).get("zone"),
                    (wifi_raw or {}).get("ap_name") or (wifi_raw or {}).get("ap"),
                    best=(best or {}).get("ent"), held=bool(held), left_behind=sorted(c["ent"] for c in left_behind),
                    place=_person_places.get(person), gps_src=(gps or {}).get("entity"),
                    # How far GPS strays while they are home: what gps_leave_m can safely be.
                    gps_m=persons_mod.gps_from_home_m(gps, home), gps_acc=(gps or {}).get("accuracy"),
                    gps_age=None if persons_mod.valid_time((gps or {}).get("reported")) is None else round(now - gps["reported"]),
                    ssid=[s for s, _ in ssids] or None,
                    things=[{"e": e, "cls": classes.get(e), "pres": pr, "zone": (cand.get(e) or {}).get("zone"),
                             "worn": (cand.get(e) or {}).get("worn"), "use": (cand.get(e) or {}).get("in_use"),
                             "age": None if not cand.get(e) or cand[e].get("updated") is None else round(now - cand[e]["updated"])}
                            for e, pr in logged_presence.items()],
                    trk=trackers_in)
                line["chg"] = _person_log_key.get(person) != key
                _person_log_key[person] = key
                log_rows.append(line)
        except Exception as e:  # noqa: BLE001 - the log is a record, never a stop
            _LOGGER.debug("Person log line not made: %s", e)
        tracker = trackers.get(slug)
        if tracker is not None:
            tracker.set_fix(persons_mod.tracker_fix(presence, gps, _person_visits[person], wifi_home))
    if log_rows:
        hass.async_add_executor_job(person_log_mod.append, hass.config.path(person_log_mod.LOG_DIRNAME), log_rows,
                                    _tuning(layout, "person_log_hours"))
    if now >= _events_from:
        for event, data in persons_mod.visit_events(_event_visits, _person_visits, pets):
            hass.bus.async_fire(event, data)
        _event_visits = dict(_person_visits)
        _event_places, _place_pending, moves = persons_mod.room_changes(_event_places, _place_pending, _person_places, pets)
        for event, data in moves:
            hass.bus.async_fire(event, data)
    else:
        # Settling after a start: BLE and GPS arrivals fire now (the garage), the rest when it ends.
        early = persons_mod.early_arrivals(_event_visits, _person_visits, _events_from - EVENTS_SETTLE_S)
        for event, data in persons_mod.visit_events(_event_visits, early, pets):
            hass.bus.async_fire(event, data)
        _event_visits = early
    try:
        _wifi_heat_cycle(hass, layout, view, by_person, rows, classes, now)
    except Exception as e:  # noqa: BLE001 - the signal map is a picture, never a stop
        _LOGGER.debug("Wi-Fi signal map not sampled: %s", e)

def _maintain_rooms(hass):
    """The room sensors after a cycle - or after a cycle that had nothing to
    solve, when the rooms still empty as their last things go quiet and a plan
    edit still adds or drops a room. Never lets a room stop the things."""
    try:
        _update_room_sensors(hass)
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Room occupancy not updated: %s", e)


def _update_room_sensors(hass):
    """Who is in each room (rooms.py), and how many people are home, after the
    things and the people have been placed this cycle."""
    layout = get_layout(hass)
    layout = layout if isinstance(layout, dict) else {}
    from . import binary_sensor as rooms_platform  # noqa: PLC0415 - the platform imports this module
    from .ws import _thing_names  # noqa: PLC0415

    # Rooms come and go with the plan: only re-walked when the plan changed.
    keys = rooms_mod.room_keys(layout)
    if hass.data.get("sextant_room_keys") != keys:
        rooms_platform.prune_room_sensors(hass, layout)
        rooms_platform.ensure_room_sensors(hass, layout)
        rooms_platform.ensure_aggregate_sensors(hass, layout)
        from . import switch as switch_platform  # noqa: PLC0415
        switch_platform.ensure_room_switches(hass, layout)
        hass.data["sextant_room_keys"] = keys
    rooms_platform.link_room_areas(hass, layout)
    cache = hass.data.get("sextant_room_sensors") or {}
    rows = [r for r in (hass.data.get(DOMAIN, {}).get("apitricords") or []) if isinstance(r, dict)]
    now = time.time()

    def presence_of(ent):
        seen = _last_seen.get(ent)
        return _presence_of(seen.get("updated") if isinstance(seen, dict) else None, now, layout)

    # Each person is in the room the thing speaking for them is in, as the
    # person sensors just published it; and how many of them are in the house.
    # A pet is a person to Home Assistant (person.meg) but not to a room's
    # "people": it is told apart by the things it owns being pet tags.
    classes = layout.get("thing_classes") or {}
    owners = layout.get("thing_owners") or {}
    person_rooms, presences, pet_persons, speaking = {}, {}, set(), set()
    person_floors = {}
    for person, things in persons_mod.owners(layout).items():
        slug = person.split(".", 1)[1]
        st = hass.states.get(f"sensor.{slug}_sextant_person_location") or hass.states.get(f"sensor.{slug}_sextant_pet_location")
        if st is None:
            continue
        name = (getattr(hass.states.get(person), "attributes", {}) or {}).get("friendly_name") or slug
        presences[name] = st.attributes.get("presence") or "away"
        if presences[name] == "away" and st.attributes.get("source") == "wifi":
            presences[name] = "wifi"       # BLE lost them, Wi-Fi still has them in the house
        elif presences[name] == "away" and st.attributes.get("source") == "gps" and st.attributes.get("kind") == "outside":
            presences[name] = "gps"        # a dog BLE lost whose collar says home: in the garden
        # Gone out (kind outside): the thing left in the room speaks for no one there.
        if st.attributes.get("via") and st.attributes.get("source") in ("ble", "held") and st.attributes.get("kind") != "outside":
            speaking.add(st.attributes["via"])
        if things and all(classes.get(t) in rooms_mod.PET_CLASSES for t in things):
            pet_persons.add(name)
            continue
        room, floor = st.attributes.get("room"), st.attributes.get("floor")
        # Outside keeps the floor but is no room, even one that happens to be called "Outside".
        if presences[name] in rooms_mod.COUNTED and floor and floor != "unknown" and st.attributes.get("kind") != "outside":
            person_floors[name] = floor   # a floor alone is enough here: Wi-Fi gives one with no room
            if room and room != "unknown":
                person_rooms[name] = (floor, room)
    names = _thing_names(hass, {r.get("ent") for r in rows if r.get("ent")}, layout)
    counts = rooms_mod.stands_for_someone(owners, speaking, lambda ent: persons_mod.locates_owner(layout, ent, classes.get(ent)))
    hass.data["sextant_room_answers"] = rooms_mod.occupancy(keys, rows, presence_of, classes, names, person_rooms, stands_for_someone=counts)
    _publish_rooms(hass)
    # Nobody owning anything publishes 0 and empty lists, not the last count.
    count, attrs = rooms_mod.people_home(presences, pet_persons)
    update_sextant_sensor_state(hass, PEOPLE_HOME_ENTITY_ID, count, attrs)
    update_sextant_sensor_state(hass, HOUSEHOLD_FLOOR_ENTITY_ID, *rooms_mod.household_floor(
        attrs["home"], person_floors))
    pauses = [{"until": datetime.fromtimestamp(p["until"], _local_tz).isoformat(timespec="seconds"),
               **{k: p[k] for k in ("things", "classes") if p.get(k)}} for p in habits_mod.running_pauses(layout, time.time())]
    update_sextant_sensor_state(hass, HABIT_PAUSES_ENTITY_ID, len(pauses),
                                {"pauses": pauses, "until": pauses[-1]["until"] if pauses else None})


def _restoring(sensor, sensed, now):
    """True while a sensor restored as on after a restart has not yet been
    confirmed or has not run out its grace; real evidence ends the grace."""
    until = getattr(sensor, "restore_until", 0)
    if not until:
        return False
    if sensed or now >= until:
        sensor.restore_until = 0
        return False
    return True


def _restored_memory(sensor, now):
    """The first settle after a restart starts from the door hold the room had, if any (once)."""
    if getattr(sensor, "memory", None) is None and getattr(sensor, "restored_door_hold", False):
        sensor.restored_door_hold = False
        at = getattr(sensor, "restored_door_at", None)
        at = at if at is not None and at <= now else now     # the hold keeps its first start: a restart does not renew the timeout
        return {"on": True, "state": "occupied", "since": now, "last_raw": None,
                "door_hold": True, "door_at": at, "door_closed_at": at}
    return getattr(sensor, "memory", None)


def _carry_since(sensor, m, grace, now, extended_s):
    """Keep the room's ``since`` (and so occupied/extended) over a restart: while
    the restored state still shows, and after it if the first real answer agrees
    with it. Edits ``m`` (a settle() result)."""
    keep = getattr(sensor, "restored_since", None)
    if keep is None:
        return
    since, was_on = keep
    shown = m["on"] or grace
    if not grace:
        sensor.restored_since = None     # the first real answer: carried once, then the memory holds it
    m["since"] = min(since, now) if shown == was_on else now
    m["state"] = "clear" if not shown else ("extended" if now - m["since"] >= extended_s else "occupied")


_rooms_from = 0.0     # when the rooms first published this run


def _publish_rooms(hass):
    """Each room's sensor from two answers: the things' (rooms.occupancy, once
    a cycle) and the radars' (the tracks in each room, every reading). A
    room is on while either says someone is there; the sensor writes only
    on a change, so calling this every reading costs nothing while nobody
    moves. The radar's say is ``radar`` (tracks in the room, held ones
    included) and ``held`` (true while the room is on only because its
    hold has not run out)."""
    cache = hass.data.get("sextant_room_sensors") or {}
    answers = hass.data.get("sextant_room_answers") or {}
    radar = hass.data.get("sextant_radar_rooms") or {}
    switches = hass.data.get("sextant_room_switches") or {}
    links = {(k["floor"], k["room"]): k for k in hass.data.get("sextant_room_keys") or []}
    layout = get_layout(hass)
    layout = layout if isinstance(layout, dict) else {}
    hold, extended, now = _tuning(layout, "room_hold_secs"), _tuning(layout, "room_extended_secs"), time.time()
    door_settle, door_max = _tuning(layout, "door_settle_secs"), _tuning(layout, "door_hold_max_secs")
    sleep_hold, long_hold = _tuning(layout, "room_sleep_hold_secs"), _tuning(layout, "room_extended_hold_secs")
    force_max = _tuning(layout, "room_force_max_secs")
    global _rooms_from
    _rooms_from = _rooms_from or now

    def elsewhere(here):
        """The people the other rooms hold right now."""
        return {p for k, (_on, a) in answers.items() if k != here and a for p in a.get("people") or []}

    def state_of(entity_id):
        st = hass.states.get(entity_id)
        return st.state if st is not None else None
    published, published_people = {}, {}
    people_sensors = hass.data.get("sextant_room_people") or {}
    for key, sensor in cache.items():
        is_on, attrs = answers.get(key) or (False, None)
        if attrs is None:
            link = links.get(key) or {}
            attrs = {"room": key[1], "floor": key[0], "area_id": link.get("area_id"), "floor_id": link.get("floor_id"),
                     "count": 0, "people": [], "pets": [], "things": [], "ids": {}, "spots": [], "presence": None}
        seen = radar.get(key) or {"count": 0, "held": 0}
        switch = switches.get(key)
        if force_max > 0 and getattr(switch, "_attr_is_on", False) and now - (getattr(switch, "on_since", None) or now) >= force_max:
            switch.expire()
        forced = bool(getattr(switch, "_attr_is_on", False))
        link = links.get(key) or {}
        inputs = rooms_mod.inputs_on(link.get("inputs"), state_of)
        keep = rooms_mod.inputs_on(link.get("keep"), state_of)
        asleep = bool(link.get("sleep_entity")) and bool(rooms_mod.inputs_on([link["sleep_entity"]], state_of))
        sensed = bool(is_on) or seen["count"] > 0 or bool(inputs)
        grace = _restoring(sensor, sensed, now)
        door = rooms_mod.door_closed(state_of(link["door"])) if link.get("door") else None
        own_hold, own_ext = link.get("hold_secs"), link.get("extended_secs")
        own_sleep, own_long = link.get("sleep_hold_secs"), link.get("extended_hold_secs")

        def settled(prev, raw, held=None):
            """(settle()'s answer, kept): a keep-only sensor holds a room that is already on, and the
            clear-after is the sleep or extended one when that applies."""
            prev = prev or {}
            # Only a stay confirmed since the start is kept: a restored "on" proves nobody is here now.
            kept = bool(keep) and not raw and bool(prev.get("on"))
            ext_s = extended if own_ext is None else own_ext
            # By the clock, not the last published state: a publish may come after the stay passed the threshold.
            long = bool(prev.get("on")) and prev.get("since") is not None and now - prev["since"] >= ext_s
            # The sleep hold is for people seen nowhere (a flat phone): once everyone it held for is placed in another room, they are up.
            # shortcut: someone who left the house unseen on the way out still gets the sleep hold; count "not home" as elsewhere if that shows up.
            sleeping = asleep and not (held and set(held) <= elsewhere(key))
            hold_s = rooms_mod.hold_for(sleeping, long, hold if own_hold is None else own_hold,
                                        sleep_hold if own_sleep is None else own_sleep, long_hold if own_long is None else own_long)
            # A keep-only sensor is not a person: it never starts the door's shut-in wait (an open door still ends one).
            return rooms_mod.settle(prev, raw or kept, now, hold_s, ext_s,
                                    None if kept and door else door, door_settle, door_max), kept
        sensor.memory, kept = settled(_restored_memory(sensor, now), sensed or forced, getattr(sensor, "door_people", None))
        if sensed and attrs.get("people"):
            # Everyone named since the room came on (a lingering radar track names none), so one whose phone went quiet is
            # still held for - less anyone since placed in another room, who walked out while others stayed.
            sensor.door_people = sorted((set(getattr(sensor, "door_people", None) or []) - elsewhere(key)) | set(attrs["people"]))
        if not sensed and rooms_mod.release_if_elsewhere(sensor.memory, getattr(sensor, "door_people", None), elsewhere(key)):
            sensor.memory, kept = settled(sensor.memory, forced, getattr(sensor, "door_people", None))
        m = sensor.memory
        if not m["on"] and not grace:
            sensor.door_people = []   # the next stay is held for its own people
        _carry_since(sensor, m, grace, now, extended if own_ext is None else own_ext)
        since = datetime.fromtimestamp(m["since"], timezone.utc).isoformat(timespec="seconds")
        attrs = {**attrs, "radar": seen["count"], "unknown": seen.get("unknown", 0),
                 "held": not is_on and seen["count"] > 0 and seen["held"] == seen["count"],
                 "state": m["state"], "since": since, "forced": forced, "inputs": inputs, "door_hold": m["door_hold"],
                 "door_at": m["door_at"], "door_people": list(getattr(sensor, "door_people", None) or []),
                 "hold_over": m["on"] and not sensed and not forced and not kept and not m["door_hold"],
                 "keep": keep, "asleep": asleep, "dark": rooms_mod.is_dark(link.get("dark"), state_of),
                 "mode": rooms_mod.mode_of(state_of(link["mode_entity"]), link.get("mode_label"), link["mode_entity"].split(".")[0] in ("input_select", "select")) if link.get("mode_entity") else None}
        attrs["sources"] = rooms_mod.sources(bool(is_on), seen["count"] > 0, inputs, forced, m["door_hold"],
                                             grace and not m["on"], attrs["hold_over"], kept)
        on = m["on"] or grace          # a restart's carried-over state shows, but never feeds the hold or the door latch
        sensor.set_occupancy(on, attrs)
        was, sensor.event_state = getattr(sensor, "event_state", None), m["state"]
        # Never the first answer after a start, nor while the house settles (radar-only houses never set _events_from).
        if was is not None and was != m["state"] and now >= max(_events_from, _rooms_from + EVENTS_SETTLE_S):
            hass.bus.async_fire("sextant_room_occupancy_changed", {
                "entity_id": getattr(sensor, "entity_id", None), "room": key[1], "floor": key[0], "area_id": attrs.get("area_id"),
                "state": m["state"], "previous": was, "people": attrs.get("people") or [], "pets": attrs.get("pets") or [],
                "sources": attrs["sources"], "mode": attrs["mode"], "dark": attrs["dark"], "asleep": asleep})
        published[key] = (on, attrs)
        who = people_sensors.get(key)
        if who is not None:
            # Radars, inputs and the force switch cannot tell a pet from a person, so they count as people here.
            humans = bool(attrs.get("humans") or attrs.get("people")) or seen["count"] > 0 or bool(inputs)
            if humans and attrs.get("people"):
                who.door_people = sorted((set(getattr(who, "door_people", None) or []) - elsewhere(key)) | set(attrs["people"]))
            who_grace = _restoring(who, humans, now)
            who.memory, who_kept = settled(_restored_memory(who, now), humans or forced, getattr(who, "door_people", None))
            if not humans and rooms_mod.release_if_elsewhere(who.memory, getattr(who, "door_people", None), elsewhere(key)):
                who.memory, who_kept = settled(who.memory, forced, getattr(who, "door_people", None))
            wm = who.memory
            if not wm["on"] and not who_grace:
                who.door_people = []
            _carry_since(who, wm, who_grace, now, extended if own_ext is None else own_ext)
            hold_over = wm["on"] and not humans and not forced and not who_kept and not wm["door_hold"]
            people_on = wm["on"] or who_grace
            who.set_occupancy(people_on, {**attrs, "state": wm["state"],
                                         "sources": rooms_mod.sources(bool(attrs.get("humans") or attrs.get("people")), seen["count"] > 0, inputs, forced,
                                                                      wm["door_hold"], who_grace and not wm["on"], hold_over, who_kept),
                                         "since": datetime.fromtimestamp(wm["since"], timezone.utc).isoformat(timespec="seconds"), "people_only": True,
                                         "door_hold": wm["door_hold"],
                                         "door_at": wm["door_at"], "door_people": list(getattr(who, "door_people", None) or []),
                                         "hold_over": hold_over})
            published_people[key] = (people_on, {**attrs, "pets": [], "count": attrs.get("humans") or len(attrs.get("people") or [])})
    keys = hass.data.get("sextant_room_keys") or []
    rolled = {"": rooms_mod.aggregate(keys, published), "_people": rooms_mod.aggregate(keys, published_people)}
    for (kind, floor), sensor in (hass.data.get("sextant_aggregate_sensors") or {}).items():
        floors, house = rolled["_people" if kind.endswith("_people") else ""]
        on, attrs = house if kind.startswith("house") else floors.get(floor, (False, None))
        if attrs is not None:
            sensor.set_occupancy(on, attrs)


def extract_candidate_floors(new_global_data, tmpentity):
    """Every floor hearing the thing, ranked by its nearest receiver.

    Returns a list of {"name", "cords": [(x, y, r, slant_px, quality), ...],
    "nearest_m"} sorted by nearest_m — slant_px is the measured (corrected)
    slant distance in this floor's pixels, carried alongside the projected
    radius r so the solver can weight by what was MEASURED rather than by the
    projection (whose height-corrected value can legitimately collapse to the
    minimum); quality is the reading's own reliability in (0, 1] (see
    _median_distance), folded into the solver weight by the caller. The
    per-floor list is capped to the nearest receivers (_select_receivers,
    tuning solver_max_receivers / solver_max_range / solver_near_always).
    The ranking compares raw slant distances (meters),
    not radii: radii are scaled into each floor's own pixel space, so
    comparing them across floors would let the floor with the smallest scale
    win regardless of where the thing actually is. Ties (the same receiver
    placed on several floors) keep the data file's floor order. Each floor's
    cords feed that floor's own candidate solve — cords from different floors
    live in different pixel coordinate systems and never mix.
    """
    candidates = []
    for entity in new_global_data:
        if entity["entity"] != tmpentity:
            continue
        layout = entity["data"]
        max_receivers = _tuning(layout, "solver_max_receivers")
        max_range = _tuning(layout, "solver_max_range")
        near_always = _tuning(layout, "solver_near_always")
        prox_k = max(1, int(_tuning(layout, "floor_proximity_k")))
        near_m = _tuning(layout, "floor_proximity_near_m")
        for floor in layout["floor"]:
            entries = []
            no_vote = set()
            for receiver in floor["receivers"]:
                distance = receiver.get("distance")
                if distance is None or "r" not in receiver.get("cords", {}):
                    continue
                if receiver.get("solve") is False:
                    continue  # placed and heard, but kept out of positioning (see _solves)
                quality = receiver.get("quality")
                if not isinstance(quality, (int, float)) or isinstance(quality, bool) \
                        or not 0 < quality <= 1:
                    quality = 1.0
                if not _votes_floor(receiver) and receiver.get("entity_id"):
                    no_vote.add(receiver["entity_id"])
                entries.append((distance, (
                    receiver["cords"]["x"], receiver["cords"]["y"],
                    receiver["cords"]["r"], distance * floor["scale"], float(quality),
                ), receiver.get("entity_id")))
            # Nearest-K cap: with thirty receivers on a floor, the far ones
            # contribute mostly noise, and 1/r^2 does not zero them out.
            cords, heard = _select_receivers(entries, max_receivers, max_range, near_always)
            voting = [e[0] for e in entries if e[2] not in no_vote]
            nearest = min(voting, default=float("inf"))  # admission and the fingerprint-only gate: voters only
            ranked = sorted(voting)[:prox_k]
            any_k = sorted(e[0] for e in entries)[:prox_k]
            if cords:
                candidates.append({
                    "name": floor["name"],
                    "cords": cords,
                    "heard": heard,
                    "nearest_m": nearest,
                    # Mean of the floor_proximity_k nearest slants (the nearest alone
                    # when under floor_proximity_near_m): what the proximity term
                    # compares across floors.
                    "near_k_m": sum(ranked) / len(ranked) if ranked else float("inf"),
                    # The same over every proxy, voters or not: the stand-in when no voter heard it.
                    "near_k_any_m": sum(any_k) / len(any_k) if any_k else float("inf"),
                    "no_vote": no_vote,  # entity_ids of this floor's position-only proxies
                    "_first": ranked[:1], "_first_any": any_k[:1],
                })
    # A voting receiver under floor_proximity_near_m, and at most FLOOR_NEAR_RATIO
    # of the nearest reading on any other floor, speaks for its floor alone. Not
    # for the position-only stand-in: that is a through-slab guard, kept a mean.
    for c in candidates:
        others = min((o["_first_any"][0] for o in candidates if o is not c and o["_first_any"]), default=float("inf"))
        first = c["_first"]
        if first and first[0] < near_m and first[0] <= FLOOR_NEAR_RATIO * others:
            c["near_k_m"] = first[0]
    for c in candidates:
        del c["_first"], c["_first_any"]
    candidates.sort(key=lambda c: c["nearest_m"])  # stable: file order breaks ties
    return candidates


def _cross_floor_points(layout, frames, targets, donors, thing_h):
    """Each target floor's neighbours' readings, as solver points on its own plan.

    A ceiling light in the basement is nearer a cat on the ground floor than
    most of the ground floor's own proxies. Its plan position goes through
    the house frame (registration.py) onto the other floor's plan, and the
    slant loses its vertical leg: the two floors' elevations plus the mount
    height against the thing's. Returns ``{floor: (points, heard)}`` for the
    registered floors that have anything to borrow.
    """
    floors = {f.get("name"): f for f in (layout or {}).get("floor", []) if isinstance(f, dict)}
    out = {}
    for cand in targets:
        home = frames.get(cand["name"])
        if not home or not home.get("ok"):
            continue
        points, heard = [], []
        own = {slug for slug, _m in cand.get("heard") or ()}  # a proxy placed on both floors counts once
        for other in donors:
            frame = frames.get(other["name"])
            if other["name"] == cand["name"] or not frame or not frame.get("ok"):
                continue
            placed = {r.get("entity_id"): r for r in floors.get(other["name"], {}).get("receivers", []) if _placed(r)}
            for slug, metres in other.get("heard") or ():
                rx = placed.get(slug)
                if rx is None or slug in own or not 0 < metres <= CROSS_FLOOR_MAX_M:
                    continue
                x, y = registration.from_house(home, *registration.to_house(frame, rx["cords"]["x"], rx["cords"]["y"]))
                height = rx.get("height")
                if not isinstance(height, (int, float)) or isinstance(height, bool) or not 0 <= height <= 10:
                    height = thing_h  # no mount height: only the storeys separate them
                dz = frame["elevation"] + height - home["elevation"] - thing_h
                # Floored like a same-floor mount height (see the slant correction).
                horizontal = math.sqrt(max(metres * metres - dz * dz, min(metres * metres, MIN_WEIGHT_RADIUS_M ** 2)))
                points.append((x, y, horizontal * home["scale"], CROSS_FLOOR_WEIGHT, metres * home["scale"]))
                heard.append([slug, round(horizontal, 2)])
        if points:
            out[cand["name"]] = (points, heard)
    return out


def _solve_cross_floor(jobs, results, borrowed):
    """The shadow fix per solved floor: its own points plus the borrowed ones.

    Pure CPU, executor-safe. ``{floor: {"fix", "own", "rms_m", "own_rms_m", "n"}}``
    (``own`` is the same solve without the borrowed points, ``n`` how many
    were borrowed; which ones is in the other floors' own ``heard``):
    rms over every point, and over the floor's own points alone so it pairs
    with the floor's own ``rms_m``.
    """
    out = {}
    for job, outcome in zip(jobs, results, strict=False):
        points, heard = borrowed.get(job["floor"]) or ((), ())
        if outcome is None or not points or len(job["weighted"]) < 3:
            continue
        every = list(job["weighted"]) + list(points)
        fix = trilaterate(every, bounds=job["bounds"], min_weight_radius=job["min_wr"], stable_hint=job["stable_hint"])
        if fix is None:
            continue
        # The like-for-like partner: the floor's published fix may be fused with
        # the fingerprint, which the shadow is not.
        own = outcome[3]["geo"] if outcome[3] else outcome[0]  # no match: the fix is the geometric one
        rms_m = _score_floor_fit(fix, every, job["scale"])[1]
        own_rms_m = _score_floor_fit(fix, job["weighted"], job["scale"])[1]
        if own is None or not all(math.isfinite(v) for v in (fix[0], fix[1], own[0], own[1], rms_m, own_rms_m)):
            continue  # this goes out as JSON
        out[job["floor"]] = {
            "fix": [round(float(fix[0]), 1), round(float(fix[1]), 1)],
            "own": [round(float(own[0]), 1), round(float(own[1]), 1)],
            "rms_m": round(rms_m, 3),
            "own_rms_m": round(own_rms_m, 3),
            "n": len(heard),   # not the list: it tripled the election log
        }
    return out


def _score_floor_fit(fix, weighted, scale):
    """Score one candidate floor's solve. Returns (confidence, rms_m, coverage).

    Confidence blends how well the fix explains ALL of the floor's reporting
    receivers (weighted RMS residual, converted to metres so floors with
    different pixel scales compare fairly) with how many receivers corroborate
    it. Modelled on ESPresense's scenario confidence (fit quality + node
    coverage): the thing's true floor tends to explain its whole receiver
    ensemble, while a wrong floor fits one loud through-slab reading and
    contradicts the rest.

    Not always, measured: a wood floor shortens every through-slab reading by
    about the same factor (0.65x the true 3D range), so the floor below can
    fit a still phone as well as its own floor does, and better once the
    phone's own fix strays over a void and takes the no-go penalty. That is
    what the proximity term and floor_proximity_blend are for.
    """
    x, y = fix
    n = len(weighted)
    num = den = 0.0
    for pt in weighted:  # (x, y, r, w[, slant_px]) — indexed so both shapes work
        xi, yi, ri, wi = pt[0], pt[1], pt[2], pt[3]
        res = math.hypot(xi - x, yi - y) - ri
        num += wi * res * res
        den += wi
    rms_px = math.sqrt(num / den) if den > 0 else float("inf")
    # Reduced-chi-square-style correction: a 3-receiver floor fits the 2
    # position unknowns almost perfectly no matter what (a single residual
    # degree of freedom), which flatters exactly the floors with the least
    # evidence. Inflate by sqrt(n / (n - 2)) so fits compete on evidence.
    rms_px *= math.sqrt(n / max(n - 2.0, 1.0))
    rms_m = rms_px / scale if scale else rms_px
    quality = 1.0 / (1.0 + (rms_m / FLOOR_RESIDUAL_SCALE_M) ** 2)
    # Corroboration: how many receivers hear the thing on this floor,
    # saturating at COVERAGE_TARGET_N. An absolute count, NOT a share of the
    # floor's placed receivers: a dead or unmatched placement must not
    # handicap its floor forever, and a tiny fully-reporting 3-receiver floor
    # must not out-cover a floor with 6 of 8 receivers reporting.
    coverage = min(1.0, n / COVERAGE_TARGET_N)
    return 0.5 * coverage + 0.5 * quality, rms_m, coverage


def _floor_frames(hass, layout):
    """Each floor's frame into house metres, cached per layout version."""
    cache = _zone_poly_cache(hass)
    version = get_layout_version(hass)
    cached = cache.get(("registration",))
    if cached is not None and cached[0] == version:
        return cached[1]
    frames = registration.solve(layout).get("floors", {})
    cache[("registration",)] = (version, frames)
    return frames


def _house_position(frame, fix):
    """``{"house": [x, y, z]}`` in metres for a registered floor, else ``{}``."""
    at = registration.to_house(frame, float(fix[0]), float(fix[1]))
    if at is None:
        return {}
    return {"house": [round(at[0], 2), round(at[1], 2), round(frame["elevation"], 2)]}


def _floor_bias(layout, floor_name, fix=None):
    """The floor's election prior: its scalar bias, shaped by its bias field.

    Multiplies the floor's score before the probabilities are updated, so a
    bias of 1.2 is a 20 % head start in every cycle, not a one-off nudge.
    A scalar that is not a number in (0, 10] is ignored.

    ``fix`` is this floor's OWN candidate fix this cycle, in its own pixels.
    Given one, the scalar is multiplied by the floor's bias field sampled
    there (floor_field.py) - the scalar is one prior for the whole plan, the
    field is where on the plan that prior is wrong. No fix, no field, or a
    flat field all leave the scalar exactly as it was.
    """
    floors = layout.get("floor") if isinstance(layout, dict) else None
    for floor in floors or []:
        if isinstance(floor, dict) and floor.get("name") == floor_name:
            bias = floor.get("bias")
            if not (isinstance(bias, (int, float)) and not isinstance(bias, bool) and 0 < bias <= 10):
                bias = 1.0
            return float(bias) * (floor_field.sample(floor, fix) if fix is not None else 1.0)
    return 1.0


def floor_bias_map(layout, frames, floor_name, other_name, cell_m=0.5):
    """How much this floor's election prior favours it over another floor, place by place.

    For a grid of points inside this floor's rooms: this floor's bias (scalar
    x field) there, divided by the other floor's bias at the same place in
    the house - mapped through the floors' registration when both are
    registered, by metres from the plan origin otherwise. Above 1, a thing
    here leans to this floor; below 1, to the other. Returns
    ``{cell_px, registered, cells: [[x, y, ratio]], min, max}`` in this floor's pixels.
    """
    floors = {f.get("name"): f for f in (layout or {}).get("floor") or [] if isinstance(f, dict)}
    mine, other = floors.get(floor_name), floors.get(other_name)
    if mine is None or other is None or not mine.get("scale") or not other.get("scale"):
        return None
    scale_a, scale_b = float(mine["scale"]), float(other["scale"])
    rooms = [Polygon([(c["x"], c["y"]) for c in z.get("cords") or []])
             for z in mine.get("zones") or [] if len(z.get("cords") or []) >= 3 and not z.get("no_go")]
    rooms = [r if r.is_valid else r.buffer(0) for r in rooms]
    if not rooms:
        return None
    x0 = min(r.bounds[0] for r in rooms); y0 = min(r.bounds[1] for r in rooms)
    x1 = max(r.bounds[2] for r in rooms); y1 = max(r.bounds[3] for r in rooms)
    step = cell_m * scale_a
    fa, fb = frames.get(floor_name), frames.get(other_name)
    registered = bool(fa and fa.get("ok") and fb and fb.get("ok"))
    cells = []
    y = y0 + step / 2
    while y < y1:
        x = x0 + step / 2
        while x < x1:
            if any(r.covers(Point(x, y)) for r in rooms):
                if registered:
                    hx, hy = registration.to_house(fa, x, y)
                    there = registration.from_house(fb, hx, hy)
                else:
                    there = (x / scale_a * scale_b, y / scale_a * scale_b)
                a = _floor_bias(layout, floor_name, (x, y))
                b = _floor_bias(layout, other_name, there)
                cells.append([round(x, 1), round(y, 1), round(a / b, 4) if b > 0 else 1.0])
            x += step
        y += step
    ratios = [c[2] for c in cells] or [1.0]
    return {"cell_px": step, "registered": registered, "cells": cells, "min": min(ratios), "max": max(ratios)}


def _proximity_weighted_scores(scores, nearest_by_floor, weight, blend="gated", stand_in_by_floor=None):
    """Scale each solved floor's confidence by receiver proximity.

    ``prox`` for a floor is the nearest measured distance on ANY competing
    floor divided by this floor's own nearest, so the floor with the nearest
    receiver scores 1 and a floor whose closest receiver is twice as far
    scores 0.5. "gated" multiplies the confidence by
    ``(1 - weight) + weight * prox``; "geometric" takes the weighted
    geometric mean ``conf ** (1 - weight) * prox ** weight``, so a floor
    whose fit is poor (a fix a metre over a void, the no-go penalty applied)
    is not capped by that fit when its proxies are plainly the nearest. With
    one solved floor, an unusable distance, or weight 0, the scores pass
    through unchanged. A floor with no usable distance but a ``stand_in_by_floor``
    one (heard only by proxies whose "Use for floor choice" is off) is scored
    on that, capped at prox 1, but never sets the nearest for the others: a
    through-slab ceiling light must neither elect its floor for free nor mark
    down the floor the thing is on. Distances are the raw slants (metres) the candidate
    ranking already uses, so a through-slab reading directly below a thing
    counts against the floor below it just as it did in the old
    nearest-receiver election - but now as one weighted term inside the fit
    competition, behind the same margin and dwell, rather than as the whole
    answer.
    """
    if not scores or not weight or weight <= 0:
        return dict(scores)
    usable = {
        f: float(d) for f, d in nearest_by_floor.items()
        if f in scores and isinstance(d, (int, float)) and not isinstance(d, bool)
        and d > 0 and math.isfinite(d)
    }
    stand_in = {
        f: float(d) for f, d in (stand_in_by_floor or {}).items()
        if f in scores and f not in usable and isinstance(d, (int, float)) and not isinstance(d, bool)
        and d > 0 and math.isfinite(d)
    }
    if not usable or len(usable) + len(stand_in) < 2:
        return dict(scores)  # no voting baseline: stand-ins never set one
    best = min(usable.values())
    out = {}
    for floor, conf in scores.items():
        d = usable.get(floor, stand_in.get(floor))
        prox = min(1.0, best / d) if d else 1.0
        if blend == "geometric":
            out[floor] = (max(conf, 0.0) ** (1.0 - weight)) * (prox ** weight)
        else:
            out[floor] = conf * ((1.0 - weight) + weight * prox)
    return out


def _update_floor_probabilities(entity, scores, valid_floors=None, now=None):
    """Fold this cycle's per-floor confidences into smoothed probabilities.

    Each floor's probability moves 1-FLOOR_PROB_SMOOTHING of the way toward
    its share of this cycle's total confidence; floors with no data this
    cycle decay toward zero and are dropped once negligible, so the dict
    cannot grow unbounded. Floors no longer present in the data file
    (renamed/deleted) are dropped immediately — a ghost name must not hold
    probability mass nor appear in the published election. Returns a
    normalized copy.
    """
    probs = _floor_probability.setdefault(entity, {})
    now = time.time() if now is None else now
    # No history (new, or just reset): the step is a whole one, as tuned.
    keep = _step_weight(FLOOR_PROB_SMOOTHING, _floor_probability_at.get(entity) if probs else None, now)
    _floor_probability_at[entity] = now
    if valid_floors is not None:
        for floor in [f for f in probs if f not in valid_floors]:
            del probs[floor]
    total = sum(scores.values())
    for floor in set(probs) | set(scores):
        target = (scores.get(floor, 0.0) / total) if total > 0 else 0.0
        probs[floor] = keep * probs.get(floor, 0.0) + (1.0 - keep) * target
    for floor in [f for f, p in probs.items() if p < 0.01]:
        del probs[floor]
    norm = sum(probs.values())
    if norm > 0:
        for floor in probs:
            probs[floor] /= norm
    return dict(probs)


def _floor_held_by_door(entity, floor):
    """Whether the thing is still in the room it was shut in on this floor (see _shut_in)."""
    return floor is not None and tuple(_shut_in.get(entity) or ())[:2] == (floor, (_zone_state.get(entity) or {}).get("zone"))


def _door_let_out(entity, floor, scores, now):
    """Let a thing out of the room it was shut in when another floor's raw score began leading
    its own after the door shut, within DOOR_OUT_START_S, and has led every cycle since for
    DOOR_OUT_LEAD_S: it left as the door closed. A lead that began before the shutting is the
    floor below reading a cat on the bed, as it did with the door open: that keeps it in."""
    mine = (scores or {}).get(floor)
    if mine is None or not any(v > mine for f, v in scores.items() if f != floor):
        _behind_since.pop(entity, None)
    elif (_behind_since.get(entity) or (None,))[0] != floor:
        _behind_since[entity] = (floor, now)
    shut, behind = _shut_in.get(entity), _behind_since.get(entity)
    if (shut and len(shut) > 2 and isinstance(shut[2], (int, float)) and shut[0] == floor and behind
            and behind[0] == floor and shut[2] <= behind[1] <= shut[2] + DOOR_OUT_START_S
            and now - behind[1] >= DOOR_OUT_LEAD_S):
        _let_out[entity] = _shut_in.pop(entity)


def _elect_floor(probs, incumbent, solved, challenge, now=None,
                 switch_secs=FLOOR_SWITCH_SECS, margin=FLOOR_SWITCH_MARGIN, scores=None, held=False, shut_in=False):
    """Pick the floor to publish. Returns (floor, challenge_state).

    The caller guarantees the incumbent is either solved this cycle or None
    (a dark incumbent is handled by the grace hold upstream, and one dark
    beyond the grace loses its standing entirely — incumbency is never
    transferred by forfeit, it lapses).

    A solved incumbent only loses to a challenger that leads its probability
    by ``margin`` continuously for ``switch_secs`` of wall-clock time
    (challenge_state carries the challenge's start between cycles; a cycle
    where the lead lapses ends the challenge). The margin filters share
    noise, the dwell filters geometry flukes, and together they cannot
    permanently dead-band a genuinely better floor the way a large margin
    alone would — floor flapping was the disease (issue #94), a stuck wrong
    floor must not be the cure. Wall clock rather than cycles because the
    update interval is configurable: "three cycles" meant 30 s at one
    setting and 3 s at another.

    ``scores`` are this cycle's raw floor scores. The probabilities are
    smoothed, so one bad cycle (a floor scoring 0) leaves the challenger ahead
    for many cycles after the scores have recovered: the switch only happens on
    a cycle whose scores also put the challenger ahead (the dwell keeps running
    meanwhile, so a real move that scores noisily still gets there).

    ``held``: the thing is still and its room is locked. A lead under the
    margin then has to last FLOOR_HELD_LEAD_S, not minutes: a cat on the
    catwalk, heard by the receivers below it, lost its floor to a 0.01 lead
    every few minutes. A lead over the margin still wins as before, moving
    releases the lock, and a room locked on the wrong floor is still left
    in the end.

    ``shut_in``: the thing is shut in a room on the incumbent floor. A lead
    under the margin never wins, however long it lasts (Meg, on Eilee's bed
    over the Sewing Room proxy, lost his floor to a +0.1 lead held 10 minutes).
    """
    now = time.time() if now is None else now
    contenders = {f: p for f, p in probs.items() if f in solved}
    if not contenders:
        return None, None
    best = max(contenders, key=contenders.get)
    if incumbent is None or incumbent not in contenders:
        return best, None  # no standing incumbent: adopt the best immediately
    lead = contenders[best] - contenders[incumbent]
    if best == incumbent or lead <= 0:
        return incumbent, None
    mine = challenge if challenge and challenge.get("floor") == best else {}
    # A lead under the margin that never lapses still wins in the end: David's
    # phone led the kitchen floor by 0.06 against a 0.15 margin for ten minutes.
    # "led" is how long the incumbent has been behind anyone, so two challengers
    # trading first place cannot keep restarting it.
    led = (challenge or {}).get("led", now)
    lasting = not shut_in and now - led >= max(FLOOR_LASTING_LEAD_MIN_S, FLOOR_LASTING_LEAD_X * switch_secs)
    agree = not (scores and scores.get(best, 0.0) <= scores.get(incumbent, 0.0))
    if lead < margin:
        if lasting and agree and not (held and now - led < FLOOR_HELD_LEAD_S):
            return best, None
        return incumbent, {"floor": best, "led": led}  # no "since": not a margin challenge
    since = mine.get("since", now)
    if (lasting or now - since >= switch_secs) and agree:
        return best, None
    return incumbent, {"floor": best, "since": since, "led": led}


# --- Zone election ------------------------------------------------------------
ZONE_SAMPLE_ANGLES = np.linspace(0.0, 2.0 * np.pi, 8, endpoint=False)
ZONE_SAMPLE_CENTER_WEIGHT = 0.4  # the rest is spread over the 1-sigma ring


def _covariance_samples(center, cov, scale=None):
    """Weighted (x, y, w) samples: the centre plus eight points on the
    1-sigma error ellipse of a 2x2 position covariance (pixels^2).

    Not a Gaussian quadrature - a cheap, deterministic stand-in for "how much
    of the position's uncertainty lies in each zone", which is all the zone
    election needs. Falls back to the centre alone when the covariance is
    unusable.
    """
    x0, y0 = float(center[0]), float(center[1])
    samples = [(x0, y0, ZONE_SAMPLE_CENTER_WEIGHT)]
    try:
        vals, vecs = np.linalg.eigh(np.asarray(cov, dtype=float).reshape(2, 2))
    except (np.linalg.LinAlgError, ValueError, TypeError):
        return [(x0, y0, 1.0)]
    if not np.all(np.isfinite(vals)) or not np.all(np.isfinite(vecs)):
        return [(x0, y0, 1.0)]
    a, b = np.sqrt(np.clip(vals, 0.0, None))
    u, v = vecs[:, 0], vecs[:, 1]
    w = (1.0 - ZONE_SAMPLE_CENTER_WEIGHT) / len(ZONE_SAMPLE_ANGLES)
    for th in ZONE_SAMPLE_ANGLES:
        c, s = math.cos(th), math.sin(th)
        samples.append((x0 + c * a * u[0] + s * b * v[0], y0 + c * a * u[1] + s * b * v[1], w))
    return samples


def _zone_membership(zone_polys, samples):
    """zone_id -> share of sample weight in (or, failing that, nearest to)
    each allowed zone. No-go zones never receive membership."""
    shares = {}
    if isinstance(zone_polys, _FloorZones):
        # One vectorised covers (and, for points outside every zone, one
        # distance) over zones x samples, instead of a Python shapely call per
        # pair: up to nine samples times every room, per thing per cycle.
        ids, geoms = zone_polys.allowed_ids, zone_polys.allowed_geoms
        if not ids or not samples:
            return {}
        pts = shapely.points([(x, y) for x, y, _w in samples])
        covered = shapely.covers(geoms[:, None], pts[None, :])
        inside = covered.any(axis=0)
        pick = np.argmax(covered, axis=0)  # the first covering zone, as below
        if not inside.all():
            outside = np.flatnonzero(~inside)
            pick[outside] = np.argmin(shapely.distance(geoms[:, None], pts[outside][None, :]), axis=0)
        for i, (_x, _y, w) in enumerate(samples):
            zid = ids[int(pick[i])]
            shares[zid] = shares.get(zid, 0.0) + w
        total = sum(shares.values())
        return {z: v / total for z, v in shares.items()} if total > 0 else {}
    allowed = [(zid, poly) for zid, poly, _b, no_go in zone_polys if not no_go]
    if not allowed:
        return {}
    for x, y, w in samples:
        pt = Point(x, y)
        hit = None
        for zid, poly in allowed:
            if poly.covers(pt):
                hit = zid
                break
        if hit is None:
            hit = min(allowed, key=lambda zp: zp[1].distance(pt))[0]
        shares[hit] = shares.get(hit, 0.0) + w
    total = sum(shares.values())
    return {z: s / total for z, s in shares.items()} if total > 0 else {}


def _habit_zone(floor_name, zone):
    """Rooms of the same name on two floors are two places."""
    return f"{floor_name}|{zone}"


_door_seen: dict[str, tuple] = {}  # door entity -> (state last cycle, last_changed then, close earns grace)


def _closed_rooms(hass, zone_polys, layout, now):
    """The zones whose door has read closed for door_entry_grace_secs: no thing outside one moves in.

    The grace is for a real close: the door read open, or closed and then changed again (open and
    shut between cycles), on the cycle before. A door that comes back closed from unavailable or
    unknown, or is closed when Sextant starts (every HA restart does both), closes its room at once."""
    grace, out = _tuning(layout, "door_entry_grace_secs"), set()
    for zid, door in (getattr(zone_polys, "doors", None) or {}).items():
        st = hass.states.get(door)
        if st is None:
            _door_seen.pop(door, None)
            continue
        closed, changed = rooms_mod.door_closed(st.state), st.last_changed.timestamp()
        prev = _door_seen.get(door)
        if prev is not None and prev[1] == changed:
            earns = prev[2]
        else:  # a cover's opening/closing counts as open; only unavailable/unknown is no sighting
            earns = prev is not None and str(prev[0]).lower() not in ("unavailable", "unknown", "none", "") and (
                rooms_mod.door_closed(prev[0]) is not True or bool(closed))
        _door_seen[door] = (st.state, changed, earns)
        if closed and (not earns or now - changed >= grace):
            out.add(zid)
    return out


def _companion_rooms(hass, layout, entity, floor_name, now):
    """The rooms on this floor where another thing of this thing's person is placed now, each
    one that locates them, is carried (not charging, a watch worn) and is not Outside. A closed door does not
    keep a phone out of the room its owner's watch already made it into: a phone placed late,
    after the door's entry grace, was held outside the bedroom its owner was in. People only:
    a cat is read through walls."""
    owners = layout.get("thing_owners") or {}
    classes = layout.get("thing_classes") or {}
    person = owners.get(entity)
    if (not isinstance(person, str) or classes.get(entity) in rooms_mod.PET_CLASSES
            or not persons_mod.locates_owner(layout, entity, classes.get(entity)) or not _carried(hass, layout, entity)):
        return set()
    fresh = _tuning(layout, "stale_after_secs")
    out = set()
    for other, owner in owners.items():
        st = _zone_state.get(other)
        if (other != entity and owner == person and st is not None and st["floor"] == floor_name
                and st["zone"] is not None and not st.get("entering")
                and not (_outside_state.get(other) or {}).get("outside")
                and now - (st.get("probs_at") or 0) <= fresh
                and classes.get(other) not in rooms_mod.PET_CLASSES
                and persons_mod.locates_owner(layout, other, classes.get(other))
                and _carried(hass, layout, other)):
            out.add(st["zone"])
    return out


def _doors_shut(hass, zone_polys):
    """{zone: when seen shut} for the zones whose door reads closed now, grace or not: who is
    inside is decided when it shuts. The door's last_changed when its shutting was seen; False
    for a door found closed at start or back from unavailable (see _closed_rooms, which runs
    first): nobody saw who was inside then."""
    return {zid: st.last_changed.timestamp() if (_door_seen.get(door) or (None, None, False))[2] else False
            for zid, door in (getattr(zone_polys, "doors", None) or {}).items()
            if (st := hass.states.get(door)) is not None and rooms_mod.door_closed(st.state)}


def _elect_zone(entity, floor_name, instant_zone, point, kf_state, zone_polys, scale, layout, now=None, hold=False, anchor_point=None, closed=(), new_floor=False, doors_shut=None, still=False):
    """The zone to PUBLISH for a thing this cycle. Returns
    (zone, locked, speed_m_s).

    Floors already had hysteresis; zones were assigned point-wise every
    cycle, so a thing resting near a boundary toggled with every fit.
    Three mechanisms, all tunable (TUNING_SPEC, sextant.set_tuning):

    1. Membership probability. The published point's zone is not a yes/no:
       samples on the Kalman filter's 1-sigma error ellipse are attributed
       to zones, giving a share per zone, smoothed over cycles (EMA).
    2. Margin and dwell. The incumbent zone holds until a challenger leads
       its smoothed share by zone_switch_margin continuously for
       zone_switch_secs of wall clock.
       A room in ``closed`` (its door shut past the grace) is no challenger:
       the strongest open room challenges instead. The first pick after a
       restart is not held back; after a floor change the room is unknown
       until an open room has evidence.
    3. Stationary lock. When the filter's speed stays under stationary_speed
       for stationary_secs, the thing is on a table and the zone locks -
       but only a zone it has EARNED: held for stationary_secs already, and
       still the best-supported zone at that moment. Locking whatever was
       elected first froze a guess: after a restart the first cycle's room
       is one noisy fit, and a watch on a couch a metre from three room
       edges was locked into the foyer that way.
       The lock releases when the point sits more than zone_unlock_margin
       metres outside the locked zone for zone_unlock_secs (the time
       already spent away then counts toward the dwell, so the switch
       follows at once), when the thing is clearly moving again for
       stationary_secs, or when the locked zone has all but lost the
       evidence (under ZONE_OUTVOTED_SHARE of it) for twice
       zone_unlock_secs - a lock is there to hold through jitter, not to
       outlast the thing being somewhere else.

    nearest_zone stays instantaneous for automations that want the raw
    answer, and zone_raw in the API carries the point's own zone. Turning
    zone_hysteresis off publishes zone_raw as before.
    """
    now = time.time() if now is None else now
    valid = {zid for zid, _p, _b, no_go in zone_polys if not no_go}
    if not _tuning(layout, "zone_hysteresis") or not valid:
        _zone_state.pop(entity, None)
        _shut_in.pop(entity, None)
        return instant_zone, False, None

    st = _zone_state.get(entity)
    # Come up or down the stairs, not a first sighting (the caller has usually dropped the old state already).
    new_floor = new_floor or (st is not None and st["floor"] != floor_name)
    if st is None or new_floor or (st["zone"] is not None and st["zone"] not in valid):
        st = _zone_state[entity] = _new_zone_state(floor_name, now)
    if new_floor:
        st["entering"] = True   # kept until an open room wins the first pick

    # 1. Membership, smoothed.
    center = (point.x, point.y) if isinstance(point, Point) else (point[0], point[1])
    speed = None
    if kf_state is not None and kf_state.get("floor") == floor_name:
        samples = _covariance_samples(center, kf_state["P"][:2, :2])
        if isinstance(scale, (int, float)) and scale > 0:
            speed = math.hypot(float(kf_state["x"][2]), float(kf_state["x"][3])) / scale
    else:
        samples = [(center[0], center[1], 1.0)]
    shares = _zone_membership(zone_polys, samples)
    if not shares and instant_zone in valid:
        shares = {instant_zone: 1.0}
    alpha = _step_weight(_tuning(layout, "zone_prob_smoothing"), st.get("probs_at") if st["probs"] else None, now)
    st["probs_at"] = now
    probs = st["probs"]
    for z in set(probs) | set(shares):
        probs[z] = alpha * probs.get(z, 0.0) + (1.0 - alpha) * shares.get(z, 0.0)
    for z in [z for z, p in probs.items() if p < 0.01 or z not in valid]:
        del probs[z]
    norm = sum(probs.values())
    if norm > 0:
        for z in probs:
            probs[z] /= norm

    # 3a. Stillness / motion clocks.
    if speed is not None:
        if speed < _tuning(layout, "stationary_speed"):
            st["still_since"] = st["still_since"] or now
            st["moving_since"] = None
        else:
            st["still_since"] = None
            st["moving_since"] = st["moving_since"] or now
    else:
        st["still_since"] = st["moving_since"] = None

    incumbent = st["zone"]
    # A thing in a room when its door shut is inside: it may always come back to
    # that room, and leaves it only on a long clear lead (door_leave_secs), so a
    # blip cannot put it outside a shut door. Kept apart from _zone_state, which
    # a floor blip drops; the door opening forgets it.
    # doors_shut, not closed: the entry grace must not leave a thing just shut in free to blip out.
    doors_shut = closed if doors_shut is None else doors_shut
    home = _shut_in.get(entity)
    if home is not None and home[0] == floor_name and home[1] not in doors_shut:
        _shut_in.pop(entity, None)
        home = None
    if incumbent is not None and incumbent in doors_shut and not st.get("entering"):
        # The door's last_changed: an opening and shutting between two cycles is a new shutting.
        at = doors_shut.get(incumbent) if isinstance(doors_shut, dict) else None
        at = at if isinstance(at, (int, float)) and not isinstance(at, bool) else None
        if _let_out.get(entity) != (floor_name, incumbent, at):
            _shut_in[entity] = home = (floor_name, incumbent, at)
    home = home[1] if home is not None and home[0] == floor_name else None
    closed = set(closed) - {home}
    if not probs:
        return (incumbent if incumbent is not None else instant_zone), False, speed
    best = max(probs, key=probs.get)
    if incumbent is None:
        if st.get("entering"):   # a thing arriving from another floor cannot walk into a shut room either
            best = max((z for z in probs if z not in closed), key=probs.get, default=None)
            if home in probs:   # nor out of the one it was shut in: back from a floor blip, it is still there
                best = home
            if best is None:   # only shut rooms have evidence: no room until an open one does,
                # or one shut unseen (see unseen below) has led alone for door_leave_secs
                lead = max((z for z in probs if z in doors_shut and isinstance(doors_shut, dict) and not doors_shut[z]),
                           key=probs.get, default=None)
                if lead is None or (st.get("unseen") or (None,))[0] != lead:
                    st["unseen"] = (lead, now)
                if lead is None or now - st["unseen"][1] < _tuning(layout, "door_leave_secs"):
                    return "unknown", False, speed
                best = lead
        st.update(zone=best, since=now, challenge=None, locked=False, away_since=None, entering=False)
        return best, False, speed
    # Anchored: the thing sits on a proxy (one reads it within anchor_max_m,
    # every other at least anchor_ratio farther, for anchor_secs), so its room
    # is that proxy's room - no smoothing lag, dwell or lock to wait out. Only
    # a proxy well inside its room, though: most are wall plugs, and one on a
    # shared wall anchors things on both sides of it. Replayed over 10 h of the
    # election log, an inset of 0.5 m published 11 moves ~32 s sooner with no
    # extra switch or bounce; 0.1 m added 33 bounces.
    # The proxy's own position, not the filtered point: the filter lags it and
    # a snap can move it. Before habit learning, so the room left gains nothing.
    inset = _tuning(layout, "zone_anchor_inset_m")
    if anchor_point is not None and inset > 0 and not hold and not still and incumbent != home and not _point_in_no_go(anchor_point, zone_polys):
        az = next((zid for zid, p, _b, no_go in zone_polys if not no_go and p.covers(anchor_point)), None)
        if az is not None and az != incumbent and az not in closed and _inset_m(zone_polys, az, anchor_point, scale) >= inset:
            st["probs"] = {az: 1.0}
            st.update(zone=az, since=now, challenge=None, locked=False,
                      still_since=None, away_since=None, outvoted_since=None)
            _habits_last[entity] = now
            return az, False, speed
    if best == incumbent and probs[best] >= HABIT_CONFIDENT_SHARE and not habits_mod.paused(layout, entity, now):
        habits_mod.learn(_habits, entity, _habit_zone(floor_name, incumbent), now, _habits_last.get(entity), _local_tz)
        _habits_step[entity] = (now, _habits_last.get(entity), _habit_zone(floor_name, incumbent))
    _habits_last[entity] = now
    # The tag's own accelerometer says it has not moved (_still_hold): it keeps
    # its room unless another leads for motion_hold_secs, since a collar that
    # only reports a hard shake says still through a gentle walk. The lock's
    # unlock clocks are dropped, so a long sit's noise does not unlock it.
    if still:
        st.update(away_since=None, outvoted_since=None)

    # 3b. Lock and unlock.
    stationary_secs = _tuning(layout, "stationary_secs")
    if (
        not st["locked"]
        and st["still_since"] is not None
        and now - st["still_since"] >= stationary_secs
        and now - st["since"] >= stationary_secs   # held long enough to mean something
        and best == incumbent                      # and the evidence still says so
        and now - st.get("born", now) >= _tuning(layout, "zone_lock_warmup_secs")  # not in the settling first minutes
    ):
        st["locked"] = True
        st["away_since"] = None
        st["outvoted_since"] = None
    challenge_since = None
    # A lead held while still (motion_hold_secs) goes on to its dwell when the collar next says moving,
    # rather than waiting on the lock's unlock clocks, which the still hold kept at zero.
    if st["locked"] and not still and not (st.get("challenge") or {}).get("still"):
        incumbent_poly = next((p for zid, p, _b, _n in zone_polys if zid == incumbent), None)
        margin_px = _tuning(layout, "zone_unlock_margin") * (scale if isinstance(scale, (int, float)) and scale > 0 else 1.0)
        pt = point if isinstance(point, Point) else Point(center)
        gap = None if incumbent_poly is None else incumbent_poly.distance(pt)
        away = gap is None or gap > margin_px

        # Starting and clearing the away clock on the same threshold makes a fix
        # that rests *at* the margin permanently unreleasable. A bag in the
        # laundry room solved 1.02 m from the foyer against a 1.00 m margin: the
        # clock started, then any cycle that wobbled a centimetre closer wiped
        # it, so the 30 s dwell never completed. The room sensor read foyer for
        # as long as the bag sat there, while the map drew it where it really
        # was. So coming back has to mean coming properly back, not merely
        # dipping under the line the clock started on.
        if away:
            st["away_since"] = st["away_since"] or now
        elif gap is not None and gap <= margin_px * ZONE_AWAY_RESET_FRACTION:
            st["away_since"] = None
        unlock_secs = _tuning(layout, "zone_unlock_secs")
        left_for_long = st["away_since"] is not None and now - st["away_since"] >= unlock_secs
        moving_for_long = st["moving_since"] is not None and now - st["moving_since"] >= stationary_secs
        # The evidence has all but abandoned the locked zone. Deliberately a
        # near-zero share rather than "another zone leads": a thing resting on
        # a boundary splits its evidence about evenly, and holding through
        # exactly that is what the lock is for.
        if probs.get(incumbent, 0.0) < ZONE_OUTVOTED_SHARE:
            st["outvoted_since"] = st["outvoted_since"] or now
        else:
            st["outvoted_since"] = None
        outvoted_for_long = st["outvoted_since"] is not None and now - st["outvoted_since"] >= 2 * unlock_secs
        if not left_for_long and not moving_for_long and not outvoted_for_long:
            st["challenge"] = None
            return incumbent, True, speed
        # Unlocked. Time already spent outside counts toward the dwell below.
        challenge_since = st["away_since"] or st["outvoted_since"]
        st.update(locked=False, still_since=None, away_since=None, outvoted_since=None)

    # 2. Margin and dwell. A far move (see far_move_margin) is held to more.
    # A shut room is no challenger, so the strongest open one challenges instead (after the lock
    # check above, so a thing kept out of a room does not earn a lock where it is kept).
    # A room whose shutting nobody saw (closed at start, back from unavailable) may be wrong either
    # way, so a long clear lead lets a thing in, as one lets a thing out.
    unseen = {z for z, seen in (doors_shut.items() if isinstance(doors_shut, dict) else ()) if not seen}
    best = max((z for z in probs if z == incumbent or z not in closed or z in unseen), key=probs.get, default=incumbent)
    margin, dwell = _tuning(layout, "zone_switch_margin"), _tuning(layout, "zone_switch_secs")
    if still:
        dwell = max(dwell, _tuning(layout, "motion_hold_secs"))
    if best != incumbent and _far_move(zone_polys, incumbent, best, scale):
        margin = max(margin, _tuning(layout, "far_move_margin"))
        dwell = max(dwell, _tuning(layout, "far_move_secs"))
    if best != incumbent and (incumbent == home or best in closed):
        dwell = max(dwell, _tuning(layout, "door_leave_secs"))
        challenge_since = None   # time away from the room is not a lead held
    if best != incumbent:
        # Where this thing usually is at this hour tips a close call, never a clear one.
        gain = habits_mod.gain_for(layout, entity, _tuning(layout, "habit_margin_gain"))
        if gain > 0 and not habits_mod.paused(layout, entity, now):
            shifted = max(0.05, margin + habits_mod.prior_shift(
                _habits, entity, _habit_zone(floor_name, incumbent), _habit_zone(floor_name, best), now, gain, _local_tz))
            margin = min(shifted, max(margin, 0.9))   # a habit never makes a unanimous challenger unable to win
    if best == incumbent or probs[best] - probs.get(incumbent, 0.0) < margin:
        st["challenge"] = None
        return incumbent, bool(st["locked"]), speed   # locked only while still: the subzone guard keeps its spot
    ch = st["challenge"]
    if ch and ch.get("zone") == best:
        since = ch["since"]
    else:
        since = challenge_since if challenge_since is not None else now
    if now - since >= dwell and not hold:
        st.update(zone=best, since=now, challenge=None, locked=False)
        return best, False, speed
    # hold: a floor challenge is running, so a switch here can only name a
    # room on a floor the thing is about to lose (the 16 s of "Catwalk" seen
    # on the way from the bedroom to the office below). The challenge keeps
    # its clock, so a challenge that lapses costs the room switch nothing.
    st["challenge"] = {"zone": best, "since": since, **({"still": True} if still else {})}
    return incumbent, bool(st["locked"]), speed


def _inset_m(zone_polys, zone, point, scale):
    """How far (m) the point sits inside the zone's outline; 0 outside it or without a scale."""
    poly = next((p for zid, p, _b, _n in zone_polys if zid == zone), None)
    if poly is None or not isinstance(scale, (int, float)) or scale <= 0:
        return 0.0
    pt = point if isinstance(point, Point) else Point(point[0], point[1])
    return poly.boundary.distance(pt) / scale if poly.covers(pt) else 0.0


def _far_move(zone_polys, a, b, scale):
    """Whether rooms a and b are NOT neighbours: outlines further apart than
    kpi.NEIGHBOUR_REACH_M, the same rule the far-move KPI counts by. Without a
    scale the question cannot be asked, and no move is far."""
    if not isinstance(scale, (int, float)) or scale <= 0 or a == b:
        return False
    polys = {zid: p for zid, p, _b, _n in zone_polys if zid in (a, b)}
    if len(polys) < 2:
        return False
    return polys[a].distance(polys[b]) > kpi.NEIGHBOUR_REACH_M * scale


# A proxy is only "clearly nearest" above this ratio to the runner-up.
SPOT_PROXY_MIN_RATIO = 1.25


def _spot_proxy_evidence(layout, proxies):
    """How strongly the proxies on a spot say the thing is on it, 0..1.

    ``proxies`` is the spot's own proxy or proxies (a couch with an outlet at
    each end). The distance term fades from 1 at spot_proxy_near_m to 0 at
    spot_proxy_far_m, so the nearest proxy three metres away says nothing.
    The ratio term needs every proxy NOT on the spot (any floor) to read
    farther: 0 when one is within SPOT_PROXY_MIN_RATIO, 1 from
    spot_proxy_ratio. The spot's proxies are not each other's rivals - two
    outlets on one couch both hearing a thing close is the point - so the
    evidence is the strongest of them.
    """
    if isinstance(proxies, str):
        proxies = (proxies,)
    if not proxies or not isinstance(layout, dict):
        return 0.0
    mine, others = [], []
    for floor in layout.get("floor") or []:
        for receiver in floor.get("receivers") or []:
            d = receiver.get("distance")
            if not isinstance(d, (int, float)) or isinstance(d, bool) or not d > 0 or not _solves(receiver):
                continue
            (mine if receiver.get("entity_id") in proxies else others).append(float(d))
    if not mine:
        return 0.0
    near = _tuning(layout, "spot_proxy_near_m")
    far = max(_tuning(layout, "spot_proxy_far_m"), near + 0.01)
    full = max(_tuning(layout, "spot_proxy_ratio"), SPOT_PROXY_MIN_RATIO + 0.01)
    best = 0.0
    for d in mine:
        by_distance = min(1.0, max(0.0, (far - d) / (far - near)))
        by_ratio = 1.0 if not others else min(1.0, max(0.0, (min(others) / d - SPOT_PROXY_MIN_RATIO) / (full - SPOT_PROXY_MIN_RATIO)))
        best = max(best, by_distance * by_ratio)
    return best


def _pin_positions():
    """slug -> (floor, x, y) for every location pin, in that floor's pixels."""
    return {f"mark:{m.get('id')}": (m.get("floor"), float(m.get("x", 0.0)), float(m.get("y", 0.0)))
            for m in _truth_marks if m.get("id") is not None}


def spot_pin_evidence(fp, floor_name, poly, pins=None, at=None, margin_px=0.0):
    """How much of a fingerprint fix came from pins inside this spot, 0..1.

    A fix is the weighted mean of its best matching references (weight
    1/(score+0.05)**2, see fingerprint.match), and a pin is a place the user
    pointed at. So the share of that weight sitting inside the spot says "the
    readings look like the times you said it was here" - evidence a proxy on
    the spot cannot give when the thing lying on it blocks that proxy (a cat
    on a couch reads the couch's own outlets twice too far).

    It only speaks for a thing whose fix is on or beside the spot (``at``,
    fading to nothing ``margin_px`` outside): pins of a class are shared, so
    a cat across the room still matches the pins on the couch, and without
    this it would be held on a couch it had left.
    """
    refs = (fp or {}).get("refs") or ()
    if not refs or poly is None:
        return 0.0
    near = 1.0
    if at is not None:
        away = poly.distance(Point(at[0], at[1]))
        near = 1.0 if away <= 0 else (max(0.0, 1.0 - away / margin_px) if margin_px > 0 else 0.0)
        if near <= 0:
            return 0.0
    if pins is None:
        pins = _pin_positions()
    inside = total = 0.0
    for slug, score in refs:
        try:
            w = 1.0 / (float(score) + 0.05) ** 2
        except (TypeError, ValueError):
            continue
        total += w
        at = pins.get(slug)
        if at and at[0] == floor_name and poly.contains(Point(at[1], at[2])):
            inside += w
    return (inside / total) * near if total > 0 else 0.0


def _spot_proxies(sub):
    """The proxies a spot names as sitting on it: ``proxy`` is one name or a list."""
    raw = sub.get("proxy")
    names = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return tuple(n for n in names if isinstance(n, str) and n)


def _spot_settings(layout, floor_name):
    """Spot name -> {"proxies", "enter_prob"} for the spots on a floor that set either."""
    out = {}
    floors = layout.get("floor") if isinstance(layout, dict) else None
    for floor in floors or []:
        if floor.get("name") != floor_name:
            continue
        for sub in floor.get("subzones") or []:
            enter = sub.get("enter_prob")
            enter = float(enter) if isinstance(enter, (int, float)) and not isinstance(enter, bool) and 0.05 <= enter <= 0.95 else None
            proxies = _spot_proxies(sub)
            if enter is not None or proxies:
                out[sub.get("entity_id")] = {"proxies": proxies, "enter_prob": enter}
    return out


def _subzone_membership(sub_polys, samples):
    """sub-zone id -> share of sample weight inside it; samples in no
    sub-zone count toward "unknown". Unlike zones, sub-zones do not tile the
    room, so a sample outside every one of them is evidence of NO sub-zone,
    never of the nearest."""
    shares = {}
    for x, y, w in samples:
        pt = Point(x, y)
        hit = next((sid for sid, _parent, poly in sub_polys if poly.covers(pt)), "unknown")
        shares[hit] = shares.get(hit, 0.0) + w
    total = sum(shares.values())
    return {s: v / total for s, v in shares.items()} if total > 0 else {}


ANCHOR_CONF = 0.9   # an anchored fix is as sure as a fix gets


def _floor_receivers(layout, floor_name):
    floors = layout.get("floor") if isinstance(layout, dict) else None
    for floor in floors or []:
        if isinstance(floor, dict) and floor.get("name") == floor_name:
            return floor.get("receivers") or []
    return []


def _elect_anchor(entity, floor_name, receivers, layout, now=None):
    """The proxy this thing sits on, if any: {"slug", "x", "y"} or None.

    Trilateration is a compromise between every proxy's range, so a watch
    20 cm from one proxy still lands a metre or two away when the farther
    proxies read a little short. When ONE proxy reads the thing inside
    anchor_max_m and every other proxy reads it at least anchor_ratio times
    farther, the thing is on that proxy: after anchor_secs of that the fix
    becomes the proxy's own position. The anchor holds until that proxy's
    reading opens past anchor_release_m (or vanishes) for anchor_secs, or
    another proxy earns the anchor instead. A stationary phone on the
    counter, the keys on the hook by their proxy, the watch on the bedside
    table: exactly the things sub-zones exist for.
    """
    max_m = _tuning(layout, "anchor_max_m")
    if not max_m or max_m <= 0:
        _anchor_state.pop(entity, None)
        return None
    now = time.time() if now is None else now
    ratio = _tuning(layout, "anchor_ratio")
    dwell = _tuning(layout, "anchor_secs")
    release_m = _tuning(layout, "anchor_release_m")
    ranked = []
    by_slug = {}
    for rx in receivers:
        d = rx.get("distance")
        cords = rx.get("cords") or {}
        if not isinstance(d, (int, float)) or isinstance(d, bool) or not d > 0 or cords.get("x") is None or not _solves(rx):
            continue
        ranked.append((float(d), rx))
        by_slug[rx.get("entity_id")] = (float(d), rx)
    ranked.sort(key=lambda t: t[0])
    candidate = None
    if ranked and ranked[0][0] <= max_m and (len(ranked) < 2 or ranked[0][0] * ratio <= ranked[1][0]):
        candidate = ranked[0][1]
    st = _anchor_state.get(entity)
    if st is not None and st.get("floor") != floor_name:
        st = None
        _anchor_state.pop(entity, None)

    def _place(rx):
        return {"slug": rx.get("entity_id"), "x": float(rx["cords"]["x"]), "y": float(rx["cords"]["y"])}

    if st is None:
        # Not anchored: a candidate must persist for the dwell.
        if candidate is None:
            _anchor_state.pop(entity, None)
            return None
        slug = candidate.get("entity_id")
        pending = _anchor_state.get(entity, {}).get("pending")
        if pending is None or pending[0] != slug:
            _anchor_state[entity] = {"floor": floor_name, "slug": None, "since": None, "pending": (slug, now)}
            return None if dwell > 0 else _adopt_anchor(entity, floor_name, candidate, now)
        if now - pending[1] >= dwell:
            return _adopt_anchor(entity, floor_name, candidate, now)
        return None

    if st.get("slug") is None:
        # pending state stored under st (floor matched)
        if candidate is None:
            _anchor_state.pop(entity, None)
            return None
        slug = candidate.get("entity_id")
        pending = st.get("pending")
        if pending is None or pending[0] != slug:
            st["pending"] = (slug, now)
            return None
        if now - pending[1] >= dwell:
            return _adopt_anchor(entity, floor_name, candidate, now)
        return None

    # Anchored. Another proxy earning the anchor takes it over at once.
    if candidate is not None and candidate.get("entity_id") != st["slug"]:
        return _adopt_anchor(entity, floor_name, candidate, now)
    current = by_slug.get(st["slug"])
    # A near-only proxy (near_only_m) with no reading has no say: let go now
    # rather than hold the thing on it through the release dwell.
    if current is None and any(rx.get("entity_id") == st["slug"] and rx.get("near_only_m") for rx in receivers):
        _anchor_state.pop(entity, None)
        return None
    # Another proxy reading it clearly closer (10%) means it is not on this
    # one, however near this one reads. A near-tie neither starts the release
    # clock nor stops one already running: readings jittering around equal
    # must not hold a beaten anchor forever.
    rival = next((d for d, rx in ranked if rx.get("entity_id") != st["slug"]), None)
    beaten = current is not None and rival is not None and rival * 1.1 < current[0]
    tied = current is not None and rival is not None and not beaten and rival < current[0] * 1.1
    # Only a clock a rival started survives a tie; one the release distance started does not.
    if current is not None and current[0] <= release_m and not beaten and not (tied and st.get("away_since") and st.get("away_beaten")):
        st["away_since"] = None
        return _place(current[1])
    # Reading gone, opened past the release distance, or beaten: let go after the dwell.
    if not st.get("away_since"):
        st["away_since"], st["away_beaten"] = now, beaten
    if now - st["away_since"] >= dwell:
        _anchor_state.pop(entity, None)
        return None
    if current is not None:
        return _place(current[1])
    # No reading at all: hold the last known position of the anchor.
    return {"slug": st["slug"], "x": st["x"], "y": st["y"]}


def _adopt_anchor(entity, floor_name, rx, now):
    _anchor_state[entity] = {
        "floor": floor_name, "slug": rx.get("entity_id"), "since": now, "pending": None, "away_since": None,
        "x": float(rx["cords"]["x"]), "y": float(rx["cords"]["y"]),
    }
    return {"slug": rx.get("entity_id"), "x": float(rx["cords"]["x"]), "y": float(rx["cords"]["y"])}


def _subzone_probs(entity):
    """The thing's smoothed sub-zone shares for the telemetry payload, or None."""
    st = _subzone_state.get(entity)
    probs = st.get("probs") if isinstance(st, dict) else None
    if not probs:
        return None
    return {name: round(p, 3) for name, p in probs.items()}


def _elect_subzone(entity, floor_name, zone, zone_locked, point, kf_state, sub_polys, scale, layout, now=None, fp=None):
    """The (sub_zone, parent_zone) pair to publish. parent_zone is always the
    elected main zone; sub_zone is one of its sub-zones or "unknown".

    Sub-zones are a couch, a desk, a key hook: a metre or two across, which
    is the size of the positioning error itself, so a strict point-in-polygon
    test flickered. This is the zone election scaled down:

    1. Membership: the fix's 1-sigma error ellipse is sampled and the share
       inside each sub-zone smoothed over cycles; entering needs a share of
       subzone_enter_prob, and a sample in no sub-zone is evidence of none.
    2. Hysteresis on the way out: an occupied sub-zone is only left once the
       fix sits more than subzone_unlock_margin metres outside its polygon
       (or another sub-zone clearly wins).
    3. Dwell: any change must persist for subzone_switch_secs, wall clock.
    4. The zone lock carries over: a thing the zone election holds still
       (the phone on the table) keeps its sub-zone too.

    A spot restricted to certain classes (spot_classes) is not a candidate for
    a thing of any other class at all, so a cat's bed never competes for a
    phone and the phone's own spots are judged without it.
    """
    now = time.time() if now is None else now
    cls = thing_class(layout, entity)
    polys = [(sid, parent, poly) for sid, parent, poly, allowed in sub_polys
             if parent == zone and spot_accepts(allowed, cls)]
    st = _subzone_state.get(entity)
    if st is None or st.get("floor") != floor_name or st.get("zone") != zone:
        st = _subzone_state[entity] = _new_subzone_state(floor_name, zone, now)
    if not polys:
        if st["value"] != ("unknown", zone):
            st["since"] = now
        st["value"], st["pending"] = ("unknown", zone), None
        return st["value"]
    center = (point.x, point.y) if isinstance(point, Point) else (float(point[0]), float(point[1]))
    if kf_state is not None and kf_state.get("floor") == floor_name:
        samples = _covariance_samples(center, kf_state["P"][:2, :2])
    else:
        samples = [(center[0], center[1], 1.0)]
    shares = _subzone_membership(polys, samples)
    # A proxy on the spot is evidence of its own, as strong as it is: it lifts
    # the spot's share to at least that, taking the rest proportionally.
    settings = _spot_settings(layout, floor_name)
    pins = _pin_positions() if fp else None
    margin_px = _tuning(layout, "subzone_unlock_margin") * (scale if isinstance(scale, (int, float)) and scale > 0 else 0.0)
    # Pins reach as far as the lock does: a watch on a bedside table sits one
    # to two metres off its own spot, and its pins are what get it back on.
    pin_reach_px = _tuning(layout, "subzone_lock_release_m") * (scale if isinstance(scale, (int, float)) and scale > 0 else 0.0)
    for sid, _parent, _poly in polys:
        p = _spot_proxy_evidence(layout, (settings.get(sid) or {}).get("proxies"))
        # Pins on the spot are evidence of their own, for a thing that is
        # there or just beside it (see spot_pin_evidence).
        if pins:
            p = max(p, spot_pin_evidence(fp, floor_name, _poly, pins, at=center, margin_px=pin_reach_px))
        old = shares.get(sid, 0.0)
        if p > old:
            keep = (1.0 - p) / (1.0 - old) if old < 1.0 else 0.0
            shares = {s: v * keep for s, v in shares.items()}
            shares[sid] = p
    alpha = _step_weight(_tuning(layout, "zone_prob_smoothing"), st.get("probs_at") if st["probs"] else None, now)
    st["probs_at"] = now
    probs = st["probs"]
    for s in set(probs) | set(shares):
        probs[s] = alpha * probs.get(s, 0.0) + (1.0 - alpha) * shares.get(s, 0.0)
    for s in [s for s, p in probs.items() if p < 0.01]:
        del probs[s]
    default_enter = _tuning(layout, "subzone_enter_prob")

    def enter_for(sid):
        own = (settings.get(sid) or {}).get("enter_prob")
        return default_enter if own is None else own

    current = st["value"][0]
    contenders = {s: p for s, p in probs.items() if s != "unknown"}
    best = max(contenders, key=contenders.get) if contenders else None

    cur_poly = next((poly for sid, _p, poly in polys if sid == current), None) if current != "unknown" else None
    away_px = cur_poly.distance(Point(*center)) if cur_poly is not None else None
    still_near = away_px is not None and away_px <= margin_px
    release_px = _tuning(layout, "subzone_lock_release_m") * (scale if isinstance(scale, (int, float)) and scale > 0 else 0.0)
    # A fix sitting inside ANOTHER spot is not a wander: two bedside tables
    # 1.8 m apart are both within the release distance, so Sam's phone
    # stayed on Alex's table all night (2026-11-06).
    on_other = any(poly.contains(Point(*center)) for sid, _p, poly in polys if sid != current)
    if current != "unknown" and zone_locked and away_px is not None and away_px <= release_px and not on_other:
        st["pending"] = None
        # A still thing stays on its couch / table / hook: its fix wanders
        # about while it lies there and the spot is often smaller than that
        # wander. Only a fix well away (subzone_lock_release_m) means it has
        # really left - the room lock holds the ROOM, and a cat that crossed
        # the room is not on the couch any more.
        return st["value"]

    if current != "unknown":
        if cur_poly is None:
            candidate = ("unknown", zone)  # the sub-zone was deleted or renamed
        else:
            if best is not None and best != current and contenders[best] >= enter_for(best) and contenders[best] > probs.get(current, 0.0):
                candidate = (best, zone)
            elif still_near or probs.get(current, 0.0) >= enter_for(current):
                candidate = st["value"]
            else:
                candidate = ("unknown", zone)
    else:
        # Each spot against its own threshold: the best one that clears it.
        cleared = {s: p for s, p in contenders.items() if p >= enter_for(s)}
        best = max(cleared, key=cleared.get) if cleared else None
        candidate = (best, zone) if best is not None else ("unknown", zone)

    if candidate == st["value"]:
        st["pending"] = None
        return candidate
    pending = st["pending"]
    if pending is None or pending[0] != candidate:
        st["pending"] = (candidate, now)
        return st["value"]
    if now - pending[1] >= _tuning(layout, "subzone_switch_secs"):
        st["value"], st["pending"], st["since"] = candidate, None, now
        return candidate
    return st["value"]


# Compiled zone/sub-zone polygons for a floor, keyed by (cache kind, floor_name)
# -> (layout_version, [result tuples]). A zone's geometry only changes when the
# user edits and saves the floorplan (get_layout_version bumps then), yet
# every position update for every tracked device used to rebuild every zone's
# shapely Polygon from scratch — repeatedly, since the solve step,
# find_zone_for_point, find_nearest_zone and find_sub_zone_for_point each
# called this independently in the same cycle. Caching against the layout
# version means a floor's polygons are compiled once per edit, not once per
# (device x lookup) per cycle.
_ZONE_POLY_CACHE_KEY = "sextant_zone_polygon_cache"


def _zone_poly_cache(hass) -> dict:
    return hass.data.setdefault(_ZONE_POLY_CACHE_KEY, {})


def _geometry_array(geoms):
    """A 1-D object array of shapely geometries (built element-wise: numpy
    would otherwise try to unpack the geometries as sequences)."""
    arr = np.empty(len(geoms), dtype=object)
    for i, geom in enumerate(geoms):
        arr[i] = geom
    return arr


# How far back inside the unlock margin a fix has to come before the "it has
# left the locked zone" clock is wiped. Half, so that starting and stopping the
# clock are different thresholds and a fix resting on the margin resolves one
# way or the other instead of stalling forever. See _elect_zone.
ZONE_AWAY_RESET_FRACTION = 0.5
# A locked zone holding less than this share of the smoothed membership
# evidence has been left, whatever the distance margin says (see _elect_zone).
ZONE_OUTVOTED_SHARE = 0.1


def _snap_geometry(zone_polys):
    """(valid, nogo_union) for snap_point_into_zones: the allowed-space union
    with the (grown) no-go union carved out of it, or None for either when the
    floor has none of that kind."""
    allowed = [polygon for _zone_id, polygon, _buffer_size, no_go in zone_polys if not no_go]
    nogo = [polygon for _zone_id, polygon, _buffer_size, no_go in zone_polys if no_go]
    nogo_union = unary_union(nogo) if nogo else None
    if nogo_union is not None and nogo_union.is_empty:
        nogo_union = None
    valid = None
    if allowed:
        valid = unary_union(allowed)
        if nogo_union is not None:
            # Grow-and-subtract: the snap target's boundary ends up
            # NO_GO_SNAP_MARGIN_PX outside the dead space, so the snapped point
            # is not still read as inside it by the boundary-inclusive tests.
            valid = valid.difference(nogo_union.buffer(NO_GO_SNAP_MARGIN_PX))
        if valid.is_empty:
            valid = None
    return valid, nogo_union


class _FloorZones(list):
    """A floor's (zone_id, polygon, buffer_size, no_go) tuples, plus the
    geometry the per-cycle lookups derive from them, built once per layout
    version rather than once per lookup.

    Profiling a 21-room house put the three lookups at 26 ms
    (find_zone_for_point: a buffer() ring around every zone the point was not
    in), 15 ms (snap_point_into_zones: the allowed union minus the no-go
    union) and 11 ms (find_nearest_zone: one distance call per zone) per
    call, several times per thing per cycle, all on the event loop. The
    rings, the unions and the arrays below are the same for every lookup
    until the floorplan is edited, so they live with the tuples in the
    version-keyed cache, and the predicates run as one vectorised shapely
    call over the floor instead of one Python call per zone.
    """

    __slots__ = ("allowed_ids", "allowed_geoms", "allowed_rings", "allowed_boundaries", "snap", "snap_own", "snap_nogo_grown", "doors")

    def __init__(self, tuples):
        super().__init__(tuples)
        self.allowed_ids = [zone_id for zone_id, _polygon, _buffer_size, no_go in self if not no_go]
        allowed = [polygon for _zone_id, polygon, _buffer_size, no_go in self if not no_go]
        self.allowed_geoms = _geometry_array(allowed)
        self.allowed_rings = _geometry_array([
            polygon.buffer(buffer_size)
            for _zone_id, polygon, buffer_size, no_go in self if not no_go
        ])
        # boundary works for Polygon and MultiPolygon alike.
        self.allowed_boundaries = _geometry_array([polygon.boundary for polygon in allowed])
        self.snap = _snap_geometry(self)
        # _preferred_snap_target's per-zone results and the grown no-go union,
        # filled on first use (most floors never need them).
        self.snap_own = {}
        self.snap_nogo_grown = None


def _floor_zone_polygons(hass, data, entity, floor_name):
    """(zone entity_id, polygon, buffer_size, no_go) tuples for the floor.

    no_go marks a zone a thing can't be in (issue #60). Callers keep no-go
    zones for the solver bounds (they still bound the floor) but exclude them
    from zone assignment and snapping — a fix must never be reported as, or
    snapped into, dead space.
    """
    cache = _zone_poly_cache(hass)
    cache_key = ("zones", floor_name)
    version = get_layout_version(hass)
    cached = cache.get(cache_key)
    if cached is not None and cached[0] == version:
        return cached[1]

    buffer_percent = 0.05  # set to 5%

    def order_zone_points(coords):
        """Order polygon points clockwise around centroid to avoid self-intersections.

        Only for legacy rectangle zones, whose four corners were stored in
        scan order. Polygon zones (poly: true) keep their drawn order — a
        centroid sort would corrupt concave shapes.
        """
        if len(coords) < 3:
            return coords
        center_x = sum(coord["x"] for coord in coords) / len(coords)
        center_y = sum(coord["y"] for coord in coords) / len(coords)
        return sorted(
            coords,
            key=lambda coord: np.arctan2(coord["y"] - center_y, coord["x"] - center_x)
        )

    results, doors = [], {}
    for entity_data in data:
        if entity_data["entity"] == entity:
            for floor in entity_data["data"]["floor"]:
                if floor["name"] == floor_name:
                    for zone in floor["zones"]:
                        coords = zone.get("cords") or []
                        if len(coords) < 3:
                            continue
                        if not zone.get("poly") and len(coords) == 4:
                            coords = order_zone_points(coords)
                        polygon = Polygon([(coord["x"], coord["y"]) for coord in coords])
                        if not polygon.is_valid:
                            # Self-intersecting drawing; make_valid keeps every
                            # lobe (buffer(0) can drop one). Keep only the
                            # areal parts of the repair.
                            repaired = (
                                shapely_make_valid(polygon)
                                if shapely_make_valid
                                else polygon.buffer(0)
                            )
                            if repaired.geom_type == "GeometryCollection":
                                parts = [
                                    g for g in repaired.geoms
                                    if g.geom_type in ("Polygon", "MultiPolygon")
                                ]
                                repaired = unary_union(parts) if parts else None
                            if repaired is None or repaired.is_empty:
                                continue
                            polygon = repaired
                        xs = [coord["x"] for coord in coords]
                        ys = [coord["y"] for coord in coords]
                        width = max(xs) - min(xs)
                        height = max(ys) - min(ys)
                        buffer_size = ((width + height) / 2) * buffer_percent
                        results.append((zone["entity_id"], polygon, buffer_size, bool(zone.get("no_go"))))
                        if door := rooms_mod.room_options(zone)["door"]:
                            doors[zone["entity_id"]] = door
            break

    results = _FloorZones(results)
    results.doors = doors
    cache[cache_key] = (version, results)
    return results


def _point_in_no_go(point, zone_polys):
    """True if the point falls strictly inside any no-go zone in zone_polys.

    zone_polys is the (zone_id, polygon, buffer_size, no_go) list from
    _floor_zone_polygons. Accepts a shapely Point or an (x, y) pair. Uses
    strict containment (not boundary-inclusive covers): a no-go zone's edge is
    typically a physical railing, and a thing genuinely ON the walkway there
    sits on that boundary — it must not be penalised as if over the void.
    """
    if not isinstance(point, Point):
        point = Point(float(point[0]), float(point[1]))
    return any(no_go and polygon.contains(point)
               for _zone_id, polygon, _buffer_size, no_go in zone_polys)


def _no_go_factor(point, zone_polys, scale):
    """The election-confidence multiplier for a fit at point: 1 outside every
    no-go zone and within NO_GO_GRACE_M of its edge, NO_GO_CONF_PENALTY from
    NO_GO_FULL_M in, linear between. No scale: the full penalty when inside."""
    if not isinstance(point, Point):
        point = Point(float(point[0]), float(point[1]))
    # The union, so a repaired MultiPolygon, a hole or two overlapping zones
    # measure depth from the void's real edge, not each drawing's own.
    void = unary_union([polygon for _zid, polygon, _b, no_go in zone_polys if no_go])
    if void.is_empty or not void.contains(point):
        return 1.0
    depth = void.boundary.distance(point)
    if not scale:
        return NO_GO_CONF_PENALTY
    t = (depth / scale - NO_GO_GRACE_M) / (NO_GO_FULL_M - NO_GO_GRACE_M)
    return 1.0 - (1.0 - NO_GO_CONF_PENALTY) * min(1.0, max(0.0, t))


def find_zone_for_point(hass, data, entity, floor_name, point):
    """Find zone for point, prioritize correct polygon, select nearest buffer if no correct zone matches.

    No-go zones (issue #60) are skipped: a thing can't be in one, so a fix
    there is reported as belonging to the nearest real zone (or "unknown").
    """
    zones = _floor_zone_polygons(hass, data, entity, floor_name)
    if not zones.allowed_ids:
        return "unknown"
    if not isinstance(point, Point):
        point = Point(float(point[0]), float(point[1]))
    # covers() also matches points on the polygon boundary. The first zone
    # in layout order that covers the point wins, as before.
    covered = np.flatnonzero(shapely.covers(zones.allowed_geoms, point))
    if covered.size:
        return zones.allowed_ids[int(covered[0])]  # Prioritize correct polygon
    # Otherwise the zone whose soft buffer holds the point and whose edge is
    # closest to it (ties broken by zone id, like the old sorted candidates).
    in_ring = np.flatnonzero(shapely.contains(zones.allowed_rings, point))
    if in_ring.size:
        distances = shapely.distance(zones.allowed_boundaries[in_ring], point)
        candidates = sorted(
            (float(distance), zones.allowed_ids[int(i)]) for i, distance in zip(in_ring, distances)
        )
        return candidates[0][1]
    return "unknown"


def snap_point_into_zones(zone_polys, point, prefer=None, prefer_margin_px=0.0):
    """Project a point onto valid (allowed, non-no-go) space.

    Returns the snapped Point, or None when the point is already in valid
    space (or there is nowhere valid to put it). ``prefer`` names a zone (the
    thing's current room): when the point has to be snapped and that zone's
    valid part is no more than ``prefer_margin_px`` farther than the nearest
    valid space, the point goes to that zone instead (NO_GO_SNAP_STICK_M). No-go zones (issue #60) are
    subtracted from the allowed region — grown by NO_GO_SNAP_MARGIN_PX first —
    so a fix in dead space is pushed to the nearest genuinely-allowed point,
    clear of the boundary-inclusive no-go edge. This holds even when a no-go
    zone is drawn overlapping or nested inside an allowed room (subtraction
    carves the void out of the room), and when the floor's only zones are
    no-go (the point is at least pushed off the dead-space footprint).
    """
    # The unions come with the floor's cached zone list; a plain list (tests,
    # ad-hoc callers) gets them computed here.
    valid, nogo_union = (
        zone_polys.snap if isinstance(zone_polys, _FloorZones) else _snap_geometry(zone_polys)
    )

    if valid is not None:
        if valid.covers(point):
            return None  # already in valid space
        snapped, _ = nearest_points(valid, point)
        if prefer is not None and prefer_margin_px > 0:
            own = _preferred_snap_target(zone_polys, prefer, nogo_union)
            if own is not None and own.distance(point) <= valid.distance(point) + prefer_margin_px:
                snapped, _ = nearest_points(own, point)
        return snapped

    # No allowed space to land in. If the point sits in declared dead space,
    # at least push it just off the no-go footprint; otherwise leave it as-is.
    if nogo_union is not None and nogo_union.covers(point):
        snapped, _ = nearest_points(nogo_union.buffer(NO_GO_SNAP_MARGIN_PX).boundary, point)
        return snapped
    return None


def _preferred_snap_target(zone_polys, zone_id, nogo_union):
    """The valid part of one allowed zone (its polygon less the grown no-go
    union), or None when the floor has no such allowed zone."""
    # A cached floor remembers the answer per zone (its nogo_union is its
    # own snap[1], so the zone id is the whole key).
    memo = zone_polys.snap_own if isinstance(zone_polys, _FloorZones) else None
    if memo is not None and zone_id in memo:
        return memo[zone_id]
    polys = [polygon for zid, polygon, _buffer_size, no_go in zone_polys if zid == zone_id and not no_go]
    if not polys:
        own = None
    else:
        own = unary_union(polys)
        if nogo_union is not None:
            if memo is not None:
                if zone_polys.snap_nogo_grown is None:
                    zone_polys.snap_nogo_grown = nogo_union.buffer(NO_GO_SNAP_MARGIN_PX)
                grown = zone_polys.snap_nogo_grown
            else:
                grown = nogo_union.buffer(NO_GO_SNAP_MARGIN_PX)
            own = own.difference(grown)
        if own.is_empty:
            own = None
    if memo is not None:
        memo[zone_id] = own
    return own


def find_nearest_zone(hass, data, entity, floor_name, point):
    """The zone closest to the point, no matter how far away.

    Trilateration jitter can land a fix between two zones or outside the map
    entirely; this always names the closest zone on the elected floor (a point
    inside a zone has distance 0, so it matches find_zone_for_point there).
    Returns "unknown" only when the floor has no usable zones.
    """
    zones = _floor_zone_polygons(hass, data, entity, floor_name)
    if not zones.allowed_ids:  # dead space is never "the nearest zone" (issue #60)
        return "unknown"
    if not isinstance(point, Point):
        point = Point(float(point[0]), float(point[1]))
    # One vectorised call over the floor; argmin keeps the first of equals,
    # as the old strict-less-than scan did.
    distances = shapely.distance(zones.allowed_geoms, point)
    return zones.allowed_ids[int(np.argmin(distances))]


def spot_classes(sub) -> frozenset:
    """The thing classes a spot accepts, or an empty set for any of them.

    A bedside table is for a phone, a watch, keys; the cat bed on the landing
    is for the cat. Without this every spot competes for every thing, and the
    one that happens to be nearest wins - which is how a phone ends up "on"
    the cat bed. Stored on the sub-zone as ``classes``; absent or empty keeps
    the original behaviour, so nothing drawn before this changes.
    """
    raw = sub.get("classes") if isinstance(sub, dict) else None
    return frozenset(c for c in raw if isinstance(c, str) and c) if isinstance(raw, list) else frozenset()


def thing_class(layout, entity) -> str:
    """The class given to this thing on the Things page ("" when it has none)."""
    classes = layout.get("thing_classes") if isinstance(layout, dict) else None
    value = classes.get(entity) if isinstance(classes, dict) else None
    return value if isinstance(value, str) else ""


# Two classes are families rather than one specific kind of thing: ticking
# Person on a spot means a person, however they are classed, and Pet means
# the dog or the cat. Only the family admits its members - a spot asking for
# Man is not satisfied by something classed merely Person.
CLASS_FAMILIES = {
    "person": frozenset({"person", "man", "woman", "child"}),
    "paw": frozenset({"paw", "dog", "cat"}),
    # A backpack, a purse and a suitcase are all bags, and a spot meant for
    # one - the hook by the door, the shelf in the closet - takes any of them.
    # They are separate classes because they are not interchangeable to a
    # person reading the Live page: luggage sitting in the hall means
    # something a purse on the counter does not.
    "bag": frozenset({"bag", "backpack", "purse", "luggage"}),
}


def spot_accepts(allowed, cls) -> bool:
    """Whether a spot restricted to `allowed` takes a thing of class `cls`."""
    if not allowed:
        return True
    return cls in allowed or any(cls in CLASS_FAMILIES.get(a, ()) for a in allowed)


def _floor_sub_zone_polygons(hass, data, entity, floor_name):
    """(sub-zone name, parent zone name, polygon) tuples for the entity's floor.

    Sub-zones are small precise areas drawn inside a zone (a couch, a desk), so
    they are matched strictly (no soft buffer). They live in a separate
    "subzones" list, so the main-zone election/snap/nearest logic is untouched.
    The fourth item is the set of thing classes the spot accepts (empty: any) -
    see spot_classes.

    Cached the same way and for the same reason as _floor_zone_polygons.
    """
    cache = _zone_poly_cache(hass)
    cache_key = ("subzones", floor_name)
    version = get_layout_version(hass)
    cached = cache.get(cache_key)
    if cached is not None and cached[0] == version:
        return cached[1]

    results = []
    for entity_data in data:
        if entity_data["entity"] != entity:
            continue
        for floor in entity_data["data"]["floor"]:
            if floor["name"] != floor_name:
                continue
            # Sub-zones link to their parent by the zone's stable id; resolve it
            # to the zone's display name for the parent_zone attribute.
            zone_name_by_id = {}
            for z in floor.get("zones") or []:
                zone_name_by_id[z.get("zone_id") or z.get("entity_id")] = z.get("entity_id")
            for sub in floor.get("subzones") or []:
                coords = sub.get("cords") or []
                if len(coords) < 3:
                    continue
                polygon = Polygon([(c["x"], c["y"]) for c in coords])
                if not polygon.is_valid:
                    repaired = (
                        shapely_make_valid(polygon)
                        if shapely_make_valid
                        else polygon.buffer(0)
                    )
                    if repaired is None or repaired.is_empty:
                        continue
                    polygon = repaired
                parent_ref = sub.get("parent")
                results.append((sub.get("entity_id"), zone_name_by_id.get(parent_ref, parent_ref),
                                polygon, spot_classes(sub)))
        break

    cache[cache_key] = (version, results)
    return results


def find_sub_zone_for_point(hass, data, entity, floor_name, point):
    """The sub-zone containing the point and its parent zone name.

    Returns (sub_zone_name, parent_zone_name); ("unknown", None) when the point
    is in no sub-zone.
    """
    cls = thing_class((data[0] or {}).get("data") if data else None, entity)
    for sub_id, parent_id, polygon, allowed in _floor_sub_zone_polygons(hass, data, entity, floor_name):
        if not spot_accepts(allowed, cls):
            continue
        if polygon.covers(point):
            return sub_id, parent_id
    return "unknown", None


# --- Live push (websocket) ------------------------------------------------------
# Fired on the event loop at the end of every positioning cycle with the same
# payload the /api/sextant/cords poll would return, plus receiver health. The
# panel and the Lovelace card can subscribe once instead of polling, and a
# subscriber sees every cycle rather than whichever ones its timer lands on.
SIGNAL_BPS_UPDATE = "sextant_positions_updated"


# The row fields a map-only subscriber (sextant-map-card with circles off)
# reads; ``sextant/subscribe`` with ``detail: false`` sends only these.
SLIM_ROW_KEYS = ("ent", "cords", "zone", "sub_zone", "floor", "conf", "updated", "outside", "presence", "kind", "class", "heading")


def _round_floats(value, places=2):
    """A copy of nested lists with every float rounded (other values as they are)."""
    if isinstance(value, float):
        return round(value, places)
    if isinstance(value, (list, tuple)):
        return [_round_floats(v, places) for v in value]
    return value


def _wire_row(row):
    """A copy of a stored position row for the websocket: ``cords`` and
    ``radii`` rounded to 2 decimals. The stored row is left alone."""
    if not isinstance(row, dict):
        return row
    out = dict(row)
    for key in ("cords", "radii"):
        if key in out:
            out[key] = _round_floats(out[key])
    return out


def _slim_payload(payload):
    """The same push with ``positions`` cut to SLIM_ROW_KEYS."""
    return {**payload, "positions": [{k: r[k] for k in SLIM_ROW_KEYS if k in r} if isinstance(r, dict) else r
                                     for r in payload.get("positions") or []]}


def _push_payload(hass):
    """What a websocket subscriber gets on subscribe and after each cycle."""
    dom = hass.data.get(DOMAIN, {}) if isinstance(getattr(hass, "data", None), dict) else {}
    return {
        "stamp": time.time(),
        "positions": [_wire_row(r) for r in dom.get("apitricords") or []],
        "offline_receivers": list(dom.get("rl_offline") or []),
        # mmWave radar targets on the plan: {floor, cords, radar_name, thing,
        # room}; a target with no thing is someone Sextant has no device for.
        "radar_targets": [t for t in (_radar_frame.get("targets") or [])] if time.time() - _radar_frame.get("t", 0) <= RADAR_FRESH_S else [],
        # The refresh interval and when the last cycle ran, for the countdown
        # (and its menu, which sets a temporary interval).
        "interval": interval_info(),
        # Which access point each Wi-Fi tracker at home is on now, for the
        # panel's signal lines: the layout snapshot's copy goes stale as a
        # phone roams.
        "wifi_aps": {e: c["ap"] for e, c in (_wifi_now.get("candidates") or {}).items() if c.get("home") and c.get("ap")},
    }


@websocket_api.websocket_command({
    vol.Required("type"): "sextant/subscribe",
    # False: slim position rows (SLIM_ROW_KEYS), for a map that draws no
    # circles or fingerprint marks.
    vol.Optional("detail", default=True): bool,
})
@websocket_api.async_response
async def _ws_subscribe(hass, connection, msg):
    """``sextant/subscribe``: stream positions and receiver health, one event per cycle.

    The first event is sent immediately with the current state, so a client
    has something to draw before the next cycle. Unsubscribing is the
    standard ``unsubscribe_events`` on the subscription id.
    """

    detail = msg.get("detail", True)

    @callback
    def _forward(payload):
        # A radar-only event ({"radar": True, "radar_targets"}) carries no
        # rows: the client lays it over the last full payload.
        if not detail and not payload.get("radar"):
            payload = _slim_payload(payload)
        connection.send_message(websocket_api.event_message(msg["id"], payload))

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(hass, SIGNAL_BPS_UPDATE, _forward)
    connection.send_result(msg["id"])
    _forward(_push_payload(hass))


def _register_websocket(hass) -> None:
    if hass.data.get("sextant_ws_registered"):
        return
    websocket_api.async_register_command(hass, _ws_subscribe)
    from . import ws as ws_module  # noqa: PLC0415 - ws imports this package lazily

    ws_module.async_register(hass)
    hass.data["sextant_ws_registered"] = True


async def async_apply_tuning(hass, settings, reset=False):
    """Validate and store tuning overrides (TUNING_SPEC); returns the stored map.

    Validation is strict here where a human is typing, and lenient in
    _tuning where the store is read: an unknown key or an out-of-range
    value is refused with the allowed range, rather than silently ignored
    later. ``reset`` drops every override first. Shared by the
    sextant.set_tuning service and the panel's websocket command.
    """
    updates = {}
    for key, value in (settings or {}).items():
        if key not in TUNING_SPEC:
            raise HomeAssistantError(f"unknown tuning key {key!r}; known: {', '.join(sorted(TUNING_SPEC))}")
        coerced = _coerce_tuning(key, value, None)
        if coerced is None:
            spec = TUNING_SPEC[key]
            allowed = (
                f"one of {', '.join(spec[2])}" if spec[1] is str
                else "true or false" if spec[1] is bool
                else f"a number between {spec[2]} and {spec[3]}"
            )
            raise HomeAssistantError(f"{key} must be {allowed}, got {value!r}")
        updates[key] = coerced
    async with LAYOUT_LOCK:
        data = get_layout_for_edit(hass)
        if not isinstance(data, dict):
            raise HomeAssistantError("No Sextant layout saved yet; place receivers first.")
        tuning = {} if reset else dict(data.get("tuning") or {})
        tuning.update(updates)
        if tuning:
            data["tuning"] = tuning
        else:
            data.pop("tuning", None)
        await save_layout(hass, data)
    _LOGGER.info("sextant.set_tuning: %s", tuning or "defaults restored")
    return tuning


def _register_calibration_services(hass) -> None:
    """Expose the calibration actions as HA services.

    These mirror async_calibration_action exactly and call the same functions, so the
    panel and an automation cannot diverge. The point of having both is that
    the REST view needs a bearer token and a JSON body, which makes it awkward
    from an automation or a script - and unusable from the Developer Tools
    action UI, which is where anyone would look first.

    ValueError is what the calibration layer raises for the expected refusals
    (unknown floor, a run already going, a floor with no scale). Translating it
    to HomeAssistantError surfaces the message in the UI as a normal action
    failure instead of a traceback in the log.
    """

    async def _start(call: ServiceCall) -> None:
        try:
            await start_calibration(
                hass, call.data["floor"], int(call.data.get("duration", 600))
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async def _cancel(call: ServiceCall) -> None:
        await async_cancel_calibration(hass)

    async def _apply(call: ServiceCall) -> None:
        cal = get_calibration_state(hass)
        floor = call.data.get("floor") or cal.get("floor")
        try:
            await apply_corrections(hass, cal, floor)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        await save_calibration_state(hass)

    async def _reset(call: ServiceCall) -> None:
        cal = get_calibration_state(hass)
        floor = call.data.get("floor") or cal.get("floor")
        try:
            await reset_corrections(hass, cal, floor)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        await save_calibration_state(hass)

    async def _auto(call: ServiceCall) -> None:
        await set_auto_calibration(hass, bool(call.data["enabled"]))

    async def _heights(call: ServiceCall) -> None:
        """Write receiver mount heights through the layout store.

        Deliberately a service rather than a file edit: the layout lives in
        HA's Store, which keeps an in-memory cache and writes it back. Editing
        config/.storage/sextant underneath a running HA is silently lost the next
        time anything saves. Going through save_layout persists atomically
        and refreshes the cache, so calibration sees the change immediately -
        _read_coords rebuilds the receiver map from it on every run.
        """
        heights = {str(k): float(v) for k, v in (call.data.get("heights") or {}).items()}
        default = call.data.get("default")
        for name, value in heights.items():
            if not 0 <= value <= 10:
                raise HomeAssistantError(f"height for {name!r} must be between 0 and 10 m, got {value}")

        async with LAYOUT_LOCK:
            data = get_layout_for_edit(hass)
            if not isinstance(data, dict) or not data.get("floor"):
                raise HomeAssistantError("No Sextant layout saved yet; place receivers first.")

            seen: set[str] = set()
            changed = 0
            for floor in data["floor"]:
                for receiver in floor.get("receivers", []):
                    slug = str(receiver.get("entity_id") or "")
                    if not slug:
                        continue
                    seen.add(slug)
                    if slug in heights:
                        receiver["height"] = heights[slug]
                        changed += 1
                    elif default is not None:
                        receiver["height"] = float(default)
                        changed += 1
            await save_layout(hass, data)

        unmatched = sorted(set(heights) - seen)
        if unmatched:
            # Not fatal: a typo should not silently do nothing, but it should
            # also not discard the heights that did match.
            _LOGGER.warning(
                "sextant.set_receiver_heights: %d receiver(s) updated; no receiver matched %s",
                changed, ", ".join(unmatched),
            )
        else:
            _LOGGER.info("sextant.set_receiver_heights: %d receiver(s) updated", changed)

    # Admin services: Home Assistant lets any signed-in user call an ordinary
    # service. A call made by a person must come from an administrator;
    # automations and scripts carry no user and keep working.
    async_register_admin_service(hass, 
        DOMAIN, "start_calibration", _start,
        schema=vol.Schema({
            vol.Required("floor"): cv.string,
            vol.Optional("duration", default=600): vol.All(
                vol.Coerce(int), vol.Range(min=60, max=3600)
            ),
        }),
    )
    async_register_admin_service(hass, DOMAIN, "cancel_calibration", _cancel, schema=vol.Schema({}))
    async_register_admin_service(hass, 
        DOMAIN, "apply_corrections", _apply,
        schema=vol.Schema({vol.Optional("floor"): cv.string}),
    )
    async_register_admin_service(hass, 
        DOMAIN, "reset_corrections", _reset,
        schema=vol.Schema({vol.Optional("floor"): cv.string}),
    )
    async def _thing_heights(call: ServiceCall) -> None:
        """Write per-thing carry heights into the layout store.

        Same reasoning as _heights: the layout lives in HA's Store, so a direct
        file edit is lost the next time anything saves. Keys are deliberately
        NOT validated against seen devices - a thing that has not been heard
        yet should be configurable ahead of time, and the read path already
        ignores anything out of range.
        """
        heights = {str(k): float(v) for k, v in call.data["heights"].items()}

        async with LAYOUT_LOCK:
            data = get_layout_for_edit(hass)
            if not isinstance(data, dict):
                raise HomeAssistantError("No Sextant layout saved yet.")
            current = data.get("thing_heights")
            if not isinstance(current, dict):
                current = {}
            current.update(heights)
            data["thing_heights"] = current
            await save_layout(hass, data)
        _LOGGER.info("sextant.set_thing_heights: %d thing(s) set", len(heights))

    async def _bias_field(call: ServiceCall) -> ServiceResponse:
        """Lay, shape or remove a floor's bias field (floor_field.py).

        A service for the same reason the heights are: the layout lives in
        HA's Store and a file edit under a running HA is lost on the next
        save. ``flat`` lays the no-op field, ``paint`` writes a value under a
        room, a spot or a drawn polygon, ``clear`` removes the field again.
        """
        floor_name = call.data["floor"]
        action = call.data["action"]
        async with LAYOUT_LOCK:
            data = get_layout_for_edit(hass)
            floors = data.get("floor") if isinstance(data, dict) else None
            floor = next((f for f in floors or [] if isinstance(f, dict) and f.get("name") == floor_name), None)
            if floor is None:
                known = ", ".join(str(f.get("name")) for f in floors or [] if isinstance(f, dict))
                raise HomeAssistantError(f"No floor named {floor_name!r}. Floors: {known or 'none'}")
            touched = None
            try:
                if action == "clear":
                    floor.pop(floor_field.FIELD_KEY, None)
                else:
                    if action == "flat" or floor_field.parse(floor) is None:
                        # Painting an unfielded floor lays the flat field
                        # first, so "paint the catwalk" is one call, not two.
                        xs, ys = [], []
                        for receiver in floor.get("receivers") or []:
                            cords = receiver.get("cords") or {}
                            if "x" in cords and "y" in cords:
                                xs.append(float(cords["x"]))
                                ys.append(float(cords["y"]))
                        for shape in (floor.get("zones") or []) + (floor.get("subzones") or []):
                            for pt in shape.get("cords") or []:
                                xs.append(float(pt["x"]))
                                ys.append(float(pt["y"]))
                        if not xs:
                            raise ValueError("the floor has no extent; place proxies or draw rooms first")
                        floor[floor_field.FIELD_KEY] = floor_field.flat(
                            (min(xs), min(ys), max(xs), max(ys)), floor.get("scale"),
                            call.data.get("cell_m", 1.0), call.data.get("value", 1.0) if action == "flat" else 1.0,
                        )
                    if action == "paint":
                        points = call.data.get("points")
                        area = call.data.get("area")
                        if (points is None) == (area is None):
                            raise ValueError('paint needs exactly one of "area" (a room or spot name) or "points"')
                        if area is not None:
                            shapes = (floor.get("zones") or []) + (floor.get("subzones") or [])
                            shape = next((s for s in shapes if s.get("entity_id") == area), None)
                            if shape is None:
                                names = ", ".join(sorted(str(s.get("entity_id")) for s in shapes))
                                raise ValueError(f"no room or spot named {area!r} on {floor_name}. Known: {names}")
                            points = [(pt["x"], pt["y"]) for pt in shape.get("cords") or []]
                        touched = floor_field.paint(floor, points, call.data.get("value", 1.0), call.data.get("mode", "set"))
            except (KeyError, TypeError) as err:
                raise HomeAssistantError(
                    f"sextant.set_floor_bias_field: {floor_name} has a room, spot or proxy without usable coordinates ({err!r})"
                ) from err
            except ValueError as err:
                raise HomeAssistantError(f"sextant.set_floor_bias_field: {err}") from err
            await save_layout(hass, data)
        summary = floor_field.describe(floor)
        _LOGGER.info("sextant.set_floor_bias_field: %s on %s -> %s (cells painted: %s)",
                     action, floor_name, summary, touched)
        return {"floor": floor_name, "action": action, "cells_painted": touched, "field": summary}

    async_register_admin_service(hass, 
        DOMAIN, "set_floor_bias_field", _bias_field,
        schema=vol.Schema({
            vol.Required("floor"): cv.string,
            vol.Required("action"): vol.In(["flat", "paint", "clear"]),
            vol.Optional("cell_m", default=1.0): vol.All(
                vol.Coerce(float), vol.Range(min=floor_field.CELL_MIN_M, max=floor_field.CELL_MAX_M)),
            vol.Optional("value", default=1.0): vol.All(
                vol.Coerce(float), vol.Range(min=floor_field.FIELD_MIN, max=floor_field.FIELD_MAX)),
            vol.Optional("mode", default="set"): vol.In(["set", "multiply"]),
            vol.Optional("area"): cv.string,
            # Bounded: painting tests every edge against every cell, on the loop.
            vol.Optional("points"): vol.All([vol.All([vol.Coerce(float)], vol.Length(min=2, max=2))],
                                            vol.Length(max=500)),
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(hass, 
        DOMAIN, "set_auto_calibration", _auto,
        schema=vol.Schema({vol.Required("enabled"): cv.boolean}),
    )
    heights_schema = vol.Schema({
        vol.Required("heights"): vol.Schema({cv.string: vol.All(vol.Coerce(float), vol.Range(min=0, max=5))}),
    })
    async_register_admin_service(hass, DOMAIN, "set_thing_heights", _thing_heights, schema=heights_schema)
    # What a thing is called was "tracker" until 3.12.0. The old service name
    # stays registered so an automation written against it keeps working.
    async_register_admin_service(hass, DOMAIN, "set_tracker_heights", _thing_heights, schema=heights_schema)
    async_register_admin_service(hass, 
        DOMAIN, "set_receiver_heights", _heights,
        schema=vol.Schema({
            vol.Optional("heights", default=dict): vol.Schema({cv.string: vol.Coerce(float)}),
            vol.Optional("default"): vol.All(vol.Coerce(float), vol.Range(min=0, max=10)),
        }),
    )

    async def _set_tuning(call: ServiceCall) -> None:
        """Change positioning tuning live (TUNING_SPEC), through the store."""
        await async_apply_tuning(hass, call.data.get("settings") or {}, bool(call.data.get("reset")))

    async_register_admin_service(hass,
        DOMAIN, "set_tuning", _set_tuning,
        schema=vol.Schema({
            vol.Optional("settings", default=dict): dict,
            vol.Optional("reset", default=False): cv.boolean,
        }),
    )

    async def _pause_habits(call: ServiceCall) -> None:
        """Stop using and learning habits until a time (habits.paused), for some things or all."""
        now = time.time()
        if call.data.get("until") is not None:
            from datetime import datetime as _dt  # noqa: PLC0415
            from homeassistant.util import dt as dt_util  # noqa: PLC0415
            until = call.data["until"]
            if not isinstance(until, _dt):   # an all-day calendar event ends on a date: its local midnight
                until = _dt(until.year, until.month, until.day)
            if until.tzinfo is None:   # Home Assistant's zone, not the process's (UTC on HA OS)
                until = until.replace(tzinfo=dt_util.get_default_time_zone())
            until = until.timestamp()
        elif call.data.get("hours") is not None:
            until = now + 3600.0 * call.data["hours"]
        else:
            raise HomeAssistantError("pause_habits needs until or hours")
        if until <= now:
            raise HomeAssistantError("pause_habits: until is already past")
        if until - now > habits_mod.MAX_PAUSE_S:
            raise HomeAssistantError("pause_habits: a pause can last at most a year")
        pause = {"until": until, **{k: list(call.data[k]) for k in ("things", "classes") if call.data.get(k)}}
        async with LAYOUT_LOCK:
            data = get_layout_for_edit(hass)
            if not isinstance(data, dict):
                raise HomeAssistantError("No Sextant layout saved yet; place receivers first.")
            live = [p for p in data.get("habit_pauses") or [] if isinstance(p, dict) and (p.get("until") or 0) > now]
            if len(live) >= habits_mod.MAX_PAUSES:   # never end a running pause to make room
                raise HomeAssistantError(f"pause_habits: {len(live)} pauses already running; resume_habits ends them")
            data["habit_pauses"] = live + [pause]
            await save_layout(hass, data)
        _LOGGER.info("sextant.pause_habits: %s", pause)

    async def _resume_habits(call: ServiceCall) -> None:
        """End every habit pause now."""
        async with LAYOUT_LOCK:
            data = get_layout_for_edit(hass)
            if isinstance(data, dict) and data.pop("habit_pauses", None) is not None:
                await save_layout(hass, data)

    async_register_admin_service(hass,
        DOMAIN, "pause_habits", _pause_habits,
        schema=vol.Schema({
            vol.Optional("until"): vol.Any(cv.datetime, cv.date),
            vol.Optional("hours"): vol.All(vol.Coerce(float), vol.Range(min=0.01, max=24 * 31)),
            vol.Optional("things"): vol.All(cv.ensure_list, [cv.string], vol.Length(max=200)),
            vol.Optional("classes"): vol.All(cv.ensure_list, [cv.string], vol.Length(max=50)),
        }),
    )
    async_register_admin_service(hass, DOMAIN, "resume_habits", _resume_habits, schema=vol.Schema({}))

    async def _get_map(call: ServiceCall) -> ServiceResponse:
        """The plan and who is where, in metres (export.py)."""
        from . import export as export_mod  # noqa: PLC0415 - shapely, only wanted here
        from .ws import _thing_names  # noqa: PLC0415 - ws imports this package lazily

        layout = get_layout(hass)
        if not isinstance(layout, dict):
            raise HomeAssistantError("No Sextant layout saved yet; draw a floor first.")
        rows = [r for r in (hass.data.get(DOMAIN, {}).get("apitricords") or []) if isinstance(r, dict)]
        now = time.time()

        def presence_of(ent):
            seen = _last_seen.get(ent)
            return _presence_of(seen.get("updated") if isinstance(seen, dict) else None, now, layout)

        keys = {r.get("ent") for r in rows if r.get("ent")}
        names = _thing_names(hass, keys, layout)
        people = export_mod.people_from_states(hass.states.get, layout)
        try:
            return export_mod.build_map(layout, rows, people, names=names, now=now,
                                        floor=call.data.get("floor"), presence_of=presence_of)
        except ValueError as err:
            raise HomeAssistantError(f"sextant.get_map: {err}") from err

    async_register_admin_service(hass,
        DOMAIN, "get_map", _get_map,
        schema=vol.Schema({vol.Optional("floor"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )

    async def _reload_code(call: ServiceCall) -> None:
        await reload_code(hass, call.context)

    async_register_admin_service(hass, DOMAIN, "reload_code", _reload_code, schema=vol.Schema({}))

    async def _release(call: ServiceCall) -> None:
        if not release_thing(hass, call.data["thing"]):
            raise HomeAssistantError(f"sextant.release: Sextant does not track a thing called {call.data['thing']!r}")

    async_register_admin_service(hass, DOMAIN, "release", _release, schema=vol.Schema({vol.Required("thing"): cv.string}))


def _syntax_error() -> str | None:
    """The first .py file of the package that does not compile, as "file line N: message" (blocking)."""
    root = Path(__file__).parent
    for path in sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts):
        try:
            compile(path.read_bytes(), str(path), "exec")
        except (SyntaxError, ValueError) as err:
            return f"{path.relative_to(root)} line {getattr(err, 'lineno', None)}: {getattr(err, 'msg', err)}"
    return None


def _restore_code(hass, dropped: list) -> None:
    """Swap the new modules out and the ones _forget_code dropped back in."""
    _forget_code(hass, __name__, DOMAIN)
    for cache, name, module in dropped:
        cache[name] = module
    # `from custom_components import sextant` reads the parent's attribute, not sys.modules
    if (parent := sys.modules.get(__name__.rpartition(".")[0])) is not None and __name__ in sys.modules:
        setattr(parent, DOMAIN, sys.modules[__name__])


async def _reset_runtime_state(hass, forget: bool = False) -> list:
    """As after a restart, nothing of the old code's may be left to reuse.

    The HTTP views and stop listeners cannot be registered twice, so their
    flags stay: the views run the old code until a restart. With ``forget``,
    also drops the loaded modules and returns them.
    """
    from .storage import LAYOUT_LOCK  # noqa: PLC0415
    # Under the layout lock, and with no await inside: a layout save still
    # in flight finishes first, instead of landing on the new code's state.
    async with LAYOUT_LOCK:
        for key in [k for k in hass.data if str(k).startswith("sextant_")
                    and k not in ("sextant_views_registered", "sextant_stop_listeners", "sextant_reloading",
                                  "sextant_started_requirements")]:  # installed only at a restart
            hass.data.pop(key, None)
        hass.data.pop(DOMAIN, None)
        return _forget_code(hass, __name__, DOMAIN) if forget else []


RELOAD_NOTICE = "sextant_reload_code"


async def reload_code(hass, context=None) -> None:
    """sextant.reload_code. A failure also goes to Home Assistant's notifications: the caller (an
    automation, a script, a call that did not wait) may never show its error."""
    # One at a time: a second call would see the entries already unloaded
    # and purge under the first one's setup.
    if hass.data.get("sextant_reloading"):
        raise HomeAssistantError("Sextant is already reloading its code")
    hass.data["sextant_reloading"] = True
    try:
        await _reload_code_once(hass)
    except Exception as err:
        persistent_notification.async_create(hass, str(err), title="Sextant's code reload failed",
                                             notification_id=RELOAD_NOTICE)
        _fire_hot_reload(hass, context, False, str(err))
        raise
    else:
        persistent_notification.async_dismiss(hass, RELOAD_NOTICE)
        _fire_hot_reload(hass, context, True)
    finally:
        hass.data.pop("sextant_reloading", None)


async def _reload_code_once(hass) -> None:
    # Checked before anything is unloaded, so a typo costs nothing.
    if problem := await hass.async_add_executor_job(_syntax_error):
        raise HomeAssistantError(f"Sextant was not reloaded: {problem}. The running code is unchanged")
    # Disabled and ignored entries are never set up, so they are not ours to reload.
    entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False, include_disabled=False)
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        # Nothing is running, so an earlier reload failed: Home Assistant
        # imports the package to unload it, and a half-imported module
        # left in the caches would fail that again after the file is fixed.
        _forget_code(hass, __name__, DOMAIN)
    for entry in entries:
        if not await hass.config_entries.async_unload(entry.entry_id):
            raise HomeAssistantError("Sextant did not unload; restart Home Assistant instead")
    previous = await _reset_runtime_state(hass, forget=True)

    async def roll_back() -> None:
        """Put the code that ran before back and set the entries up on it."""
        if not previous:
            raise HomeAssistantError("Sextant's new code failed and there was no previous code to go back to; "
                                     "fix it and call sextant.reload_code again, or restart Home Assistant")
        for entry in entries:  # the repair listener goes with the entry
            if entry.state is ConfigEntryState.SETUP_ERROR:
                # Home Assistant never unloads a failed setup, but it may have forwarded platforms already.
                for platform in _PLATFORMS:
                    with contextlib.suppress(ValueError):  # that platform never got set up
                        await hass.config_entries.async_forward_entry_unload(entry, platform)
            if not await hass.config_entries.async_unload(entry.entry_id):
                raise HomeAssistantError("Sextant's new code failed and did not unload; restart Home Assistant")
        await _reset_runtime_state(hass)  # a setup that failed partway left its flags set
        _restore_code(hass, previous)
        for entry in entries:
            await hass.config_entries.async_setup(entry.entry_id)
        # A retry (the device is offline) is not a failure.
        failed = [e.title for e in entries if e.state not in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)]
        if failed:
            raise HomeAssistantError("Sextant's new code failed, and the previous code did not set up "
                                     f"{failed} again either; restart Home Assistant")

    try:
        await hass.async_add_import_executor_job(_import_code, __name__)
    except Exception as err:
        await roll_back()
        raise HomeAssistantError(f"Sextant's new code did not load ({err}), so the previous code is running "
                                 "again. Fix it and call sextant.reload_code again") from err
    for entry in entries:
        await hass.config_entries.async_setup(entry.entry_id)
    # A setup error is the new code's fault; a retry (the device is offline) is not.
    if broken := [entry.title for entry in entries if entry.state is ConfigEntryState.SETUP_ERROR]:
        await roll_back()
        raise HomeAssistantError(f"Sextant's new code did not set up {broken}, so the previous code is running "
                                 "again; see the log. A version that adds a platform (a new file such as "
                                 "button.py) loads only when Home Assistant restarts")
    if waiting := [entry.title for entry in entries if entry.state is not ConfigEntryState.LOADED]:
        raise HomeAssistantError(f"Sextant is not set up yet for {waiting}; see the log")


# The version this module's code is, read at import (which runs in the import executor).
_CODE_VERSION = json.loads((Path(__file__).parent / "manifest.json").read_text())["version"]


def _fire_hot_reload(hass, context, ok, error=None):
    """The hot_reload event every integration with ha-hot-reload fires, so one automation can
    notify about all of them. The version is the code running now: this module is the new one
    after a reload, the old one after a rollback."""
    running = getattr(sys.modules.get(__name__), "_CODE_VERSION", _CODE_VERSION)
    data = {"domain": DOMAIN, "ok": ok, "version": running, "error": error}
    hass.bus.async_fire("hot_reload", data, context=context)


def _clear_marketplace_restart(hass, same_code: bool = False) -> None:
    """Drop Marketplace's "restart to finish the update" repair once that version runs.

    Marketplace cannot see reload_code, so the repair would stay until a restart.
    Called from entry setup, so it is the new code's version even when the old
    code's reload_code handler did the reload. A repair for any other version
    (an update downloaded after this code was imported) still waits, unless
    ``same_code``: the Python on disk is the code running, so the update changed
    only the frontend and there is nothing to restart for.
    """
    for (domain, issue_id), issue in list(ir.async_get(hass).issues.items()):
        if (domain == "marketplace" and issue_id.startswith("restart_required_")
                and issue.issue_domain == DOMAIN and (same_code or issue_id.endswith(f"/{_CODE_VERSION}"))):
            ir.async_delete_issue(hass, domain, issue_id)


async def _clear_restart_if_same_code(hass) -> None:
    """Drop Sextant's restart repairs when the Python on disk is the code running (a frontend-only update)."""
    from . import ws as ws_mod  # noqa: PLC0415

    if ws_mod.RUNNING_CODE is not None and await hass.async_add_executor_job(ws_mod.code_signature) == ws_mod.RUNNING_CODE:
        _clear_marketplace_restart(hass, same_code=True)


def _import_code(package: str) -> None:
    """Import the new code in the import executor, not the event loop.

    After an unload HA still lists "<domain>.<platform>" as loaded, so it
    would import the new modules in the event loop (and warn about it);
    once they are in sys.modules its own import is a cache hit.
    """
    from homeassistant.loader import BASE_PRELOAD_PLATFORMS  # noqa: PLC0415  (the test stubs have no loader)
    module = importlib.import_module(package)
    # The new module's list, plus what HA preloads with a package (diagnostics, ...).
    for name in (*module._PLATFORMS, *BASE_PRELOAD_PLATFORMS):
        if importlib.util.find_spec(f"{package}.{name}") is not None:
            importlib.import_module(f"{package}.{name}")


_PLATFORMS = ("sensor", "binary_sensor", "switch", "device_tracker", "button")

def _forget_code(hass, package: str, domain: str) -> list:
    """Drop a package's modules so the next setup imports them from disk again.

    Home Assistant keeps its own copy of each imported integration module
    (loader.py: hass.data["components"], keyed "<domain>" and
    "<domain>.<platform>") next to Python's sys.modules; both have to go.
    Returns what was dropped as (cache, name, module), for _restore_code.
    """
    dropped = []
    for cache, root in ((sys.modules, package), (hass.data.get("components", {}), domain),
                        (hass.data.get("missing_platforms", {}), domain)):
        for name in [n for n in cache if n == root or n.startswith(root + ".")]:
            dropped.append((cache, name, cache.pop(name)))
    importlib.invalidate_caches()  # or a file added since the last import may not be found
    return dropped


async def async_setup(hass, config):
    """Set up the Sextant integration."""
    _LOGGER.info("Sextant integration initierad.")

    if hass.data.get("sextant_initialized", False):
        _LOGGER.debug("Sextant already initialized in current runtime; skipping duplicate init.")
        return True  # Abort if already running

    hass.data["sextant_initialized"] = True  # Set flag

    # A clean stop writes the state one last time, so a restart resumes from
    # the moment it went down rather than from the last periodic save. STOP
    # comes first and FINAL_WRITE last, which is where Home Assistant expects
    # its stores to be written; taking both costs one extra write.
    async def _on_stop(_event):
        # Through sys.modules: after sextant.reload_code this listener belongs
        # to the old module, whose state stopped changing at the reload.
        # A reload whose new code failed leaves no module, or one that never
        # restored its state: saving that would overwrite what the unload wrote.
        if (live := sys.modules.get(__name__)) is not None and hass.config_entries.async_loaded_entries(DOMAIN):
            await live._save_runtime(hass, final=True)

    # Once per Home Assistant run: sextant_initialized is cleared on unload,
    # so every reload (each options change) used to add another set, and a
    # stop then ran every save and shutdown once per reload, concurrently.
    first_setup = not hass.data.get("sextant_stop_listeners")
    hass.data["sextant_stop_listeners"] = True
    if first_setup:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop)
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_FINAL_WRITE, _on_stop)

    async def initialize_sextant():
        """Initialize the Sextant component"""
        _LOGGER.info("Initializing Sextant...")

        if "sextant_views_registered" not in hass.data:
            hass.http.register_view(SextantFrontendView())
            hass.http.register_view(SextantMapImageView())
            hass.http.register_view(SextantSaveAPIText())
            hass.http.register_view(SextantUploadThingIconAPI())
            hass.http.register_view(SextantCordsAPI(hass))
            hass.http.register_view(SextantSelfTestAPI(hass))
            hass.data["sextant_views_registered"] = True

        if "sextant_services_registered" not in hass.data:
            _register_calibration_services(hass)
            hass.data["sextant_services_registered"] = True
        _register_websocket(hass)

        config_path = hass.config.path()
        target_dir = maps_dir(hass)
        thing_icons_dir = os.path.join(config_path, "www", "sextant_icons")

        try:
            await aiofiles.os.makedirs(target_dir, exist_ok=True)
            _LOGGER.info(f"Folder {target_dir} has been created or already existed")
        except Exception as e:
            _LOGGER.error(f"Could not create the folder {target_dir}: {e}")
            return
        # Up to 3.11.10 the images sat under www/ and were public at /local/.
        await migrate_maps_out_of_www(hass)

        try:
            await aiofiles.os.makedirs(thing_icons_dir, exist_ok=True)
            _LOGGER.info(f"Folder {thing_icons_dir} has been created or already existed")
        except Exception as e:
            _LOGGER.error(f"Could not create the folder {thing_icons_dir}: {e}")
            return

        show_sidebar_panel = True
        update_interval = DEFAULT_UPDATE_INTERVAL
        if hasattr(config, "options"):
            show_sidebar_panel = config.options.get(OPTION_SHOW_SIDEBAR_PANEL, True)
            update_interval = config.options.get(OPTION_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        else:
            entries = hass.config_entries.async_entries(DOMAIN)
            if entries:
                show_sidebar_panel = entries[0].options.get(OPTION_SHOW_SIDEBAR_PANEL, True)
                update_interval = entries[0].options.get(OPTION_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        global secToUpdate
        secToUpdate = update_interval
        panels = hass.data.get("frontend_panels", {})
        if "sextant" in panels:
            async_remove_panel(hass, "sextant")

        from . import ws as ws_running  # noqa: PLC0415

        # The Python this import is, hashed once: an options reload runs setup again on the same modules,
        # and reload_code imports a fresh ws module, so it is hashed again only when the code really changed.
        if ws_running.RUNNING_CODE is None:
            sig = await hass.async_add_executor_job(ws_running.code_signature)
            # reload_code swaps the Python but not the installed requirements: keep the ones this process started with.
            # Unreadable: left unset, so the next setup hashes again.
            if sig:
                started = hass.data.setdefault("sextant_started_requirements", sig.split("|")[1])
                ws_running.RUNNING_CODE = f"{sig.split('|')[0]}|{started}"

        if show_sidebar_panel:
            try:
                _LOGGER.debug("Registering the custom panel for Sextant...")
                # A native custom panel: the element receives `hass` and talks
                # to the backend over the websocket. The module URL carries the
                # installed version, so a page loaded before an update sees a
                # different version in layout/get and offers a reload; no
                # constant in the frontend has to be bumped per release. The
                # version is a path segment rather than a query string so the
                # panel's relative imports (./sextant-map.js ...) resolve to new
                # URLs too: a still-open tab that re-imports the new panel after
                # a restart must not mix it with the old modules already in its
                # module map (that raised "does not provide an export named ...").
                from homeassistant.loader import async_get_integration  # noqa: PLC0415  (the test stubs have no loader)

                integration = await async_get_integration(hass, DOMAIN)
                from . import ws as ws_mod  # noqa: PLC0415

                ws_mod.RUNNING_VERSION = str(integration.version) if integration.version else None
                await panel_custom.async_register_panel(
                    hass,
                    frontend_url_path="sextant",
                    webcomponent_name="sextant-panel",
                    module_url=f"/sextant/v/{integration.version}/sextant-panel.js",
                    sidebar_title="Sextant",
                    sidebar_icon="mdi:compass-rose",
                    require_admin=False,
                    embed_iframe=False,
                )
                _LOGGER.info("Panel registered successfully.")
            except Exception as e:
                _LOGGER.error(f"Failed to register panel: {e}")
        else:
            _LOGGER.info("Sextant sidebar panel is disabled by integration options.")

        # Move any legacy www/sextant_maps flat files into the Store (once), then
        # load the layout into the in-memory cache. Store writes are atomic, so
        # a crash can no longer leave a 0-byte layout (issue #104).
        await migrate_from_bps(hass)
        await migrate_legacy(hass)
        await load_layout(hass)
        # One-time (and thereafter incremental) migration: identify placed
        # receivers by scanner address rather than by slug alone.
        try:
            await async_resolve_receiver_addresses(hass)
        except Exception as e:
            _LOGGER.debug("Receiver identity migration deferred: %s", e)
        # Layout is loaded, so the history settings are readable: bring the
        # retained window back before the tracking loop starts appending.
        await restore_position_history(hass)

        old_task = hass.data.get("sextant_update_task")
        if old_task:
            old_task.cancel()
        hass.data["sextant_update_task"] = hass.async_create_task(update_tracked_entities(hass))
        old_task = hass.data.get("sextant_radar_task")
        if old_task:
            old_task.cancel()
        hass.data["sextant_radar_task"] = hass.async_create_task(_radar_loop(hass))

        async def handle_homeassistant_stop(event):
            """Stop background work promptly so shutdown cannot drag or leave
            the unload half-done (which strands stale registry entries)."""
            for key in ("sextant_update_task", "sextant_radar_task"):
                task = hass.data.pop(key, None)
                if task:
                    task.cancel()
            try:
                await flush_position_history(hass)
            except Exception as e:
                _LOGGER.debug("Sextant position history final flush failed: %s", e)
            await async_shutdown_calibration(hass)

        if first_setup:
            hass.bus.async_listen_once("homeassistant_stop", handle_homeassistant_stop)

        await async_restore_calibration_state(hass)
        await async_start_auto_if_enabled(hass)

        _LOGGER.info("The Sextant integration is fully initialized")

    async def handle_homeassistant_started(event):
        """Handles the 'homeassistant_started' event"""
        hass.data.pop("sextant_started_unsub", None)   # a once-listener: gone now
        await initialize_sextant()

    if hass.is_running:
        await initialize_sextant()
    else:
        # Kept so an unload before Home Assistant has started can take it back:
        # otherwise the event fires later and starts Sextant after its unload.
        hass.data["sextant_started_unsub"] = hass.bus.async_listen_once(
            "homeassistant_started", handle_homeassistant_started)

    return True

async def async_remove_config_entry_device(hass: HomeAssistant, entry, device_entry):
    """Let an empty Sextant device be deleted from the UI; one that still has
    entities belongs to something tracked and is refused."""
    return not any(e.device_id == device_entry.id for e in er.async_get(hass).entities.values())


async def async_unload_entry(hass: HomeAssistant, entry):
    """Remove a configuration entry"""
    _LOGGER.info("Attempting to offload platforms for entry: %s", entry.entry_id)

    # Everything setup attached to: the state listener, Bermuda's coordinator
    # (and a retry still waiting for it), and the start event when Home
    # Assistant had not started yet - each would otherwise outlive the unload.
    for key in ("sextant_state_listener_unsub", "sextant_bermuda_listener_unsub",
                "sextant_bermuda_retry_unsub", "sextant_started_unsub"):
        unsub = hass.data.pop(key, None)
        if unsub:
            try:
                unsub()
            except Exception as e:  # noqa: BLE001 - one stale handle must not stop the unload
                _LOGGER.debug("Unsubscribing %s on unload: %s", key, e)

    # Stop the loop before anything below can fail and return early (which
    # left it running against half-torn-down state), and write the runtime
    # out: setup restores it, and a reload would otherwise rewind every
    # election to the last periodic save, up to a minute back.
    for key in ("sextant_update_task", "sextant_radar_task"):
        task = hass.data.pop(key, None)
        if task:
            task.cancel()
    await _save_runtime(hass, final=True)
    # The cancelled loop flushes the election log only at the end of a cycle.
    try:
        layout = get_layout(hass)
        await election_log.get(hass).flush(
            _tuning(layout, "election_log_hours") if isinstance(layout, dict) and layout else None)
    except Exception as e:  # noqa: BLE001 - a log must never stop the unload
        _LOGGER.debug("Election log not flushed on unload: %s", e)
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(SENSOR_ISSUE_PREFIX):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    _sensor_bad_since.clear()
    _sensor_on_since.clear()

    # Get whatever the tracking loop buffered since the last 60 s flush onto
    # disk before the task goes away. The in-memory ring survives an unload
    # (hass.data[DOMAIN] is not cleared), so this is belt-and-braces, but an
    # unload followed by a hard stop would otherwise lose that minute.
    try:
        await flush_position_history(hass)
    except Exception as e:
        _LOGGER.debug("Sextant position history flush on unload failed: %s", e)

    from . import sensor as sensor_mod  # noqa: PLC0415 - the platform imports this module
    sensor_mod.cleanup_legacy_sextant_entities(hass)

    # The registry entries stay. Unloading the platform below takes the
    # entities out of the state machine, and Home Assistant itself clears a
    # config entry's registry entries when the entry is REMOVED. Deleting them
    # here ran on every reload and options change: it threw away per-entity
    # settings (area, name, disabled) and rewrote the whole registry twice.

    try: # Attempt to unload platforms
        unload_ok = await hass.config_entries.async_unload_platforms(entry, list(_PLATFORMS))
    except Exception as e:
        _LOGGER.error(f"Error during offloading of platforms for entry {entry.entry_id}: {e}")
        return False

    if not unload_ok:
        _LOGGER.error("Failed to offload platforms for entry: %s", entry.entry_id)
        return False

    try: #Remove the frontend panel
        async_remove_panel(hass, frontend_url_path="sextant")
        _LOGGER.info("Frontend-panel removed for entry: %s", entry.entry_id)
    except Exception as e:
        _LOGGER.error(f"Error when removing frontend-panel for entry {entry.entry_id}: {e}")
        return False

    await async_shutdown_calibration(hass)

    # Remove Sextant states from the state machine when integration is unloaded.
    sextant_state_ids = [
        state.entity_id
        for state in hass.states.async_all()
        if state.entity_id.startswith("sensor.")
        and state.entity_id.endswith(
            ("_sextant_room", "_sextant_floor", "_sextant_nearest_room", "_sextant_spot", "_sextant_location")
        )
    ]
    for entity_id in sextant_state_ids:
        hass.states.async_remove(entity_id)

    # Allow clean setup after integration reload/removal.
    hass.data.pop("sextant_initialized", None)
    hass.data.pop("sextant_sensors", None)
    hass.data.pop("sextant_add_entities", None)
    for key in ("sextant_room_sensors", "sextant_room_people", "sextant_aggregate_sensors", "sextant_room_switches", "sextant_switch_add", "sextant_buttons", "sextant_button_add", "sextant_room_add", "sextant_room_keys", "sextant_room_unlinked"):
        hass.data.pop(key, None)

    return True


async def async_setup_entry(hass, entry):
    """Set the integration from a configuration entry"""
    _LOGGER.info("async_setup_entry called")
    # Truth marks double as fingerprint references; load them before the first cycle.
    try:
        store = await load_truth(hass)
        _set_truth_marks(store.get("marks", []))
        _restore_fp_gains(await load_fp_gains(hass))
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Truth marks or learned gains not loaded: %s", e)
    global _wifi_heat
    _wifi_heat = heat_mod.clean(await load_wifi_heat(hass))
    global _habits, _local_tz
    _habits = habits_mod.clean(await load_habits(hass))
    try:
        from homeassistant.util import dt as dt_util
        _local_tz = dt_util.get_default_time_zone()
    except Exception:  # noqa: BLE001
        _local_tz = None
    await _restore_runtime(hass)
    # (the sensor platform removes legacy duplicated-name entities as it sets up)
    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_update_options))
    from . import watch_adverts
    if (stop := watch_adverts.setup(hass)) is not None:
        entry.async_on_unload(stop)
    if (stop := tag_battery.setup_frame_log(hass)) is not None:
        entry.async_on_unload(stop)

    """Set up Sextant from a config entry."""
    ok = await async_setup(hass, entry)
    if ok:
        # Marketplace raises its repair after it has written the files, so the check then sees the new Python.
        # Listening before the sweep, so a repair raised in between is not missed; a re-download updates it.
        async def _on_issue(event) -> None:
            if (event.data.get("action") in ("create", "update") and event.data.get("domain") == "marketplace"
                    and str(event.data.get("issue_id", "")).startswith("restart_required_")):
                await _clear_restart_if_same_code(hass)

        entry.async_on_unload(hass.bus.async_listen("repairs_issue_registry_updated", _on_issue))
        # After reload_code the new version runs, but a changed requirement still waits for a restart.
        from . import ws as ws_mod  # noqa: PLC0415
        sig = await hass.async_add_executor_job(ws_mod.code_signature)
        if sig and sig.split("|")[1] == hass.data.get("sextant_started_requirements"):
            _clear_marketplace_restart(hass)
        await _clear_restart_if_same_code(hass)
    return ok


async def async_update_options(hass, entry):
    """Reload integration when options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)

class SextantFrontendView(HomeAssistantView):
    """Serve the frontend files."""

    url = "/sextant/{file_name}"
    # The panel is registered under a per-release path (see the panel
    # registration) so that every module URL changes on update; the version
    # segment is ignored here. Card resources should use it too: Home
    # Assistant's service worker can serve cached copies of these files first,
    # so only a new path keeps a card's relative sibling imports in step. The
    # unversioned path stays for resources registered before that.
    extra_urls = ["/sextant/v/{version}/{file_name}"]
    name = "sextant:frontend"
    requires_auth = False

    async def get(self, request, file_name, version=None):
        """Serve static files from the frontend folder."""
        frontend_path = FRONTEND_PATH / file_name

        _LOGGER.debug("Serving file: %s", frontend_path)

        # This view needs no login, so it must never leave its folder. Home
        # Assistant's request filter already rejects an encoded "../", but
        # that is its defence, not ours: only a plain file name, directly
        # inside the frontend folder, is served.
        if Path(file_name).name != file_name or frontend_path.parent != FRONTEND_PATH:
            return web.Response(status=404, text="File not found")

        if not frontend_path.is_file():
            _LOGGER.error(f"Requested file not found: {frontend_path}")
            return web.Response(status=404, text="File not found")

        response = web.FileResponse(path=str(frontend_path))
        # The panel's script.js/CSS change on every integration update. Without
        # an explicit directive, browsers cache these heuristically and keep
        # serving the old panel after an update. "no-cache" keeps the cached
        # copy but forces revalidation (a cheap 304 when unchanged, the new file
        # when it changed), so updates show up on a normal reload.
        response.headers["Cache-Control"] = "no-cache"
        # sextant-panel.js is loaded as an ES module (panel_custom), and browsers
        # refuse a module served with a non-JS MIME type. Force it rather than
        # trust the host's mimetypes registry (a Windows HA host can map .js to
        # text/plain, which would silently blank the panel).
        if file_name.endswith(".js"):
            response.headers["Content-Type"] = "text/javascript"
        return response

class SextantMapImageView(HomeAssistantView):
    """Serve a floor-plan image to a signed-in user.

    The images used to live under www/ and were fetchable by anyone who
    could reach the port. They now live in config/sextant_maps and come
    through here: a login is required, the name is pinned inside the folder
    and only image extensions are served.
    """

    url = "/api/sextant/map/{file_name}"
    name = "api:sextant:map"
    requires_auth = True

    async def get(self, request, file_name):
        hass = request.app["hass"]
        target = _safe_maps_child(maps_dir(hass), file_name, _ALLOWED_MAP_EXTS)
        if target is None or not target.is_file():
            return web.Response(status=404, text="No such map")
        response = web.FileResponse(path=str(target))
        response.headers["Cache-Control"] = "private, no-cache"
        # An .svg can carry script, and this is Home Assistant's own origin:
        # sandboxed, it renders as an image and runs nothing even when opened
        # in a tab of its own.
        response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response


class SextantSaveAPIText(HomeAssistantView):
    """Handle saving of Sextant coordinates to a text file."""

    url = "/api/sextant/save_text"
    name = "api:sextant:save_text"
    requires_auth = True

    async def post(self, request):
        """Handle saving coordinates to a text file."""
        if (denied := _admin_only(request)) is not None:
            return denied
        hass = request.app["hass"]
        if _too_large(request, MAX_MAP_UPLOAD_BYTES):
            return web.Response(status=413, text="Map file too large")
        data = await request.post()

        coordinates = data.get("coordinates")

        if not coordinates:
            return web.Response(status=400, text="Missing coordinates")
        # Reject a non-JSON layout blob before it can reach the store.
        try:
            coords_obj = json.loads(coordinates)
        except (ValueError, TypeError):
            return web.Response(status=400, text="Coordinates must be valid JSON")
        if (problem := layout_check.layout_problem(coords_obj)) is not None:
            return web.Response(status=400, text=f"Not saved: {problem}")

        maps_path = maps_dir(hass)

        try: # Persist the layout to the store + handle map upload/removal
            # Serialized with the calibration writers so read-modify-write
            # cycles on the layout cannot interleave.
            async with LAYOUT_LOCK:
                error = await self._write_save(hass, maps_path, data, coords_obj)
            if error is not None:
                return error
            # A calibration window may be sampling right now; hand it the
            # edited placements so a re-linked/added receiver starts matching
            # on the next dump instead of after the next window/solve cycle.
            refresh_receivers_from_coords(hass, coordinates)
            floors = coords_obj.get("floor", []) if isinstance(coords_obj, dict) else []
            _LOGGER.info(
                "Saved layout: %d floor(s), %d proxies, %d rooms",
                len(floors),
                sum(len(f.get("receivers") or []) for f in floors if isinstance(f, dict)),
                sum(len(f.get("zones") or []) for f in floors if isinstance(f, dict)),
            )
            return web.Response(status=200, text="Coordinates saved successfully")

        except Exception as e:
            _LOGGER.error(f"Failed to save coordinates: {e}")
            return web.Response(status=500, text="Failed to save coordinates")

    async def _write_save(self, hass, maps_path, data, coords_obj):
        """Validate all inputs, THEN persist; returns an error Response or None.

        Ordering matters: the new-floor map upload and the removal target are
        validated (and the upload read + size-checked) BEFORE the layout is
        saved, so a rejected upload can no longer strand the saved layout.
        Every filesystem target derived from client input is constrained to
        maps_path via _safe_maps_child (audit #2: path traversal / arbitrary
        write+delete). The layout goes to the Store (atomic); only the map
        images live under maps_path.
        """
        # --- Validate the optional new-floor map upload ---
        map_target = None
        map_bytes = None
        if data.get("new_floor") == "true":
            map_file = data.get("file")
            if not map_file:
                return web.Response(status=400, text="Missing file")
            map_target = _safe_maps_child(maps_path, map_file.filename, _ALLOWED_MAP_EXTS)
            if map_target is None:
                return web.Response(status=400, text="Invalid map filename")
            # Up to 25 MB off aiohttp's temp file: not on the event loop.
            # One byte past the limit is enough to know: never the whole file.
            map_bytes = await hass.async_add_executor_job(map_file.file.read, MAX_MAP_UPLOAD_BYTES + 1)
            if len(map_bytes) > MAX_MAP_UPLOAD_BYTES:
                return web.Response(status=413, text="Map file too large")

        # --- Validate the optional removal target ---
        # No extension allowlist here: a map stored under any earlier-accepted
        # extension must stay deletable (the allowlist is an UPLOAD guard, not a
        # reason to strand an existing floor). Containment still applies, and
        # the layout/calibration files are explicitly protected.
        remove_target = None
        remove_file = data.get("remove")
        if remove_file:
            remove_target = _safe_maps_child(maps_path, remove_file, None)
            if remove_target is None or remove_target.name in _PROTECTED_MAPS_FILES:
                return web.Response(status=400, text="Invalid remove target")

        # --- Inputs valid: persist. Map first (so the saved layout never names
        # a map that failed to write), then the layout, then delete the old map. ---
        if map_target is not None:
            # A second editor adding the same floor: its upload must not replace the first's map.
            if await hass.async_add_executor_job(_map_taken, maps_path, map_target.name):
                return web.Response(status=409, text=f"A map named {map_target.name} is already there: pick another floor name")
            try:
                async with aiofiles.open(map_target, "wb") as f:
                    await f.write(map_bytes)
            except Exception as e:
                _LOGGER.error(f"Failed to save maps: {e}")
                return web.Response(status=500, text="Failed to save maps")

        # The editor sends its whole copy of the layout, loaded when the page
        # opened: merged like layout/save, so what the server owns (proxy
        # corrections, calibration, thing names and colours set elsewhere
        # since) is not put back to that copy's older values.
        from .ws import merge_editor_layout  # noqa: PLC0415 - ws imports this module

        await save_layout(hass, merge_editor_layout(get_layout_for_edit(hass), coords_obj))

        # Never delete the map we just wrote (a replace with the same filename).
        if remove_target is not None and remove_target != map_target:
            try:
                await hass.async_add_executor_job(_unlink_if_exists, remove_target)
                _LOGGER.info(f"Removed file: {remove_target.name}")
            except Exception as e:
                _LOGGER.error(f"Failed to remove file {remove_target.name}: {e}")
                return web.Response(status=500, text="Failed to remove file")
        return None


def _unlink_if_exists(path):
    """Delete a file that may be gone already (runs in the executor)."""
    if path.exists():
        path.unlink()


def list_map_files(maps_path):
    """Map image file names on disk (runs in the executor)."""
    with os.scandir(maps_path) as entries:
        return [
            entry.name
            for entry in entries
            # The same list the upload accepts: a map uploaded as a GIF or SVG
            # was saved but never offered.
            if entry.is_file() and os.path.splitext(entry.name)[1].lower() in _ALLOWED_MAP_EXTS
        ]


def list_thing_icons(icons_path):
    """Custom thing icons as picker options (runs in the executor)."""
    if not os.path.isdir(icons_path):
        return []
    with os.scandir(icons_path) as entries:
        return [
            {"value": f"/local/sextant_icons/{entry.name}", "label": entry.name}
            for entry in entries
            if entry.is_file() and entry.name.lower().endswith((".png", ".svg", ".jpg", ".jpeg", ".webp", ".gif"))
        ]


class SextantUploadThingIconAPI(HomeAssistantView):
    """API to upload custom thing icons."""

    url = "/api/sextant/upload_thing_icon"
    name = "api:sextant:upload_thing_icon"
    requires_auth = True

    async def post(self, request):
        if (denied := _admin_only(request)) is not None:
            return denied
        hass = request.app["hass"]
        if _too_large(request, MAX_ICON_UPLOAD_BYTES):
            return web.Response(status=413, text="Icon file too large (2 MB max)")
        data = await request.post()
        icon_file = data.get("icon")
        if not icon_file:
            return web.Response(status=400, text="Missing icon")

        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(icon_file.filename).name)
        if not safe_name or Path(safe_name).suffix.lower() not in _ALLOWED_ICON_EXTS:
            return web.Response(status=400, text="Icons must be png, jpg, webp or gif")
        icon_bytes = await hass.async_add_executor_job(icon_file.file.read, MAX_ICON_UPLOAD_BYTES + 1)
        if len(icon_bytes) > MAX_ICON_UPLOAD_BYTES:
            return web.Response(status=413, text="Icon file too large (2 MB max)")

        icons_path = hass.config.path("www/sextant_icons")
        try:
            await aiofiles.os.makedirs(icons_path, exist_ok=True)
            target_path = Path(icons_path) / safe_name
            async with aiofiles.open(target_path, "wb") as f:
                await f.write(icon_bytes)
        except Exception as e:
            _LOGGER.error(f"Failed to upload thing icon: {e}")
            return web.Response(status=500, text="Failed to upload icon")

        return web.json_response({
            "icon_url": f"/local/sextant_icons/{safe_name}",
            "icon_name": safe_name,
        })


class SextantCordsAPI(HomeAssistantView):
    """API endpoint that returns apitricords."""

    url = "/api/sextant/cords"
    name = "api:sextant:cords"
    requires_auth = True

    def __init__(self, hass):
        """Spara referens till hass"""
        self.hass = hass

    async def get(self, request):
        """Return apitricords from hass.data."""
        apitricords = self.hass.data.get(DOMAIN, {}).get("apitricords", {})

        if not apitricords:
            return web.json_response({"error": "No data available"}, status=404)

        return web.json_response(apitricords)

# Trilateration function

def _finite_xy(pt) -> bool:
    """The first two values of ``pt`` are finite numbers."""
    try:
        return math.isfinite(float(pt[0])) and math.isfinite(float(pt[1]))
    except (TypeError, ValueError, IndexError):
        return False


def _placed(receiver) -> bool:
    """A receiver placed on its plan with a finite x and y."""
    c = receiver.get("cords") if isinstance(receiver, dict) else None
    return (isinstance(c, dict) and all(isinstance(c.get(k), (int, float)) and not isinstance(c.get(k), bool)
                                        and math.isfinite(c[k]) for k in ("x", "y")))


def _solver_weight(pt, scale) -> float:
    """The weight trilaterate() gives a weighted point: its reliability over
    the clamped measured slant squared, per square metre so it reads the same
    on every floor's scale. The panel scales its signal lines by it."""
    min_wr = MIN_WEIGHT_RADIUS_M * scale if scale else 1e-3
    wrad = pt[4] if len(pt) > 4 else pt[2]
    w = float(pt[3]) / max(float(wrad), min_wr) ** 2
    return round(w * (scale or 1.0) ** 2, 4)


def trilaterate(known_points, bounds=None, min_weight_radius=1e-3, stable_hint=None):
    """Weighted least-squares position fit.

    known_points are (x, y, r[, w[, wr]]) tuples. The optional w is a per-point
    reliability in [0, 1] (1 = fully trusted); it multiplies the geometric
    1/r^2 weight, so a spiky reading pulls the fit less without being dropped.
    Missing w defaults to 1. The optional wr overrides r as the RADIUS USED IN
    THE GEOMETRIC WEIGHT (the residual always uses r): live callers pass the
    measured slant (px) here, so a height-corrected projection that collapsed
    to the floor cannot buy itself dominant 1/r^2 influence — following the
    4-tuple form with collapsed projected radii reintroduces exactly the 1.7.0
    hijack. min_weight_radius clamps whichever weight radius is in use.

    bounds, when given as (minx, miny, maxx, maxy), constrains the solution to
    the floor's extent: the fit then finds the best position WITHIN the map,
    which lands on the boundary when an unconstrained fit would escape it.

    min_weight_radius clamps the radius used in the 1/r^2 WEIGHT (never the
    residual). Callers pass a physical floor in pixels (MIN_WEIGHT_RADIUS_M x
    floor scale): a near-zero radius — device at the receiver, or a slant range
    fully consumed by a known mount height — is an honest reading, but its
    weight must stay finite or that single receiver decides the whole fit. The
    default keeps the bare no-scale fallback safe against division by zero.

    stable_hint, when given, is an (x, y) the caller already believes is close
    (typically last cycle's own fix) because nothing has moved much since. It
    tries ONE solve from there first instead of the usual multi-start battery;
    only when that fails to converge does it fall back to the full battery
    below, so a hint can only save work, never cost accuracy.
    """
    num_points = len(known_points)

    if num_points < 3: # Make sure there are enough points (min 3) to do a trilataration
        _LOGGER.error("At least three known points are required for trilateration.")
        return None

    # The per-point arrays are built ONCE here, not rebuilt inside the
    # objective: least_squares calls the objective (and the Jacobian) many
    # times per solve, and at this problem size the Python loop that used to
    # live in there cost far more than the arithmetic it performed.
    px = np.fromiter((p[0] for p in known_points), dtype=float, count=num_points)
    py = np.fromiter((p[1] for p in known_points), dtype=float, count=num_points)
    pr = np.fromiter((p[2] for p in known_points), dtype=float, count=num_points)
    rel = np.fromiter((p[3] if len(p) > 3 else 1.0 for p in known_points),
                      dtype=float, count=num_points)
    # Weight radius: the MEASURED slant when supplied (5th element), else the
    # fit radius. Height correction can legitimately collapse the projected
    # radius to the minimum while the measured slant is ~dz (metres) —
    # weighting by the projection handed such a receiver ~100x influence and
    # the fit snapped onto it (1.7.0 regression).
    wrad = np.fromiter((p[4] if len(p) > 4 else p[2] for p in known_points),
                       dtype=float, count=num_points)
    # reliability x geometric (1/r^2) weight, pre-rooted: the residual is
    # sqrt(w) * (distance - r), so sqrt() belongs here rather than per call.
    sqrt_w = np.sqrt(rel / np.maximum(wrad, min_weight_radius) ** 2)

    # Plain lists for the fit: at a dozen receivers floats beat arrays.
    fit_args = (px.tolist(), py.tolist(), pr.tolist(), sqrt_w.tolist())

    # MULTI-START. The soft_l1 objective is multi-modal once gross outliers are
    # present, and a single descent from the centroid can settle in a basin
    # that is not the best one — a trust region is no more immune to this than
    # any other local method. Solving from a few cheap, physically-motivated
    # starts and keeping the lowest-cost result measured (tools/solver_bench.py,
    # 2400 fits over the real floorplan geometry) as a median error improvement
    # of ~17 cm and p95 from 9.9 m to 5.6 m. At two parameters the extra solves
    # are nearly free.
    #
    #   1. receiver centroid — always plausible, and inside any bounds.
    #   2. the SMALLEST-radius receiver — the strongest single prior on where
    #      the thing is.
    #   3. the 1/r^2-weighted centroid — leans the same way as (2) without
    #      committing to one receiver.
    if bounds is not None:
        minx, miny, maxx, maxy = bounds
        lo, hi = [minx, miny], [maxx, maxy]
    else:
        lo, hi = [-np.inf, -np.inf], [np.inf, np.inf]

    # The fits run on the pure-numpy Levenberg-Marquardt solver in
    # solver_numpy.py rather than scipy's least_squares. Benchmarked on this
    # install's real floorplans (tools/solver_bench.py, 3000 fits, 15%
    # gross outliers): identical convergence, median accuracy 1.08 m vs
    # 1.08 m for scipy with the same multi-start, p95 6.1 m vs 6.0 m. The
    # positioning hot path therefore no longer needs scipy at all; the
    # calibration solver still does, until it is reworked.
    result = None
    if stable_hint is not None:
        hint = np.clip(np.asarray(stable_hint, dtype=float), lo, hi)
        r = fit_point(*fit_args, hint, (lo, hi), SOLVER_ROBUST_F_SCALE, xtol=SOLVER_XTOL)
        if r.success:
            result = r

    if result is not None:
        x, y = result.x
        return x, y

    i_near = int(np.argmin(pr))
    wcen = 1.0 / np.maximum(pr, 1e-9) ** 2
    starts = [
        np.array([float(px.mean()), float(py.mean())]),
        np.array([float(px[i_near]), float(py[i_near])]),
        np.array([float((px * wcen).sum() / wcen.sum()),
                  float((py * wcen).sum() / wcen.sum())]),
    ]
    starts = [np.clip(s, lo, hi) for s in starts]

    # Skip a start that is effectively one already tried: with few receivers
    # the three candidates often coincide, and a duplicate solve buys nothing.
    unique_starts = []
    for s in starts:
        if not any(np.allclose(s, u, rtol=0, atol=1e-6) for u in unique_starts):
            unique_starts.append(s)

    # One call solves every start and keeps the lowest robust cost (the cost
    # is the same objective for every start, so it is directly comparable).
    result = fit_point(
        *fit_args, unique_starts[0], (lo, hi), SOLVER_ROBUST_F_SCALE,
        extra_starts=unique_starts[1:], xtol=SOLVER_XTOL,
    )

    if result is None or not result.success:
        # Non-convergence is an expected, handled outcome on ill-conditioned
        # input — a floor whose readings don't agree, or the self-test's
        # leave-one-out on a corner/degenerate receiver. Every caller treats
        # None as "not a contender" / "unsolved", so this is DEBUG, not ERROR
        # (it was spamming the log once the periodic self-test began running).
        _LOGGER.debug("Trilateration did not converge for %d points; skipping.", len(known_points))
        return None
    x, y = result.x # Extract the calculated coordinates
    return x, y # return the result


# --- Receiver self-localization: a zero-setup, ground-truthed accuracy bench --
# Every receiver's true position is known (it is placed on the map) and Bermuda
# measures the distance between scanners, so each receiver's position can be
# solved from the OTHERS' measured distances -- through the SAME trilaterate() +
# per-receiver correction + slant the live thing uses -- and compared to where
# it actually is (leave-one-out). This measures the SOLVER, per-receiver
# calibration, and geometry with no parked beacon and no hand-measured truth.
# It does NOT exercise the temporal filtering (a static, always-fresh anchor has
# no motion to smooth or stale readings to reject), and it is an OPTIMISTIC
# bound on real thing accuracy: calibration is fit on these very inter-receiver
# links, and receiver-to-receiver paths (ceiling height, clean line of sight)
# are easier than a body-worn beacon's. Consumed by tools/sextant_eval.py `selftest`.
SELFTEST_MIN_SAMPLES = 3  # need a median over at least this many raw distances
SELFTEST_SENSOR_INTERVAL = 1800  # refresh the accuracy sensor every 30 min


def _selftest_receivers(coords):
    """slug -> {entity, x, y, scale, floor, height, correction} for every placement."""
    out = {}
    if not isinstance(coords, dict):
        return out
    for floor in coords.get("floor", []):
        scale = floor.get("scale")
        if not scale:
            continue
        for rec in floor.get("receivers", []):
            cords = rec.get("cords") or {}
            eid = rec.get("entity_id")
            if not eid or cords.get("x") is None or cords.get("y") is None:
                continue
            height = rec.get("height")
            corr = rec.get("correction")
            out[str(eid)] = {
                "entity": str(eid),
                "x": float(cords["x"]),
                "y": float(cords["y"]),
                "scale": float(scale),
                "floor": floor.get("name"),
                "height": float(height) if isinstance(height, (int, float)) and 0 <= height <= 10 else None,
                "correction": float(corr) if isinstance(corr, (int, float)) and corr > 0 else 1.0,
            }
    return out


def _selftest_floor_bounds(coords, receivers):
    """Per-floor solver bounds = extent of ALL placed receivers + zone polygons
    (+10% margin), mirroring the live solve (update_trilateration_and_zone).

    Keyed on the floor so a left-out perimeter receiver's own known position
    still lies inside the feasible box — bounding only to the OTHER receivers
    would clamp it and inflate its error.
    """
    xs_by, ys_by = {}, {}
    for r in receivers.values():
        xs_by.setdefault(r["floor"], []).append(r["x"])
        ys_by.setdefault(r["floor"], []).append(r["y"])
    if isinstance(coords, dict):
        for floor in coords.get("floor", []):
            name = floor.get("name")
            for zone in floor.get("zones", []) or []:  # no-go zones still bound the floor
                for c in (zone.get("cords") or []):
                    if isinstance(c, dict) and c.get("x") is not None and c.get("y") is not None:
                        xs_by.setdefault(name, []).append(float(c["x"]))
                        ys_by.setdefault(name, []).append(float(c["y"]))
    out = {}
    for name, xs in xs_by.items():
        ys = ys_by[name]
        margin = 0.1 * max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
        out[name] = (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)
    return out


def _point_in_ring(x, y, ring):
    """Ray-casting point-in-polygon; a point on the boundary counts as inside."""
    inside = False
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            x_int = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x <= x_int:
                inside = not inside
    return inside


def _selftest_rooms(coords):
    """floor name -> [(room name, ring)] from the layout's rooms, in drawn order.

    No-go areas are not rooms. Legacy rectangle zones stored their corners in
    scan order, so those four are ordered around their centroid first (the
    same rule _floor_zone_polygons applies).
    """
    rooms = {}
    if not isinstance(coords, dict):
        return rooms
    for floor in coords.get("floor", []):
        entries = []
        for zone in floor.get("zones") or []:
            if not isinstance(zone, dict) or zone.get("no_go"):
                continue
            name = zone.get("entity_id") or zone.get("zone_id")
            ring = [(float(c["x"]), float(c["y"])) for c in (zone.get("cords") or [])
                    if isinstance(c, dict) and c.get("x") is not None and c.get("y") is not None]
            if not name or len(ring) < 3:
                continue
            if not zone.get("poly") and len(ring) == 4:
                cx = sum(x for x, _y in ring) / 4
                cy = sum(y for _x, y in ring) / 4
                ring.sort(key=lambda pt: math.atan2(pt[1] - cy, pt[0] - cx))
            entries.append((str(name), ring))
        rooms[floor.get("name")] = entries
    return rooms


def _room_at(rooms, x, y):
    """The first room on the floor containing (x, y), else None."""
    for name, ring in rooms or []:
        if _point_in_ring(x, y, ring):
            return name
    return None


# A proxy the self-test calls misplaced: located at least this far from its
# placement, by at least this many proxies, whose ranges miss the located spot
# by no more than MISPLACED_MAX_FIT_M (median) and by under MISPLACED_FIT_RATIO
# of what they miss the placement by.
MISPLACED_MIN_ERROR_M = 3.0
MISPLACED_MIN_HEARERS = 5
MISPLACED_MAX_FIT_M = 2.0
MISPLACED_FIT_RATIO = 0.5


def _range_misfit_m(pts, x, y, scale):
    """Median of how far each proxy's projected range misses the point (m)."""
    return float(np.median([abs(math.hypot(px - x, py - y) - pr) for px, py, pr, _slant in pts])) / scale


def run_selftest(hass, samples=None, corrections=None, floors=None):
    """Leave-one-out receiver self-localization accuracy against known positions.

    ``corrections`` overrides the layout's per-receiver correction factors
    ({slug: factor}); ``floors`` restricts the receivers solved to those floor
    names. Together they let calibration judge a candidate set of corrections
    on one floor with the metric that matters, before writing anything.

    Solves on the RAW inter-receiver distances Sextant collects for calibration
    (median per link), not the Bermuda-filtered distance sensor the live thing
    reads — so the numbers also exclude Bermuda's own smoothing.

    ``samples`` may be a pre-snapshotted ``{"tx|rx": [floats]}`` taken on the
    event loop; callers running this in the executor MUST pass one, since the
    live calibration deques are appended to on the loop and iterating them off
    thread would race ("deque mutated during iteration"). Defaults to the live
    samples for direct/synchronous callers.
    """
    coords = get_layout(hass)
    receivers = _selftest_receivers(coords)
    for slug, factor in (corrections or {}).items():
        if slug in receivers and isinstance(factor, (int, float)) and factor > 0:
            receivers[slug]["correction"] = float(factor)
    floor_bounds = _selftest_floor_bounds(coords, receivers)
    rooms = _selftest_rooms(coords)
    if floors is not None:
        wanted = {str(f) for f in floors}
        receivers = {slug: r for slug, r in receivers.items() if str(r["floor"]) in wanted}
    if samples is None:
        samples = get_calibration_state(hass).get("samples", {})

    def _measured_m(target, rx):
        # The live thing sees the beacon (target) transmit and a receiver hear
        # it, so use exactly that direction ("target|rx") and the receiver's gain.
        vals = [float(v) for v in samples.get(f"{target}|{rx}", [])
                if isinstance(v, (int, float)) and v > 0]
        if len(vals) < SELFTEST_MIN_SAMPLES:
            return None
        return float(np.median(vals))

    solved, unsolved = [], []
    for slug, tgt in receivers.items():
        pts = []
        for oslug, o in receivers.items():
            if oslug == slug or o["floor"] != tgt["floor"]:
                continue
            raw = _measured_m(slug, oslug)
            if raw is None:
                continue
            d = raw * o["correction"]  # receiving scanner's correction (live path)
            horizontal = d
            if tgt["height"] is not None and o["height"] is not None:
                dz = o["height"] - tgt["height"]
                # Same floored projection as the live path (singularity guard;
                # the floor never exceeds the raw slant).
                floor_sq = min(d * d, MIN_WEIGHT_RADIUS_M * MIN_WEIGHT_RADIUS_M)
                horizontal = math.sqrt(max(d * d - dz * dz, floor_sq))
            # (x, y, projected radius, measured slant) in pixels — the slant is
            # the weight radius, mirroring the live solve.
            pts.append((o["x"], o["y"], horizontal * tgt["scale"], d * tgt["scale"]))
        room = _room_at(rooms.get(tgt["floor"]), tgt["x"], tgt["y"])
        if len(pts) < 3:
            unsolved.append({"entity": slug, "floor": tgt["floor"], "room": room, "heard_by": len(pts)})
            continue
        fix = trilaterate(
            [(px, py, pr, 1.0, psl) for (px, py, pr, psl) in pts],
            bounds=floor_bounds.get(tgt["floor"]),
            min_weight_radius=MIN_WEIGHT_RADIUS_M * tgt["scale"],
        )
        if fix is None:
            unsolved.append({"entity": slug, "floor": tgt["floor"], "room": room, "heard_by": len(pts), "reason": "no convergence"})
            continue
        err_px = math.hypot(fix[0] - tgt["x"], fix[1] - tgt["y"])
        error_m = err_px / tgt["scale"]
        fit_m, placed_fit_m = (_range_misfit_m(pts, x, y, tgt["scale"]) for x, y in ((fix[0], fix[1]), (tgt["x"], tgt["y"])))
        row = {
            "entity": slug, "floor": tgt["floor"], "room": room,
            "known": [round(tgt["x"], 1), round(tgt["y"], 1)],
            "est": [round(float(fix[0]), 1), round(float(fix[1]), 1)],
            "error_m": round(error_m, 3),
            "heard_by": len(pts),
            "fit_m": round(fit_m, 2), "placed_fit_m": round(placed_fit_m, 2),
        }
        # Probably drawn in the wrong place, not just ranged badly: enough
        # proxies hear it, they agree with each other on a spot well away from
        # the placement, and their ranges fit that spot far better.
        if (error_m >= MISPLACED_MIN_ERROR_M and len(pts) >= MISPLACED_MIN_HEARERS
                and fit_m <= MISPLACED_MAX_FIT_M and fit_m <= MISPLACED_FIT_RATIO * placed_fit_m):
            row["misplaced"] = True
            row["est_room"] = _room_at(rooms.get(tgt["floor"]), float(fix[0]), float(fix[1]))
        solved.append(row)
    return {
        "receivers": solved,
        "unsolved": unsolved,
        "counts": {"placed": len(receivers), "solved": len(solved), "unsolved": len(unsolved)},
        # Floors in layout order and their rooms, so the breakdown can list a
        # room that has no proxy in it at all (a thing there is placed from
        # its neighbours' proxies, which is worth knowing).
        "floors": [f.get("name") for f in (coords.get("floor", []) if isinstance(coords, dict) else [])],
        "rooms": {floor: [name for name, _ring in entries] for floor, entries in rooms.items()},
    }


def _error_stats(rows):
    """solved / cep50 / cep95 / max / worst for a group of solved receivers."""
    errs = np.array([r["error_m"] for r in rows], dtype=float)
    worst = max(rows, key=lambda r: r["error_m"])
    return {
        "solved": len(rows),
        "cep50_m": round(float(np.percentile(errs, 50)), 3),
        "cep95_m": round(float(np.percentile(errs, 95)), 3),
        "max_m": round(float(errs.max()), 3),
        "worst": worst.get("entity"),
    }


def selftest_breakdown(result):
    """The self-test per floor and per room: which parts of the house the
    proxies place well and which they do not.

    ``floors`` has one row per floor in layout order; ``rooms`` one row per
    room per floor (rooms with no proxy inside them included, with
    ``solved`` 0 and no error figures), plus a ``room: None`` row for proxies
    placed outside every room. Within a floor the rooms come worst first,
    rooms without a proxy last. A whole-house CEP95 hides exactly this: a
    house can read 7 m overall because one basement room reads 7 m while
    the rest sit under 2 m.
    """
    solved = [r for r in result.get("receivers", []) if isinstance(r.get("error_m"), (int, float))]
    unsolved = result.get("unsolved", []) or []
    known_rooms = result.get("rooms", {}) or {}
    order = list(result.get("floors") or [])
    for r in solved + unsolved:
        if r.get("floor") not in order:
            order.append(r.get("floor"))
    for f in known_rooms:
        if f not in order:
            order.append(f)

    floors, rooms = [], []
    for f in order:
        on_floor = [r for r in solved if r.get("floor") == f]
        row = {"floor": f, "solved": 0, "unsolved": sum(1 for u in unsolved if u.get("floor") == f)}
        if on_floor:
            row.update(_error_stats(on_floor))
        floors.append(row)

        names = list(known_rooms.get(f, []))
        for extra in sorted({r.get("room") for r in solved + unsolved if r.get("floor") == f} - set(names) - {None}):
            names.append(extra)
        floor_rooms = []
        for room in names + [None]:
            here = [r for r in on_floor if r.get("room") == room]
            missing = sum(1 for u in unsolved if u.get("floor") == f and u.get("room") == room)
            if room is None and not here and not missing:
                continue  # nothing placed outside the rooms: no row for it
            row = {"floor": f, "room": room, "solved": 0, "unsolved": missing}
            if here:
                row.update(_error_stats(here))
            floor_rooms.append(row)
        floor_rooms.sort(key=lambda r: (0 if r["solved"] or r["unsolved"] else 1, -(r.get("cep95_m") or 0.0), str(r["room"])))
        rooms.extend(floor_rooms)
    return {"floors": floors, "rooms": rooms}


def _selftest_summary(result):
    """(state, attributes) for the accuracy sensor from a run_selftest result.

    State is CEP95 in metres (lower is better), or None (-> "unknown") when no
    receiver was solvable. Attributes stay compact (no per-receiver list) so
    they don't bloat recorder history; the full detail is on /api/sextant/selftest.
    """
    recv = [r for r in result.get("receivers", []) if isinstance(r.get("error_m"), (int, float))]
    counts = result.get("counts", {})
    attrs = {
        "solved": counts.get("solved"),
        "placed": counts.get("placed"),
        "unsolved": counts.get("unsolved"),
    }
    if not recv:
        return None, attrs
    errs = np.array([r["error_m"] for r in recv], dtype=float)
    attrs["cep50_m"] = round(float(np.percentile(errs, 50)), 3)
    attrs["cep95_m"] = round(float(np.percentile(errs, 95)), 3)
    attrs["mean_m"] = round(float(errs.mean()), 3)
    attrs["max_m"] = round(float(errs.max()), 3)
    worst = max(recv, key=lambda r: r["error_m"])
    attrs["worst"] = f"{worst.get('entity')} ({worst.get('error_m')} m)"
    by_floor = {}
    for r in recv:
        by_floor.setdefault(r.get("floor"), []).append(r["error_m"])
    attrs["per_floor_cep95_m"] = {
        f: round(float(np.percentile(v, 95)), 3) for f, v in by_floor.items()
    }
    by_room = {}
    for r in recv:
        if r.get("room"):
            by_room.setdefault(f"{r.get('floor')} / {r['room']}", []).append(r["error_m"])
    attrs["per_room_cep95_m"] = {
        k: round(float(np.percentile(v, 95)), 3) for k, v in by_room.items()
    }
    return attrs["cep95_m"], attrs


HISTORY_DEFAULT_POINTS = 3000
HISTORY_MAX_QUERY_POINTS = 20000


async def async_run_selftest(hass):
    """run_selftest on the current calibration samples, off the event loop.
    The sample deques are snapshotted HERE (on the loop) before handing to
    the executor, so iterating them off-thread can't race calibration's ingest."""
    samples = {k: list(v) for k, v in get_calibration_state(hass).get("samples", {}).items()}
    return await hass.async_add_executor_job(run_selftest, hass, samples)


class SextantSelfTestAPI(HomeAssistantView):
    """Read-only receiver leave-one-out self-localization accuracy (see run_selftest)."""

    url = "/api/sextant/selftest"
    name = "api:sextant:selftest"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request):
        if (denied := _admin_only(request)) is not None:
            return denied
        data = await async_run_selftest(self.hass)
        data["breakdown"] = selftest_breakdown(data)
        return web.json_response(data)
