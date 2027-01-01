import aiofiles
import aiofiles.os
import time
from pathlib import Path
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.frontend import async_remove_panel
from homeassistant.components import panel_custom
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import device_registry as dr
from homeassistant.const import UnitOfLength
from homeassistant.util.unit_conversion import DistanceConverter
from homeassistant.util import slugify
import numpy as np
from scipy.optimize import least_squares
import voluptuous as vol
import logging
import asyncio
import math
import os
import json
import re
import copy
import types
from collections.abc import Mapping
import difflib
from shapely.geometry import Point, Polygon
from shapely.ops import nearest_points, unary_union
try:
    from shapely.validation import make_valid as shapely_make_valid
except ImportError:  # very old shapely
    shapely_make_valid = None
from asyncio import Lock, Queue, wait_for, TimeoutError

from .calibration import (
    BPSCalibrationAPI,
    async_restore_calibration_state,
    async_shutdown_calibration,
    save_calibration_state,
    async_start_auto_if_enabled,
    get_calibration_state,
    refresh_receivers_from_coords,
)
from .storage import (
    BPS_FILE_LOCK,
    get_bps_data,
    get_bps_data_for_edit,
    load_bps_data,
    MAP_IMAGE_EXTS,
    maps_dir,
    migrate_legacy,
    save_bps_data,
)
from .const import ACCURACY_ENTITY_ID, IDENTITY_LINKS_KEY, SURVEY_CAPTURE_KEY
from .access import admin_only, is_admin
from . import history as history_mod
from . import links as links_mod
from .survey import BPSSurveyAPI, async_setup_survey, async_shutdown_survey, get_survey_manager
from .robot_calibration import get_robot_calibration
from . import floor_edit
from .survey_core import identity_link_kind
from . import placement as placement_mod
from .zone_adjust import adjust_zones, adjust_subzones
from .const import DEFAULT_UPDATE_INTERVAL, OPTION_UPDATE_INTERVAL, clamp_update_interval

_LOGGER = logging.getLogger(__name__)

DOMAIN = "bps"
OPTION_SHOW_SIDEBAR_PANEL = "show_sidebar_panel"
FRONTEND_PATH = Path(__file__).parent / "frontend"
LEGACY_BPS_ENTITY_PATTERN = re.compile(r"^sensor\.(.+)_\1_bps_(zone|floor)$")

# Global data (the layout now lives in the Store; see storage.get_bps_data)
state_change_lock = Lock()
state_change_counter = {}
update_queue = Queue()
tracked_listeners = {}
tracked_entities = []
new_global_data = {}
secToUpdate = 1
# A scanner Bermuda hasn't heard for this long is treated as offline; the
# liveness is polled from dump_devices every RECEIVER_DUMP_INTERVAL seconds.
RECEIVER_OFFLINE_SECS = 30
RECEIVER_DUMP_INTERVAL = 15
apitricords = []
# A tracker not detected by any receiver for this long disappears from the
# map and its zone/floor sensors go to unknown. Override with a top-level
# "position_timeout" (seconds) in bpsdata.txt.
STALE_POSITION_SECS = 300

# --- Stale distance readings (per receiver, per tracker) ----------------------
# A distance_to sensor keeps its last value when its scanner stops hearing the
# tracker: the reading goes STUCK rather than unavailable (most visible on
# Bermuda's unfiltered distance entities, which have no timeout of their own).
# Fed to the solver, a stuck radius anchors the fix to a receiver that can no
# longer see the device. Readings older than this are dropped from the solve;
# override with a top-level "reading_max_age" (seconds) in the layout, or set it
# to 0 to disable the gate entirely.
READING_MAX_AGE_SECS = 30

# --- Output-position smoothing (constant-velocity Kalman filter) -------------
# The published position is smoothed with a constant-velocity 2D Kalman filter
# (state [x, y, vx, vy]) instead of a fixed-length moving average. Unlike the
# old 3-sample mean, the filter carries a motion model, so it lags less while a
# tracker is walking and settles more while it is still, and it adapts its gain
# to the estimated uncertainty rather than weighting every past fix equally.
#
# The noise parameters are defined in METRES (and metres/second) and converted
# into each floor's pixel space via the floor scale, so the filter behaves the
# same on maps of any resolution. They are deliberately "trusting": BPS already
# reads Bermuda's smoothed rssi_distance (20-sample average + velocity gate), so
# the trilateration fixes fed in here are not raw-RSSI noisy. Tune KF_MEAS_NOISE_M
# up for more smoothing, or KF_ACCEL_NOISE_MS2 up for a snappier response.
KF_MEAS_NOISE_M = 1.5        # per-fix position uncertainty (m); larger = smoother
KF_ACCEL_NOISE_MS2 = 0.5     # expected acceleration (m/s^2); larger = more responsive
KF_INIT_VEL_UNC_MS = 1.0     # initial velocity uncertainty (m/s) at (re)init
KF_MAX_DT_S = 10.0           # cap the prediction step so a gap can't blow up P
KF_MAX_GAP_S = 30.0          # gap beyond which state is reset (tracker was away)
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

# Uploaded floor-plan maps: accepted image extensions and a size cap. Client
# filenames are never trusted for filesystem paths (see _safe_maps_child).
# .jfif/.jpe are ordinary JPEG variants a browser's image/jpeg picker yields.
# They live in config/bps_maps (storage.maps_dir), which Home Assistant does
# not serve; clients load them through BPSMapImageAPI with their login.
_ALLOWED_MAP_EXTS = MAP_IMAGE_EXTS
MAX_MAP_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB
# Content types for the map view, pinned rather than guessed: a host's
# mimetypes registry can lack .avif/.jfif or map an extension oddly.
_MAP_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jfif": "image/jpeg", ".jpe": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".avif": "image/avif",
}
# Non-map files that once lived in the maps folder and must never be deletable
# via the save_text "remove" field (that field only drops an old map image).
_PROTECTED_MAPS_FILES = {"bpsdata.txt", "bps_calibration_state.json"}
# Tracker icons land in www/bps_icons, which Home Assistant serves to anyone
# at /local/bps_icons/ with a content type guessed from the extension. Images
# only: an uploaded .html would run as part of the Home Assistant site.
_ALLOWED_ICON_EXTS = frozenset({".png", ".jpg", ".jpeg", ".jfif", ".jpe", ".webp", ".svg"})
MAX_ICON_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
# Longest to wait on Bermuda's dump_devices before treating it as unavailable,
# so a hung/slow service can't stall the liveness or calibration loops.
DUMP_DEVICES_TIMEOUT_S = 10.0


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
    try:
        base = Path(maps_path).resolve()
        target = (base / name).resolve()
    except (OSError, ValueError):
        # A name the filesystem can't even look up (an embedded NUL from a
        # "%00" in the URL raises ValueError out of resolve()) is not a
        # file this folder holds. Without this the public frontend view
        # answered such a request with a 500 and a logged traceback.
        return None
    try:
        if not target.is_relative_to(base):
            return None
    except AttributeError:  # Python < 3.9 (HA is 3.12+; defensive only)
        if base != target and base not in target.parents:
            return None
    return target

# --- Receiver mount heights (optional per-receiver "height", metres) ---------
# Bermuda's distance estimates are line-of-sight SLANT ranges, but the map
# solve is 2D: a ceiling probe reading 2.3 m to a tracker right below it is
# really ~0.6 m away horizontally. When a receiver's mount height is set in
# the panel, the vertical leg is removed before trilateration
# (horizontal = sqrt(slant^2 - dz^2)). Trackers are assumed to be carried at
# TRACKER_HEIGHT_M above the floor; override with a top-level
# "tracker_height" (metres) in bpsdata.txt.
TRACKER_HEIGHT_M = 1.0

# --- Per-tracker reference-power trim (issue #92) -----------------------------
# Bermuda turns RSSI into distance with an exponential path-loss model,
# d = 10 ** ((ref_power - rssi) / (10 * attenuation)). Cheap beacons vary in
# transmit power, so one Bermuda ref_power can read consistently long or short
# for a given tag. BPS can't change Bermuda's config, but an offset of `delta`
# dB on ref_power is exactly a MULTIPLICATIVE scale on every distance from that
# tracker: 10 ** (delta / (10 * attenuation)). So a per-tracker offset (stored
# in metres-free dB under the top-level "tracker_ref_offsets" map) is applied
# here as a distance factor — tunable live from the panel while watching the
# map, and portable back into Bermuda's own ref_power once a value is found.
# The exponent below is Bermuda's default attenuation; a user whose Bermuda
# uses a different one still gets a monotonic trim, just on a slightly
# different dB scale (this is a relative knob, not a calibrated instrument).
PATH_LOSS_EXPONENT = 3.0
TRACKER_REF_OFFSET_MAX_DB = 20.0  # +/- range accepted from the panel/API
# Slant->horizontal legitimately produces very short radii (tracker nearly
# under a ceiling probe). The solver's geometric 1/r^2 weight would explode
# there and let that one receiver dominate the fit, so for WEIGHTING (not for
# the residual) radii are clamped to this physical minimum, converted to each
# floor's pixel scale.
MIN_WEIGHT_RADIUS_M = 0.5

# --- Floor election by hypothesis competition ---------------------------------
# The floor used to be elected by the single nearest receiver — one noisy
# reading through a ceiling could steal the tracker for a cycle (kitchen <->
# bedroom flapping, issue #94). Now every plausible floor is SOLVED and
# SCORED: the fit's agreement with all of that floor's receivers feeds a
# smoothed per-floor probability, and the elected floor only changes when a
# challenger clearly and persistently outscores the incumbent.
FLOOR_CANDIDATES = 3         # solve at most this many floors per cycle
FLOOR_PROB_SMOOTHING = 0.7   # EMA weight on the previous probability
FLOOR_SWITCH_MARGIN = 0.05   # probability lead that starts/keeps a challenge
FLOOR_SWITCH_CYCLES = 3      # consecutive leading cycles before the floor switches
FLOOR_DARK_GRACE_CYCLES = 3  # cycles a dark incumbent holds everything frozen
FLOOR_RESIDUAL_SCALE_M = 2.0 # weighted RMS residual (m) at which fit quality = 0.5
COVERAGE_TARGET_N = 5.0      # heard receivers at which the coverage term saturates

# No-go zones (issue #60): areas a tracker can't physically be — the upper
# footprint of a double-height foyer/great room open to the floor below.
# When a floor's fit lands in one of its no-go zones the fit is impossible on
# THAT floor, so its election confidence is multiplied down: the competition
# then prefers the floor where the same spot is a real room (the open space
# means that floor's receivers already hear the tracker and solve it as a
# candidate). The penalty only DOWN-WEIGHTS — a no-go floor that is the sole
# candidate still wins and its position is snapped out to the nearest allowed
# zone — so a tracker is never left position-less.
NO_GO_CONF_PENALTY = 0.15
# When snapping a fix out of dead space, grow the no-go footprint by this many
# pixels before subtracting it from the allowed region, so the snap target's
# boundary sits clear of the (boundary-inclusive) no-go edge rather than
# exactly on it — otherwise the snapped point still reads as "in the no-go
# zone" to covers()-based tests.
NO_GO_SNAP_MARGIN_PX = 3.0

# Per-tracker election state, all reset when the tracker is pruned:
# smoothed floor probabilities (entity -> {floor name: P}), the pending
# challenge (a floor out-scoring the incumbent, counted per cycle: entity ->
# {"floor": name, "count": n}), and how many consecutive cycles the incumbent
# floor has been dark (unsolvable) while a competitor solved.
_floor_probability = {}
_floor_challenge = {}
_floor_dark_cycles = {}

# Per-tracker Kalman state: entity -> {"x": np.array(4), "P": np.array(4,4),
# "ts": float, "floor": str}. Reset on floor change, long gap, or prune.
_kf_position_state = {}


def _tracker_height(data, entity=None):
    """Assumed tracker height above the floor (m) for slant correction.

    Precedence: the device's own entry in "tracker_heights" (set per tracker
    in the panel — an ankle beacon at 0.1 m and a phone at 1.0 m need
    different vertical legs), then the top-level "tracker_height" override,
    then the 1.0 m default. Out-of-range/garbage values fall through.
    """
    if isinstance(data, dict):
        per_tracker = data.get("tracker_heights")
        if entity is not None and isinstance(per_tracker, dict):
            configured = per_tracker.get(entity)
            # not-bool: isinstance(True, int) holds in Python, so a hand-edited
            # true/false would otherwise read as a valid 1.0/0.0 m height.
            if isinstance(configured, (int, float)) and not isinstance(configured, bool) \
                    and 0 <= configured <= 5:
                return float(configured)
        configured = data.get("tracker_height")
        if isinstance(configured, (int, float)) and not isinstance(configured, bool) \
                and 0 <= configured <= 5:
            return float(configured)
    return TRACKER_HEIGHT_M


HISTORY_FLUSH_INTERVAL = 60  # s between appends of buffered history to disk


def get_position_history(hass):
    """The per-install position history, created on first use."""
    bucket = hass.data.setdefault(DOMAIN, {})
    hist = bucket.get("_history")
    if hist is None:
        hist = bucket["_history"] = history_mod.PositionHistory(
            history_mod.history_config(get_bps_data(hass)))
    return hist


def history_dir(hass):
    """Where the NDJSON day segments live (under .storage, never web-served)."""
    return hass.config.path(".storage", history_mod.HISTORY_DIRNAME)


def _history_lock(hass):
    """Serialises every history disk operation (flush, prune, restore, clear).

    Without it a Clear can be undone: the periodic flush drains the queue and
    hands it to the executor, the Clear deletes the segments, and then the
    append lands - putting the forgotten positions back on disk, where the next
    restart reads them in again. The per-tracker rewrite has the mirror problem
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
    layout = get_bps_data(hass)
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
    hist.configure(history_mod.history_config(get_bps_data(hass)))
    # Age every track, not just the ones that recorded this cycle: a tracker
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
        _LOGGER.warning("BPS position history could not be restored: %s", e)
        return
    hist.adopt(loaded)
    hist.mark_all_gaps()
    ents = hist.entities()
    _LOGGER.info("BPS position history restored: %d points across %d trackers",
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


def _tracker_ref_offset(data, entity):
    """This tracker's ref-power trim in dB (0.0 when unset). See issue #92."""
    if not isinstance(data, dict) or entity is None:
        return 0.0
    offsets = data.get("tracker_ref_offsets")
    if not isinstance(offsets, dict):
        return 0.0
    value = offsets.get(entity)
    # not-bool: isinstance(True, int) holds in Python, so a hand-edited
    # true/false would otherwise read as a valid +1 dB trim.
    if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and abs(value) <= TRACKER_REF_OFFSET_MAX_DB:
        return float(value)
    return 0.0


def _tracker_distance_factor(data, entity):
    """Multiplicative distance scale from this tracker's ref-power trim.

    A ref_power offset of `delta` dB scales every distance by
    10 ** (delta / (10 * attenuation)) in Bermuda's path-loss model, so a
    positive trim reads the tracker as FARTHER and a negative one as nearer.
    Returns 1.0 (no-op) when no trim is configured.
    """
    offset = _tracker_ref_offset(data, entity)
    if offset == 0.0:
        return 1.0
    return 10.0 ** (offset / (10.0 * PATH_LOSS_EXPONENT))


def _floor_scale(data, entity, floor_name):
    """Pixels-per-metre for a tracker's elected floor (None if unknown)."""
    for ent in data:
        if ent.get("entity") == entity:
            for floor in ent["data"]["floor"]:
                if floor["name"] == floor_name:
                    return floor.get("scale")
    return None


def _jump_weight(r, prev_r, min_wr):
    """Soft down-weight for a radius that jumped since the previous update.

    Radii are clamped to the physical minimum for the comparison: a tracker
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


def _kalman_position_update(entity, floor_name, meas, scale, bounds, now=None):
    """Constant-velocity Kalman filter on the trilaterated pixel position.

    ``meas`` is the newest ``(x, y)`` fix in this floor's pixel space. Noise is
    specified in metres via the module KF_* constants and scaled to pixels with
    ``scale`` (pixels per metre) so the smoothing is resolution-independent. The
    state is (re)initialised at the measurement with zero velocity whenever there
    is no prior state, the elected floor changed (coordinates live in a different
    pixel space), or the gap since the last fix exceeds KF_MAX_GAP_S (the tracker
    was out of range, so its velocity is meaningless). Returns the filtered
    ``(x, y)`` clipped to ``bounds``; the raw fix is what feeds the filter, so the
    estimate is never biased by zone snapping applied downstream.

    ``now`` is the time the fix's readings were read (update_receiver_radii
    stamps it); without one, the time of this call.
    """
    s = scale if isinstance(scale, (int, float)) and scale > 0 else 1.0
    r_var = (KF_MEAS_NOISE_M * s) ** 2          # measurement variance (px^2)
    a_var = (KF_ACCEL_NOISE_MS2 * s) ** 2       # accel variance (px^2/s^4)
    zx, zy = float(meas[0]), float(meas[1])
    now = time.time() if now is None else now
    st = _kf_position_state.get(entity)

    def _clip(px, py):
        if bounds is None:
            return px, py
        minx, miny, maxx, maxy = bounds
        return min(max(px, minx), maxx), min(max(py, miny), maxy)

    if st is None or st["floor"] != floor_name or now - st["ts"] > KF_MAX_GAP_S:
        v_var = (KF_INIT_VEL_UNC_MS * s) ** 2
        _kf_position_state[entity] = {
            "x": np.array([zx, zy, 0.0, 0.0], dtype=float),
            "P": np.diag([r_var, r_var, v_var, v_var]).astype(float),
            "ts": now,
            "floor": floor_name,
        }
        return _clip(zx, zy)

    dt = min(max(now - st["ts"], 1e-3), KF_MAX_DT_S)
    x, P = st["x"], st["P"]
    F = np.array(
        [[1, 0, dt, 0], [0, 1, 0, dt], [0, 0, 1, 0], [0, 0, 0, 1]], dtype=float
    )
    # Piecewise white-noise-acceleration process covariance, per axis.
    dt2 = dt * dt
    dt3 = dt2 * dt
    dt4 = dt3 * dt
    q_axis = np.array([[dt4 / 4.0, dt3 / 2.0], [dt3 / 2.0, dt2]]) * a_var
    Q = np.zeros((4, 4))
    Q[np.ix_([0, 2], [0, 2])] = q_axis  # x, vx
    Q[np.ix_([1, 3], [1, 3])] = q_axis  # y, vy

    # Predict.
    x = F @ x
    P = F @ P @ F.T + Q
    # Update with the position measurement.
    H = np.array([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=float)
    R = np.diag([r_var, r_var]).astype(float)
    z = np.array([zx, zy], dtype=float)
    S = H @ P @ H.T + R
    K = P @ H.T @ np.linalg.inv(S)
    x = x + K @ (z - H @ x)
    P = (np.eye(4) - K @ H) @ P

    st["x"], st["P"], st["ts"], st["floor"] = x, P, now, floor_name
    return _clip(float(x[0]), float(x[1]))


def cleanup_legacy_bps_registry_and_states(hass: HomeAssistant):
    """Remove legacy duplicated BPS ids from entity registry and state machine."""
    entity_registry = er.async_get(hass)
    legacy_registry_ids = [
        entry.entity_id
        for entry in entity_registry.entities.values()
        if LEGACY_BPS_ENTITY_PATTERN.match(entry.entity_id)
    ]
    for entity_id in legacy_registry_ids:
        _LOGGER.info("Removing legacy BPS registry entity: %s", entity_id)
        entity_registry.async_remove(entity_id)

    legacy_state_ids = [
        state.entity_id
        for state in hass.states.async_all()
        if LEGACY_BPS_ENTITY_PATTERN.match(state.entity_id)
    ]
    for entity_id in legacy_state_ids:
        _LOGGER.info("Removing legacy BPS state: %s", entity_id)
        hass.states.async_remove(entity_id)

async def update_tracked_entities(hass):
    """Update tracked_entities with the result of the Jinja code once per second."""
    global tracked_entities, tracked_listeners, new_global_data
    global secToUpdate
    while True:
        # Receiver liveness and the self-localization accuracy sensor are
        # receiver-side diagnostics, independent of how many beacons are being
        # tracked — so they run on their own slow cadence at the TOP of the loop,
        # BEFORE the "too few trackers" early-continues below (otherwise a fresh
        # deploy, or any time nobody is home, would never publish them).
        now_ts = time.time()
        if now_ts - getattr(update_tracked_entities, "last_liveness", 0.0) >= RECEIVER_DUMP_INTERVAL:
            update_tracked_entities.last_liveness = now_ts
            await update_receiver_liveness(hass)

        # Which sensor each receiver's distance is read from, for probes
        # renamed after Bermuda made a tracker's sensors (links.py). Off the
        # per-second path: when the registry or the layout changed, else once
        # a minute (a probe going offline changes which sensors count).
        if links_mod.refresh_due(hass, now_ts):
            links_mod.refresh_identity_links(hass, now_ts)

        # Runs on the first tick too, so a fresh deploy shows a value quickly.
        # The scipy solves run in the executor so the loop is never blocked; the
        # calibration sample deques are snapshotted here on the loop thread first
        # to avoid a "mutated during iteration" race with calibration's ingest.
        if now_ts - getattr(update_tracked_entities, "last_selftest", 0.0) >= SELFTEST_SENSOR_INTERVAL:
            update_tracked_entities.last_selftest = now_ts
            try:
                samples = {k: list(v) for k, v in get_calibration_state(hass).get("samples", {}).items()}
                result = await hass.async_add_executor_job(run_selftest, hass, samples)
                state, attrs = _selftest_summary(result)
                update_bps_sensor_state(hass, ACCURACY_ENTITY_ID, state, attrs)
            except Exception as e:  # never let the diagnostic sensor stall tracking
                _LOGGER.warning("BPS self-test sensor update failed: %s", e)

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
                _LOGGER.warning("BPS position history flush failed: %s", e)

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
            tracked_entities = _bermuda_distance_sensor_ids(hass)

            await prune_stale_positions(hass)

            num_points = len(tracked_entities)
            if num_points == 0:
                _LOGGER.info("There are no devices present to track, sleep 10 seconds")
                await asyncio.sleep(10)
                continue  # Skip and start over
            if num_points < 3:
                _LOGGER.info("There are not enough trackers with available data to track, sleep 10 seconds")
                await asyncio.sleep(10)
                continue  # Skip and start over

            cleaned = [item.split("_distance_to_")[0].replace("sensor.", "") for item in tracked_entities]
            unique_values = list(set(cleaned))
            # Use a targeted per-entity clone to isolate mutable receiver fields
            # without deep-copying read-only floor zones/subzones/metadata.
            layout = get_bps_data(hass)
            # "source": the layout object the copy was made from. A survey's
            # capture notes when it changes (a save replaces it), to record
            # the layout a run was solved under.
            # "gen": the floor names it has (_floor_names_gen): a rename
            # landing while the pass runs makes the whole pass stale.
            new_global_data = [{"entity": ent, "data": _clone_layout_for_entity(layout), "source": layout,
                                "gen": _floor_names_gen} for ent in unique_values]

            await process_entities(hass, new_global_data)

        except Exception as e:
            _LOGGER.info(f"Error executing Jinja code: {e}")

        # Every X seconds (the update_interval option), but every second while
        # a robot survey records its tag: see _tracking_interval.
        await asyncio.sleep(_tracking_interval(hass))


def _clone_layout_for_entity(layout):
    """Return a per-entity clone of the BPS layout dict isolating only mutable fields.

    Per-entity processing (update_receiver_radii) only mutates receiver['distance']
    and receiver['cords']['r']. All other structures (floor zones, subzones,
    calibration, the tracker_* settings, floor metadata) are read-only during
    tracking and are shared by reference with the live layout instead of
    deep-copying the full layout every cycle. Tracking must therefore never
    write into them: tests/test_zone_cache.py runs the loop over a layout that
    refuses every write.
    """
    if not isinstance(layout, dict):
        return copy.deepcopy(layout)
    cloned = dict(layout)
    floors = layout.get("floor")
    if isinstance(floors, list):
        new_floors = []
        for fl in floors:
            if not isinstance(fl, dict):
                new_floors.append(copy.deepcopy(fl))
                continue
            fl_copy = dict(fl)
            receivers = fl.get("receivers")
            if isinstance(receivers, list):
                new_receivers = []
                for rec in receivers:
                    if not isinstance(rec, dict):
                        new_receivers.append(copy.deepcopy(rec))
                        continue
                    rec_copy = dict(rec)
                    cords = rec.get("cords")
                    if isinstance(cords, dict):
                        rec_copy["cords"] = dict(cords)
                    new_receivers.append(rec_copy)
                fl_copy["receivers"] = new_receivers
            new_floors.append(fl_copy)
        cloned["floor"] = new_floors
    return cloned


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
    tracker-to-scanner distances and must never feed BPS. Every place that
    enumerates distance sensors (device tracking, the receiver/beacon debug
    views, the receiver picker) goes through this, mirroring the same
    ``platform == "bermuda"`` guard ``sensor.get_filtered_entities`` already
    applies to the sensor-creation path.
    """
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
    slugs = set()
    with_reading = set()
    allowed = set(_bermuda_distance_sensor_ids(hass))
    for st in hass.states.async_all("sensor"):
        eid = st.entity_id
        if eid not in allowed:
            continue
        slug = eid.split("_distance_to_", 1)[1]
        slugs.add(slug)
        if st.state not in (None, "", "unknown", "unavailable"):
            with_reading.add(slug)
    return slugs, with_reading


_SCANNER_TOKEN_RE = re.compile(r"^[0-9a-f]{5,12}$")


def _scanner_token(slug):
    """The trailing hardware id Bermuda embeds in a scanner slug — the hex group
    derived from the device's MAC, e.g. 'master_bedroom_esp32c5_f17464' ->
    'f17464'. This survives renames of the human-readable prefix, so it is a
    stable identity for a physical scanner. None when the slug has no hex tail.
    """
    if not slug:
        return None
    last = str(slug).rsplit("_", 1)[-1].lower()
    return last if _SCANNER_TOKEN_RE.match(last) else None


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


def _placed_receivers(coordinates_json):
    """Placed receivers as (floor_name, entity_id slug, stored scanner_uid).

    Parsed defensively: a malformed or hand-edited bpsdata.txt yields [] rather
    than raising into a caller (diagnostics must never break read_text). Each
    entity_id must be a non-empty string — a non-string slug isn't a real
    scanner name and would be unhashable when callers build a set of slugs.
    """
    placed = []
    try:
        parsed = json.loads(coordinates_json)
        floors = parsed.get("floor") if isinstance(parsed, dict) else None
        for fl in floors if isinstance(floors, list) else []:
            if not isinstance(fl, dict):
                continue
            receivers_ = fl.get("receivers")
            for rec in receivers_ if isinstance(receivers_, list) else []:
                if isinstance(rec, dict) and isinstance(rec.get("entity_id"), str) and rec["entity_id"]:
                    placed.append((fl.get("name"), rec["entity_id"], rec.get("scanner_uid")))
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
    # Candidates for a re-link: live scanner slugs not already correctly placed.
    free = [s for s in slugs if s not in placed_slugs]
    unmatched = []
    for fname, slug, uid in placed:
        if slug in slugs:
            continue  # a real sensor exists (offline is a separate concern)
        unmatched.append({
            "entity_id": slug,
            "floor": fname,
            "suggested": _suggest_scanner(slug, uid, free),
        })
    unplaced = sorted(with_reading - placed_slugs)
    return {"unmatched_receivers": unmatched, "unplaced_scanners": unplaced}


def register_links_listener(hass):
    """A Bermuda distance sensor added, renamed or enabled: work out again
    which sensor each receiver is read from (the tracking loop does it). One
    listener, whatever the reloads; unload removes it."""
    old_unsub = hass.data.pop("bps_links_listener_unsub", None)
    if old_unsub:
        old_unsub()
    hass.data["bps_links_listener_unsub"] = hass.bus.async_listen(
        "entity_registry_updated", links_mod.on_registry_updated(hass))


def _registry_has(registry, entity_id):
    """Whether the entity registry has entity_id (False on any trouble)."""
    try:
        return registry is not None and registry.async_get(entity_id) is not None
    except Exception:  # noqa: BLE001 - a debug view's detail
        return False


def _scanner_linking(hass, coordinates_json):
    """Debug view for issue #64: for every placed receiver, the Bermuda distance
    sensors that feed it and each one's current state.

    This distinguishes the two failure modes David couldn't tell apart from the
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

    # A receiver read through its probe's identity (links.py): that tracker's
    # sensor named after the receiver isn't what BPS reads, the linked one is.
    states = {s["entity_id"]: s for rows_ in by_slug.values() for s in rows_}
    relinked = {}
    bucket = hass.data.get(DOMAIN) if isinstance(getattr(hass, "data", None), dict) else None
    links = (bucket or {}).get(IDENTITY_LINKS_KEY) or {}
    registry = er.async_get(hass) if links else None
    entries = links_mod.distance_entries(hass) if links else []
    for device, found in links.items():
        for slug, eid in (found or {}).items():
            st = states.get(eid)
            named = f"sensor.{device}_distance_to_{slug}"
            relinked.setdefault(slug, {})[device] = {
                "device": device, "entity_id": eid, "via": "identity",
                # survey_core.identity_link_kind: a new board's or a new
                # tracker device's _2 sensor, or another name?
                "kind": identity_link_kind(slug, eid, entries),
                # The sensor named after the receiver exists (enabled or
                # not, so the registry, not the states): another board's.
                "replaced": _registry_has(registry, named),
                "state": st["state"] if st else None}

    placed = _placed_receivers(coordinates_json)
    placed_slugs = {p[1] for p in placed}
    rows = []
    for fname, slug, uid in placed:
        linked = relinked.get(slug, {})
        sensors = [s for s in by_slug.get(slug, []) if s["device"] not in linked]
        sensors = sorted(sensors + list(linked.values()), key=lambda s: s["device"])
        reporting = _reporting(sensors)
        if not sensors:
            status = "unmatched"
        elif reporting:
            status = "live"
        else:
            status = "silent"
        rows.append({
            "entity_id": slug,
            "floor": fname,
            "scanner_uid": uid,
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
    """Every device in the registry, on any Home Assistant version, warning-free.

    Up to 2026.8, ``dev_reg.devices`` is a mapping keyed by device id: iterating
    it yields ids, and ``.values()`` is how you reach the entries. From 2026.9
    it is a read-only collection of the entries themselves, and every mapping
    use - ``.values()``, ``[id]``, ``.get()``, even ``hasattr(devices,
    "values")`` - logs a deprecation and stops working in 2027.9. So the shape
    is told apart with isinstance, which never touches the attributes that
    report.
    """
    devices = dev_reg.devices
    return devices.values() if isinstance(devices, Mapping) else devices


def _build_device_availability(hass):
    """Maps for the device-availability tier: slug -> device, device -> entities.

    A device slug that isn't unique is dropped (ambiguous) so a stale/duplicate
    device can't decide a receiver's status. That includes the copies HA 2026.8
    made when it split every device shared by several integrations - same
    name, so same slug. Pooling those back into one was tried and rejected: a
    proxy's sibling copy is typically a router's device_tracker, whose state is
    never "unavailable", so a dead proxy read as alive - and the Lovelace card,
    which this tier mirrors, can't see the split at all.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    slug_to_device = {}
    ambiguous = set()
    for d in _iter_registry_devices(dev_reg):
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
      4. Distance heuristic (last resort): working if some tracker got a reading
         through it recently. Only reached for a scanner with no liveness and no
         mapped device (6 of this install's receivers, whose device name doesn't
         slugify to the receiver id). An *up* scanner is caught by tier 1, so
         this can't misfire when every tracked device leaves home — it only
         decides a scanner that is both absent from the dump and deviceless.
    A receiver no tier can resolve at all is left ONLINE (never flagged).
    """
    dom = hass.data.setdefault(DOMAIN, {})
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
    slug_to_device, device_entities = _build_device_availability(hass)

    def device_online(slug):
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

    def is_online(slug):
        age = ages.get(slug)
        if age is not None:
            return (age + elapsed) <= RECEIVER_OFFLINE_SECS
        st = hass.states.get(f"binary_sensor.{slug}_status")
        if st and st.attributes.get("device_class") == "connectivity":
            return _state_looks_online(st.state)
        resolved = device_online(slug)
        if resolved is not None:
            return resolved
        # tier 4: distance heuristic (last resort). Matches the card: a receiver
        # here is online only while some tracker reads a distance through it.
        return slug in with_reading

    dom["rl_offline"] = sorted(s for s in receivers if not is_online(s))


def _state_distance_m(state):
    """A Bermuda distance sensor's state in metres. Raises ValueError when the
    state isn't a number (unavailable, unknown).

    Bermuda's distance_to sensors can report in feet or meters, chosen per
    entity. The floor scale and the calibration corrections are both in meters,
    so normalize to meters first — otherwise a feet sensor reads ~3.28x too far
    (treated as metres), inflating its circle and pulling the trilateration
    toward it."""
    distance = float(state.state)
    unit = state.attributes.get("unit_of_measurement")
    if unit in DistanceConverter.VALID_UNITS and unit != UnitOfLength.METERS:
        distance = DistanceConverter.convert(distance, unit, UnitOfLength.METERS)
    return distance


def _survey_capture(hass, entity):
    """The robot survey's per-cycle callback for this tracker, or None (almost
    always: only the tag a running survey measures has one)."""
    bucket = getattr(hass, "data", None)
    bucket = bucket.get(DOMAIN) if isinstance(bucket, dict) else None
    captures = bucket.get(SURVEY_CAPTURE_KEY) if isinstance(bucket, dict) else None
    return captures.get(entity) if isinstance(captures, dict) else None


def _tracking_interval(hass):
    """Seconds until the next tracking pass.

    The update_interval option, except while a robot survey records a tag
    (it has a capture hook): then every second, as the survey was built for.
    Each stop counts the fixes it hears after its settle time and wants a few,
    so at 10 s some stops would fail as "tag not heard" for want of passes.
    """
    bucket = getattr(hass, "data", None)
    bucket = bucket.get(DOMAIN) if isinstance(bucket, dict) else None
    captures = bucket.get(SURVEY_CAPTURE_KEY) if isinstance(bucket, dict) else None
    if isinstance(captures, dict) and captures:
        return min(secToUpdate, 1)
    return secToUpdate


async def update_receiver_radii(hass, eids):
    """Update receiver 'r' values (pixels) and raw 'distance' (meters) for an entity"""
    tracker_h = _tracker_height(eids["data"], eids["entity"])
    tracker_factor = _tracker_distance_factor(eids["data"], eids["entity"])
    max_age = _reading_max_age(eids["data"])
    # A robot survey measuring this tracker gets the cycle's inputs as read:
    # {receiver: (metres before correction and trim, age s or None, dropped as
    # stale, {floor: correction})}, stale readings included, so a run can be
    # replayed exactly later.
    capture = _survey_capture(hass, eids["entity"])
    captured = {} if capture is not None else None
    # A receiver whose probe was renamed after Bermuda made this tracker's
    # sensors is read from the sensor for that probe, whatever it is called
    # (links.py); every other one by its name. {} for nearly every tracker.
    linked = links_mod.linked_sensors(hass, eids["entity"])
    # Each reading's age, read once a cycle: a receiver placed on two floors
    # is kept or dropped on both, and the capture's flag is that decision.
    ages = {}
    for floor in (f for f in eids["data"]["floor"] if f["scale"] is not None):
        for receiver in floor["receivers"]:
            entity_id = linked.get(receiver["entity_id"]) or \
                "sensor." + eids["entity"] + "_distance_to_" + receiver["entity_id"]
            rec_value = hass.states.get(entity_id)
            if rec_value is not None:
                # Drop a STUCK reading: when a scanner stops hearing the
                # tracker its distance sensor keeps the last value instead of
                # going unavailable, and that frozen radius would anchor the
                # fix to a receiver that can no longer see the device. Removing
                # "distance" takes this receiver out of the cycle's candidate
                # solve (see extract_candidate_floors).
                if entity_id not in ages:
                    age = _reading_age_secs(rec_value)
                    ages[entity_id] = (age, bool(max_age) and age is not None and age > max_age)
                age, stale = ages[entity_id]
                if captured is not None:
                    _capture_reading(captured, floor, receiver, rec_value, age, stale)
                if stale:
                    receiver.pop("distance", None)
                    _LOGGER.debug(
                        "Ignoring stale distance for %s (%.0fs old, max %.0fs)",
                        entity_id, age, max_age,
                    )
                    continue
                try:
                    distance = _state_distance_m(rec_value)   # metres, see there
                    # Per-receiver correction factor learned by the
                    # calibration (calibration.py); equivalent to a
                    # per-scanner RSSI offset in Bermuda's exponential model.
                    correction = receiver.get("correction")
                    if isinstance(correction, (int, float)) and correction > 0:
                        distance = distance * correction
                    # Per-TRACKER ref-power trim (issue #92): a tag whose
                    # transmit power differs from Bermuda's configured
                    # ref_power reads consistently long or short from EVERY
                    # receiver, which no per-receiver correction can fix.
                    # Applied before the slant leg so the height geometry sees
                    # the trimmed range, and included in the election distance
                    # below (a per-tracker constant, so cross-floor ordering
                    # for this tracker is unchanged).
                    distance = distance * tracker_factor
                    # Known mount height: the estimate is a slant range, so
                    # remove the vertical leg (mount height vs the assumed
                    # tracker height) to get the horizontal distance the 2D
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
                        dz = float(height) - tracker_h
                        # Floored: sqrt(d^2 - dz^2) has a singularity at
                        # d -> dz where its sensitivity blows up, and any
                        # d <= dz collapsed to EXACTLY 0. Bermuda's filtered
                        # distances are sustainedly biased low, so a filtered
                        # slant could sit below dz for many cycles and the
                        # collapsed radius (clamped to min weight radius at
                        # ~100x the weight of a 5 m receiver) dragged the fix
                        # onto that receiver — the 1.7.0 accuracy regression.
                        # The floor never exceeds the raw slant itself, so a
                        # receiver at ~tracker height (dz ~ 0, no singularity)
                        # keeps honest sub-floor readings like the no-height
                        # path does.
                        floor_sq = min(distance * distance,
                                       MIN_WEIGHT_RADIUS_M * MIN_WEIGHT_RADIUS_M)
                        horizontal = math.sqrt(max(distance * distance - dz * dz, floor_sq))
                    receiver["cords"]["r"] = floor["scale"] * horizontal
                    # Raw SLANT distance for the floor election: radii are in
                    # per-floor pixel scales and must not be compared across
                    # floors — and the dz correction must not leak in here
                    # either. sqrt(d^2 - dz^2) is only valid when the tracker
                    # is on the receiver's own floor, which is exactly what
                    # the election hasn't decided yet: electing on corrected
                    # values lets a high-mounted probe hearing the tracker
                    # through the slab shrink its through-floor slant and
                    # steal the election from the correct floor.
                    receiver["distance"] = distance
                except ValueError:
                    #_LOGGER.info(f"Invalid numerical value: {rec_value.state}")
                    pass
            else:
                #_LOGGER.info(f"Entity had no value: {receiver['entity_id']}")
                pass
    # One clock per tracker per pass: the time these readings were read is
    # both the survey capture's time and the Kalman's (process_entities hands
    # it on through the plan). The pass's executor job sits between reading
    # and publishing, so a clock read at publish time would step the filter
    # by a different dt than a replay of the capture does.
    now = time.time()
    eids["t"] = now
    if capture is not None:
        try:
            capture({"t": now, "trim": tracker_factor, "h": tracker_h,
                     "max_age": max_age, "readings": captured, "layout": eids.get("source"),
                     "via": linked})
        except Exception as e:  # noqa: BLE001 - a survey recording must never break tracking
            _LOGGER.debug("Robot survey capture for %s failed: %s", eids["entity"], e)


def _capture_reading(captured, floor, receiver, state, age, stale):
    """One receiver's reading for the survey capture, as update_receiver_radii
    reads it: metres before the correction and the trim, its age (None when
    the state carries no usable time), whether the loop dropped it as stale,
    and the correction it applies on this floor. A receiver placed on several
    floors gets one entry with each floor's correction: calibration solves
    them per floor. Never raises."""
    rid = receiver.get("entity_id")
    try:
        correction = receiver.get("correction")
        if not (isinstance(correction, (int, float)) and correction > 0):
            correction = 1.0
        entry = captured.get(rid)
        if entry is None:
            entry = captured[rid] = (_state_distance_m(state), age, stale, {})
        entry[3][floor.get("name")] = float(correction)
    except Exception:  # noqa: BLE001 - not a number (or worse): nothing to keep
        return


async def update_trilateration_and_zone(hass, new_global_data, entity):
    """Trilateration with floor hypothesis competition, soft radius-jump
    weighting and Kalman position smoothing.

    The floor used to be elected by the single nearest receiver before any
    position existed — one noisy reading through a ceiling could steal the
    tracker for a cycle (issue #94). Now the top FLOOR_CANDIDATES floors (by
    nearest receiver) are each SOLVED, scored by how well the fix explains
    that floor's whole receiver ensemble, folded into smoothed per-floor
    probabilities, and elected with incumbent hysteresis. The winning floor's
    fix continues into the unchanged Kalman/zone/publish pipeline.

    The work is in three parts, so that a whole pass can share one executor
    job (process_entities): _plan_floor_solves builds each candidate floor's
    solver input on the loop, _solve_floor_fits runs the scipy fits in the
    executor, and _publish_trilateration scores, elects and publishes on the
    loop. This runs the three for a single tracker.
    """
    plan = _plan_floor_solves(new_global_data, entity)
    fits = []
    if plan["jobs"]:
        fits = await hass.async_add_executor_job(_solve_floor_fits, plan["jobs"])
    await _publish_trilateration(hass, new_global_data, plan, fits)


def _plan_floor_solves(new_global_data, entity):
    """Which of the tracker's floors to solve this cycle, and the solver input.

    Runs on the loop. It reads the tracker's state (last radii, elected floor)
    but stores none of it: _publish_trilateration does that once the fits are
    back, so a pass cancelled while its solves are in the executor leaves no
    tracker half-updated. Returns {"entity", "candidates", "jobs", "floors",
    "new_last_r", "incumbent"}: jobs[i] is the (weighted, bounds,
    min_weight_radius) for trilaterate, floors[i] what scoring needs from the
    same floor.
    """
    # Store last r-values per sensor and entity (for soft radius-jump weighting).
    if not hasattr(update_trilateration_and_zone, "last_r_values"):
        update_trilateration_and_zone.last_r_values = {}
    if not hasattr(update_trilateration_and_zone, "last_floor"):
        update_trilateration_and_zone.last_floor = {}

    # The floor names the pass's copy of the layout has (stamped when it was
    # made): a rename since leaves them stale, however late this tracker is.
    gen = next((e.get("gen", _floor_names_gen) for e in new_global_data or []
                if isinstance(e, dict) and e.get("entity") == entity), _floor_names_gen)
    plan = {"entity": entity, "candidates": False, "jobs": [], "floors": [], "gen": gen}
    candidates = extract_candidate_floors(new_global_data, entity)
    if not candidates:
        return plan
    plan["candidates"] = True

    # Get previous r-values for this entity
    last_r = update_trilateration_and_zone.last_r_values.get(entity, {})

    # Remember radii for EVERY floor with data — not only the ones solved
    # below — so a floor stays jump-gated even while unelected or briefly
    # pushed out of the candidate cut (keys include the floor: radii are in
    # per-floor pixel scales and must not be compared across floors).
    new_last_r = {}
    for cand in candidates:
        new_last_r.update({(cand["name"], x, y): r for (x, y, r, _srad) in cand["cords"]})
    plan["new_last_r"] = new_last_r

    incumbent = update_trilateration_and_zone.last_floor.get(entity)
    plan["incumbent"] = incumbent

    # Only floors with enough receivers to trilaterate compete for the solve
    # slots: an unsolvable floor whose single through-slab receiver reads
    # short must not consume a slot and push the only solvable floor out.
    # The incumbent, when solvable, ALWAYS defends its title — even ranked
    # below the cut — so nearest-slant noise alone can never evict it.
    solvable = [c for c in candidates if len(c["cords"]) >= 3]
    to_solve = solvable[:FLOOR_CANDIDATES]
    if incumbent is not None and not any(c["name"] == incumbent for c in to_solve):
        inc_cand = next((c for c in solvable if c["name"] == incumbent), None)
        if inc_cand is not None:
            to_solve.append(inc_cand)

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
        for (x, y, r, slant_px) in cords:
            w = _jump_weight(r, last_r.get((floor_name, x, y)), min_wr)
            weighted.append((x, y, r, w, slant_px))

        # The device cannot be outside the floor: bound the solver to the
        # extent of the floor's receivers and zones (with some margin) so the
        # fitted position is the best point WITHIN the map, not a runaway fix
        # that would need clamping afterwards.
        zone_polys = list(_floor_zone_polygons(new_global_data, entity, floor_name))
        xs = [p[0] for p in weighted]
        ys = [p[1] for p in weighted]
        for _zone_id, polygon, _buffer_size, _no_go in zone_polys:
            minx, miny, maxx, maxy = polygon.bounds
            xs.extend((minx, maxx))
            ys.extend((miny, maxy))
        margin = 0.1 * max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
        floor_bounds = (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)

        plan["jobs"].append((weighted, floor_bounds, min_wr))
        plan["floors"].append({
            "name": floor_name,
            "weighted": weighted,
            "bounds": floor_bounds,
            "zone_polys": zone_polys,
            "scale": scale,
        })
    return plan


def _solve_floor_fits(jobs):
    """Run trilaterate() over planned (weighted, bounds, min_weight_radius) jobs.

    Runs in the executor. trilaterate reads only its arguments, and
    _plan_floor_solves built those fresh for this pass; nothing on the loop
    touches them until the fits are back. Each job yields its fix, None (did
    not converge) or the exception it raised, so one tracker's bad input
    costs only that tracker its cycle, as it did when every tracker ran in
    its own task.
    """
    fits = []
    for weighted, bounds, min_wr in jobs:
        try:
            fits.append(trilaterate(weighted, bounds=bounds, min_weight_radius=min_wr))
        except Exception as err:  # re-raised for its own tracker on the loop
            fits.append(err)
    return fits


async def _publish_trilateration(hass, new_global_data, plan, fits):
    """Score the fits, elect the floor and publish, on the loop.

    plan comes from _plan_floor_solves and fits from _solve_floor_fits over
    plan["jobs"], in the same order.
    """
    global apitricords

    entity = plan["entity"]
    if plan.get("gen", _floor_names_gen) != _floor_names_gen:
        # Planned before a floor rename, with the old names: publishing it
        # would undo _rename_floor_in_tracking. The next pass has the new ones.
        return
    if not plan["candidates"]:
        # No receiver reports any distance for this device: it is out of
        # range. The zone/floor sensors keep their last value (historical
        # behavior), but nearest-zone explicitly reports unknown.
        update_bps_sensor_state(hass, f"sensor.{entity}_bps_nearest_zone", "unknown")
        return

    incumbent = plan["incumbent"]
    solved = {}  # floor name -> everything the publish pipeline needs
    for floor, fix in zip(plan["floors"], fits, strict=True):
        if isinstance(fix, Exception):
            raise fix
        if fix is None:
            continue  # this floor's readings don't converge; not a contender
        floor_name = floor["name"]
        weighted = floor["weighted"]
        zone_polys = floor["zone_polys"]
        scale = floor["scale"]
        conf, rms_m, coverage = _score_floor_fit(fix, weighted, scale)
        # A fit landing in this floor's no-go zone is physically impossible
        # here (issue #60): down-weight it so the competition prefers the
        # floor where that spot is a real room. Down-weight, not eliminate —
        # a sole candidate still wins and is snapped out below.
        if _point_in_no_go(fix, zone_polys):
            conf *= NO_GO_CONF_PENALTY
        solved[floor_name] = {
            "fix": fix,
            "weighted": weighted,
            "bounds": floor["bounds"],
            "zone_polys": zone_polys,
            "scale": scale,
            "conf": conf,
            "rms_m": rms_m,     # kept for the elected floor's telemetry payload
        }

    # Store current r-values for next time
    update_trilateration_and_zone.last_r_values[entity] = plan["new_last_r"]

    if not solved:
        # No candidate floor has three converging receivers (historical
        # behavior: sensors keep their last value until pruned).
        return

    valid_floors = {
        f["name"]
        for e in new_global_data if e["entity"] == entity
        for f in e["data"]["floor"]
    }

    # The elected floor was renamed or deleted in the data file: that is a
    # change of world, not a dark blip — routing it into the grace below
    # would freeze the ghost name for the grace period and then elect
    # whichever OTHER floor inherited the stale probability mass. Reset the
    # whole election state instead (exactly like a prune), so this cycle's
    # fresh scores elect the renamed floor immediately.
    if incumbent is not None and incumbent not in valid_floors:
        _floor_probability.pop(entity, None)
        _floor_challenge.pop(entity, None)
        _floor_dark_cycles.pop(entity, None)
        update_trilateration_and_zone.last_floor.pop(entity, None)
        incumbent = None

    # Dark-incumbent grace: the elected floor blipping below three receivers
    # (or its solve failing) for a few cycles is a sensor hiccup, not
    # evidence the tracker moved — hold everything frozen: last published
    # values stand, probabilities are NOT updated (a competitor must not
    # accumulate election lead from the incumbent's blind cycles), and no
    # other floor inherits incumbency by forfeit. Only a disappearance
    # longer than the grace lapses the incumbency, and then the best solved
    # floor is adopted on its merits.
    if incumbent is not None and incumbent not in solved \
            and incumbent in _floor_probability.get(entity, {}):
        dark = _floor_dark_cycles.get(entity, 0) + 1
        if dark <= FLOOR_DARK_GRACE_CYCLES:
            _floor_dark_cycles[entity] = dark
            return
        incumbent = None  # dark beyond grace: incumbency lapses
    _floor_dark_cycles.pop(entity, None)
    probs = _update_floor_probabilities(
        entity, {f: s["conf"] for f, s in solved.items()}, valid_floors
    )
    lowest_floor_name, challenge = _elect_floor(
        probs, incumbent, solved, _floor_challenge.get(entity)
    )
    if challenge is None:
        _floor_challenge.pop(entity, None)
    else:
        _floor_challenge[entity] = challenge
    if lowest_floor_name is None:
        return  # nothing electable this cycle: keep last values

    if update_trilateration_and_zone.last_floor.get(entity) != lowest_floor_name:
        # The Kalman state holds pixel coordinates in the previously elected
        # floor's map space; it must not carry over to the newly elected floor.
        _kf_position_state.pop(entity, None)
        update_trilateration_and_zone.last_floor[entity] = lowest_floor_name

    elected = solved[lowest_floor_name]
    weighted = elected["weighted"]
    zone_polys = elected["zone_polys"]
    floor_bounds = elected["bounds"]
    scale = elected["scale"]
    tricords = elected["fix"]

    if tricords is not None:
        # Constant-velocity Kalman smoothing of the published position. The RAW
        # trilaterated fix feeds the filter (so the estimate is never biased by
        # the zone snapping applied below); the filtered output is clipped to the
        # floor bounds inside the helper.
        avg_x, avg_y = _kalman_position_update(
            entity, lowest_floor_name, tricords, scale, floor_bounds, now=plan.get("t")
        )

        # A fix outside every zone is physically implausible (BLE noise pushed
        # it into a wall or off the apartment): publish the nearest point on
        # the zone union instead. Snapping is applied to the filter OUTPUT only;
        # the filter state keeps the raw fix, so smoothing is not biased toward
        # the boundary.
        test_point = Point(float(avg_x), float(avg_y))
        snapped = snap_point_into_zones(zone_polys, test_point)
        if snapped is not None:
            test_point = snapped
            avg_x, avg_y = float(snapped.x), float(snapped.y)
        zone = find_zone_for_point(new_global_data, entity, lowest_floor_name, test_point)
        nearest_zone = find_nearest_zone(new_global_data, entity, lowest_floor_name, test_point)
        sub_zone, sub_parent = find_sub_zone_for_point(new_global_data, entity, lowest_floor_name, test_point)
        # parent_zone always names the enclosing main zone: the sub-zone's
        # declared parent when inside one, otherwise the current main zone.
        parent_zone = sub_parent if sub_parent else zone
        apitricords = update_or_add_entry(
            apitricords,
            {
                "ent": entity,
                "cords": [avg_x, avg_y],
                "zone": zone,
                "floor": lowest_floor_name,
                # The exact solver input (post-correction, post-filter), for
                # the panel's trilateration circles.
                "radii": [[float(pt[0]), float(pt[1]), float(pt[2])] for pt in weighted],
                # Smoothed floor-election probabilities, for debugging "why
                # did it pick this floor" (issue #94).
                "floors": {f: round(p, 3) for f, p in probs.items()},
                # Positioning telemetry for the eval harness (tools/bps_eval.py)
                # and the debug tab: the pre-Kalman, pre-snap trilaterated fix
                # next to the published (filtered + snapped) `cords`, so solver
                # bias can be told apart from filter lag; plus this fix's
                # weighted RMS residual (m) and the elected floor's confidence.
                # Both frontends read named fields, so these keys are inert.
                "raw": [round(float(tricords[0]), 2), round(float(tricords[1]), 2)],
                "rms_m": round(elected["rms_m"], 3),
                "conf": round(elected["conf"], 3),
                "updated": time.time(),
            },
        )
        await update_apitricords(hass, apitricords)
        # Feed the position history. Stored in METRES in this floor's frame, so
        # a later map re-export (which changes every pixel) cannot move the
        # past; the pixel projection happens at render time. A floor with no
        # scale has no metric frame, so its fixes are not recordable.
        if scale:
            try:
                get_position_history(hass).record(
                    entity, time.time(), avg_x / scale, avg_y / scale,
                    lowest_floor_name, scale, zone)
            except Exception as e:  # history must never break tracking
                _LOGGER.debug("Position history record failed for %s: %s", entity, e)
        update_bps_sensor_state(hass, f"sensor.{entity}_bps_zone", zone)
        update_bps_sensor_state(hass, f"sensor.{entity}_bps_nearest_zone", nearest_zone)
        update_bps_sensor_state(hass, f"sensor.{entity}_bps_floor", lowest_floor_name)
        update_bps_sensor_state(hass, f"sensor.{entity}_bps_sub_zone", sub_zone, {"parent_zone": parent_zone})

def update_or_add_entry(data, new_entry):
    for item in data:
        if item["ent"] == new_entry["ent"]:  # Check if "ent" already exists
            item["cords"] = new_entry["cords"]  # Update "cords"
            item["zone"] = new_entry["zone"]  # Update "zone"
            item["floor"] = new_entry["floor"]  # Floor the fix belongs to
            item["radii"] = new_entry["radii"]  # Solver input, for circles
            item["floors"] = new_entry["floors"]  # Election probabilities
            item["raw"] = new_entry["raw"]  # Pre-Kalman fix (telemetry)
            item["rms_m"] = new_entry["rms_m"]  # Fit residual, m (telemetry)
            item["conf"] = new_entry["conf"]  # Elected floor confidence
            item["updated"] = new_entry["updated"]  # Freshness for pruning
            return data

    # If "ent" was not found, add as new post
    data.append(new_entry)
    return data


async def prune_stale_positions(hass):
    """Drop trackers not detected by any receiver for the timeout period.

    Without this, a person who left home stayed on the map at their last
    position forever, and the zone/floor sensors kept the stale values.
    """
    global apitricords
    timeout = STALE_POSITION_SECS
    layout = get_bps_data(hass)
    if isinstance(layout, dict):
        configured = layout.get("position_timeout")
        if isinstance(configured, (int, float)) and configured > 0:
            timeout = configured

    now = time.time()
    stale_ents = {e["ent"] for e in apitricords if now - e.get("updated", now) > timeout}
    if not stale_ents:
        return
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
        # Drop the Kalman state too: a returning tracker should re-seed fresh
        # rather than predict velocity across the whole absence. Same for the
        # whole election state — probabilities, pending challenge, and the
        # INCUMBENCY itself: it may well come back on another floor, and an
        # hours-stale incumbent must not enjoy hysteresis against it (with
        # freshly-reset probabilities the margin could pin the wrong floor
        # indefinitely). Jump-gate radii from before the absence are equally
        # meaningless.
        _kf_position_state.pop(ent, None)
        _floor_probability.pop(ent, None)
        _floor_challenge.pop(ent, None)
        _floor_dark_cycles.pop(ent, None)
        getattr(update_trilateration_and_zone, "last_floor", {}).pop(ent, None)
        getattr(update_trilateration_and_zone, "last_r_values", {}).pop(ent, None)
        _LOGGER.info("Tracker %s not seen for %ss; clearing its position", ent, timeout)
        update_bps_sensor_state(hass, f"sensor.{ent}_bps_zone", "unknown")
        update_bps_sensor_state(hass, f"sensor.{ent}_bps_floor", "unknown")
        update_bps_sensor_state(hass, f"sensor.{ent}_bps_nearest_zone", "unknown")
        update_bps_sensor_state(hass, f"sensor.{ent}_bps_sub_zone", "unknown", {"parent_zone": "unknown"})

async def update_apitricords(hass, new_data):
    """Update apitricords in hass.data"""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["apitricords"] = new_data


def update_bps_sensor_state(hass, entity_id, state, attributes=None):
    """Update state (and optional extra attributes) on a registered BPS SensorEntity."""
    sensors_cache = hass.data.get("bps_sensors")
    if not sensors_cache:
        return
    sensor = sensors_cache.get(entity_id)
    if sensor is None:
        return
    sensor._state = state
    if attributes is not None:
        sensor._attrs = attributes
    sensor.async_write_ha_state()

@types.coroutine
def _let_loop_in():
    """Hand the event loop one iteration, as asyncio.sleep(0) does inside.

    Not asyncio.sleep(0) itself: tests drive the tracking loop by replacing
    asyncio.sleep and count each call as the end of a pass.
    """
    yield


async def process_entities(hass, new_global_data):
    """One tracking pass, with every tracker's solves in ONE executor job.

    The scipy fits are most of a pass, and they used to run on the event loop:
    each pass held up the rest of Home Assistant for its whole length. Now the
    loop does only the cheap parts: each tracker's receiver radii and solve
    plan, then a single executor job fits every planned floor of every
    tracker, then each tracker is scored and published. trilaterate is pure,
    so the job shares nothing with the loop.

    One job per pass, not one per solve: with a job per solve, every tracker's
    solve runs in its own worker thread at once, and those threads fight the
    loop for the GIL (on an 8-tracker layout that cost 24% more CPU and still
    left 30 ms loop steps). The loop also yields between trackers, so no single
    step holds it for more than one tracker's share. The caller awaits the
    pass before it sleeps, so passes never overlap; a pass cancelled at any of
    these awaits publishes nothing more.

    Every tracker still stands alone: one that raises misses this pass and
    the others publish. At the end the first failing tracker's error (in pass
    order, the one the gather used to raise) is re-raised, for the tracking
    loop to log as before.
    """
    plans = []   # (tracker's position in the pass, its plan)
    errors = {}  # tracker's position in the pass -> its error
    for index, eids in enumerate(new_global_data):
        try:
            await update_receiver_radii(hass, eids)
            plan = _plan_floor_solves(new_global_data, eids["entity"])
            plan["t"] = eids.get("t")  # when its readings were read (update_receiver_radii)
            plans.append((index, plan))
        except Exception as err:
            errors[index] = err
        await _let_loop_in()  # let the rest of Home Assistant in between trackers
    jobs = [job for _index, plan in plans for job in plan["jobs"]]
    fits = await hass.async_add_executor_job(_solve_floor_fits, jobs) if jobs else []
    start = 0
    for index, plan in plans:
        count = len(plan["jobs"])
        try:
            await _publish_trilateration(hass, new_global_data, plan, fits[start:start + count])
        except Exception as err:
            errors[index] = err
        start += count
        await _let_loop_in()
    if errors:
        raise errors[min(errors)]

def extract_candidate_floors(new_global_data, tmpentity):
    """Every floor hearing the tracker, ranked by its nearest receiver.

    Returns a list of {"name", "cords": [(x, y, r, slant_px), ...],
    "nearest_m"} sorted by nearest_m — slant_px is the measured (corrected)
    slant distance in this floor's pixels, carried alongside the projected
    radius r so the solver can weight by what was MEASURED rather than by the
    projection (whose height-corrected value can legitimately collapse to the
    minimum). The ranking compares raw slant distances (meters),
    not radii: radii are scaled into each floor's own pixel space, so
    comparing them across floors would let the floor with the smallest scale
    win regardless of where the tracker actually is. Ties (the same receiver
    placed on several floors) keep the data file's floor order. Each floor's
    cords feed that floor's own candidate solve — cords from different floors
    live in different pixel coordinate systems and never mix.
    """
    candidates = []
    for entity in new_global_data:
        if entity["entity"] != tmpentity:
            continue
        for floor in entity["data"]["floor"]:
            nearest, cords = float("inf"), []
            for receiver in floor["receivers"]:
                distance = receiver.get("distance")
                if distance is None or "r" not in receiver.get("cords", {}):
                    continue
                nearest = min(nearest, distance)
                cords.append((
                    receiver["cords"]["x"], receiver["cords"]["y"],
                    receiver["cords"]["r"], distance * floor["scale"],
                ))
            if cords:
                candidates.append({
                    "name": floor["name"],
                    "cords": cords,
                    "nearest_m": nearest,
                })
    candidates.sort(key=lambda c: c["nearest_m"])  # stable: file order breaks ties
    return candidates


def _score_floor_fit(fix, weighted, scale):
    """Score one candidate floor's solve. Returns (confidence, rms_m, coverage).

    Confidence blends how well the fix explains ALL of the floor's reporting
    receivers (weighted RMS residual, converted to metres so floors with
    different pixel scales compare fairly) with how many receivers corroborate
    it. Modelled on ESPresense's scenario confidence (fit quality + node
    coverage): the tracker's true floor tends to explain its whole receiver
    ensemble, while a wrong floor fits one loud through-slab reading and
    contradicts the rest.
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
    # Corroboration: how many receivers hear the tracker on this floor,
    # saturating at COVERAGE_TARGET_N. An absolute count, NOT a share of the
    # floor's placed receivers: a dead or unmatched placement must not
    # handicap its floor forever, and a tiny fully-reporting 3-receiver floor
    # must not out-cover a floor with 6 of 8 receivers reporting.
    coverage = min(1.0, n / COVERAGE_TARGET_N)
    return 0.5 * coverage + 0.5 * quality, rms_m, coverage


def _update_floor_probabilities(entity, scores, valid_floors=None):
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
    if valid_floors is not None:
        for floor in [f for f in probs if f not in valid_floors]:
            del probs[floor]
    total = sum(scores.values())
    for floor in set(probs) | set(scores):
        target = (scores.get(floor, 0.0) / total) if total > 0 else 0.0
        probs[floor] = FLOOR_PROB_SMOOTHING * probs.get(floor, 0.0) \
            + (1.0 - FLOOR_PROB_SMOOTHING) * target
    for floor in [f for f, p in probs.items() if p < 0.01]:
        del probs[floor]
    norm = sum(probs.values())
    if norm > 0:
        for floor in probs:
            probs[floor] /= norm
    return dict(probs)


def _elect_floor(probs, incumbent, solved, challenge):
    """Pick the floor to publish. Returns (floor, challenge_state).

    The caller guarantees the incumbent is either solved this cycle or None
    (a dark incumbent is handled by the grace hold upstream, and one dark
    beyond the grace loses its standing entirely — incumbency is never
    transferred by forfeit, it lapses).

    A solved incumbent only loses to a challenger that leads its probability
    by FLOOR_SWITCH_MARGIN for FLOOR_SWITCH_CYCLES consecutive cycles
    (challenge_state carries the count between cycles). The small margin
    filters share noise, the dwell filters single-cycle geometry flukes, and
    together they cannot permanently dead-band a genuinely better floor the
    way a large margin alone would — floor flapping was the disease
    (issue #94), a stuck wrong floor must not be the cure.
    """
    contenders = {f: p for f, p in probs.items() if f in solved}
    if not contenders:
        return None, None
    best = max(contenders, key=contenders.get)
    if incumbent is None or incumbent not in contenders:
        return best, None  # no standing incumbent: adopt the best immediately
    if best == incumbent or contenders[best] - contenders[incumbent] < FLOOR_SWITCH_MARGIN:
        return incumbent, None
    count = challenge["count"] + 1 if challenge and challenge.get("floor") == best else 1
    if count >= FLOOR_SWITCH_CYCLES:
        return best, None
    return incumbent, {"floor": best, "count": count}


_FLOOR_ZONE_POLY_CACHE: dict = {}
_FLOOR_SUBZONE_POLY_CACHE: dict = {}
_BUFFERED_POLY_CACHE: dict = {}
_SNAP_REGION_CACHE: dict = {}


def _get_buffered_polygon(polygon, buffer_size):
    """Return cached polygon.buffer(buffer_size) for immutable Shapely geometries."""
    key = (polygon, buffer_size)
    buffered = _BUFFERED_POLY_CACHE.get(key)
    if buffered is None:
        if len(_BUFFERED_POLY_CACHE) >= 1024:
            _BUFFERED_POLY_CACHE.clear()
        buffered = polygon.buffer(buffer_size)
        _BUFFERED_POLY_CACHE[key] = buffered
    return buffered


def _zone_cache_key(zone):
    """What _floor_zone_polygons reads from a zone, as a cache key.

    None for a zone it skips (fewer than 3 cords): those are never read
    further, so a malformed short zone keeps being ignored instead of raising.
    A zone this cannot describe (a point without y, a missing entity_id) makes
    it raise, and an odd entity_id (an array) makes the key unhashable; either
    way the caller builds that floor without the cache, so the tracking loop
    sees what it saw before the caches. The name's type is part of the key:
    1, 1.0 and True are equal, but each is reported as written.
    """
    cords = zone.get("cords") or ()
    if len(cords) < 3:
        return None
    entity_id = zone["entity_id"]
    return (type(entity_id), entity_id, bool(zone.get("poly")), bool(zone.get("no_go")),
            tuple((c["x"], c["y"]) for c in cords))


def _floor_zone_polygons(data, entity, floor_name):
    """Yield (zone entity_id, polygon, buffer_size, no_go) for the floor.

    no_go marks a zone a tracker can't be in (issue #60). Callers keep no-go
    zones for the solver bounds (they still bound the floor) but exclude them
    from zone assignment and snapping — a fix must never be reported as, or
    snapped into, dead space.
    """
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

    for entity_data in data:
        if entity_data["entity"] == entity:
            for floor in entity_data["data"]["floor"]:
                if floor["name"] == floor_name:
                    zones = floor["zones"]
                    try:
                        cache_key = (floor_name, tuple(_zone_cache_key(z) for z in zones))
                        cached = _FLOOR_ZONE_POLY_CACHE.get(cache_key)
                    except (TypeError, KeyError, AttributeError):
                        # A hand-edited zone (or floor name) the key can't
                        # describe or hash: build this floor uncached, so the
                        # tracking loop gets the answer, or the error, it got
                        # before the caches.
                        cache_key = cached = None
                    if cached is not None:
                        yield from cached
                        continue

                    built = []
                    for zone in zones:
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
                        built.append((zone["entity_id"], polygon, buffer_size, bool(zone.get("no_go"))))

                    result_tuple = tuple(built)
                    if cache_key is not None:
                        if len(_FLOOR_ZONE_POLY_CACHE) >= 256:
                            _FLOOR_ZONE_POLY_CACHE.clear()
                        _FLOOR_ZONE_POLY_CACHE[cache_key] = result_tuple
                    yield from result_tuple


def _point_in_no_go(point, zone_polys):
    """True if the point falls strictly inside any no-go zone in zone_polys.

    zone_polys is the (zone_id, polygon, buffer_size, no_go) list from
    _floor_zone_polygons. Accepts a shapely Point or an (x, y) pair. Uses
    strict containment (not boundary-inclusive covers): a no-go zone's edge is
    typically a physical railing, and a tracker genuinely ON the walkway there
    sits on that boundary — it must not be penalised as if over the void.
    """
    if not isinstance(point, Point):
        point = Point(float(point[0]), float(point[1]))
    return any(no_go and polygon.contains(point)
               for _zone_id, polygon, _buffer_size, no_go in zone_polys)


def find_zone_for_point(data, entity, floor_name, point):
    """Find zone for point, prioritize correct polygon, select nearest buffer if no correct zone matches.

    No-go zones (issue #60) are skipped: a tracker can't be in one, so a fix
    there is reported as belonging to the nearest real zone (or "unknown").
    """
    buffer_candidates = []
    for zone_id, polygon, buffer_size, no_go in _floor_zone_polygons(data, entity, floor_name):
        if no_go:
            continue
        # covers() also matches points on the polygon boundary.
        if polygon.covers(point):
            return zone_id  # Prioritize correct polygon
        if _get_buffered_polygon(polygon, buffer_size).contains(point):
            # Save candidate: (distance to edge, entity_id)
            # boundary works for Polygon and MultiPolygon alike.
            buffer_candidates.append((polygon.boundary.distance(point), zone_id))
    if buffer_candidates:
        # Select zone whose edge is closest to the point
        buffer_candidates.sort()
        return buffer_candidates[0][1]
    return "unknown"


def snap_point_into_zones(zone_polys, point):
    """Project a point onto valid (allowed, non-no-go) space.

    Returns the snapped Point, or None when the point is already in valid
    space (or there is nowhere valid to put it). No-go zones (issue #60) are
    subtracted from the allowed region — grown by NO_GO_SNAP_MARGIN_PX first —
    so a fix in dead space is pushed to the nearest genuinely-allowed point,
    clear of the boundary-inclusive no-go edge. This holds even when a no-go
    zone is drawn overlapping or nested inside an allowed room (subtraction
    carves the void out of the room), and when the floor's only zones are
    no-go (the point is at least pushed off the dead-space footprint).
    """
    snap_key = tuple((polygon, bool(no_go)) for _zone_id, polygon, _buffer_size, no_go in zone_polys)
    cached_region = _SNAP_REGION_CACHE.get(snap_key)
    if cached_region is None:
        allowed = [polygon for _zone_id, polygon, _buffer_size, no_go in zone_polys if not no_go]
        nogo = [polygon for _zone_id, polygon, _buffer_size, no_go in zone_polys if no_go]
        nogo_union = unary_union(nogo) if nogo else None
        nogo_blocks = nogo_union is not None and not nogo_union.is_empty

        valid = None
        if allowed:
            valid = unary_union(allowed)
            if nogo_blocks:
                # Grow-and-subtract: the snap target's boundary ends up
                # NO_GO_SNAP_MARGIN_PX outside the dead space, so the snapped point
                # is not still read as inside it by the boundary-inclusive tests.
                valid = valid.difference(nogo_union.buffer(NO_GO_SNAP_MARGIN_PX))
        nogo_boundary = nogo_union.buffer(NO_GO_SNAP_MARGIN_PX).boundary if nogo_blocks else None
        if len(_SNAP_REGION_CACHE) >= 256:
            _SNAP_REGION_CACHE.clear()
        cached_region = (valid, nogo_union, nogo_blocks, nogo_boundary)
        _SNAP_REGION_CACHE[snap_key] = cached_region
    else:
        valid, nogo_union, nogo_blocks, nogo_boundary = cached_region

    if valid is not None and not valid.is_empty:
        if valid.covers(point):
            return None  # already in valid space
        snapped, _ = nearest_points(valid, point)
        return snapped

    # No allowed space to land in. If the point sits in declared dead space,
    # at least push it just off the no-go footprint; otherwise leave it as-is.
    if nogo_blocks and nogo_union.covers(point):
        snapped, _ = nearest_points(nogo_boundary, point)
        return snapped
    return None


def find_nearest_zone(data, entity, floor_name, point):
    """The zone closest to the point, no matter how far away.

    Trilateration jitter can land a fix between two zones or outside the map
    entirely; this always names the closest zone on the elected floor (a point
    inside a zone has distance 0, so it matches find_zone_for_point there).
    Returns "unknown" only when the floor has no usable zones.
    """
    nearest_id = "unknown"
    nearest_distance = None
    for zone_id, polygon, _buffer_size, no_go in _floor_zone_polygons(data, entity, floor_name):
        if no_go:
            continue  # dead space is never "the nearest zone" (issue #60)
        distance = polygon.distance(point)
        if nearest_distance is None or distance < nearest_distance:
            nearest_id, nearest_distance = zone_id, distance
    return nearest_id


_SUBZONE_BUILD_FAILED = object()  # cached for a floor Shapely refuses to build


def _name_cache_key(name):
    """A name as a cache key: its value, its type, and a float's sign.

    1, 1.0 and True are equal, and so are 0.0 and -0.0, but each is reported
    as written, so an edit from one to another must miss.
    """
    if type(name) is float:
        return (float, name, math.copysign(1.0, name))
    return (type(name), name)


def _sub_zone_cache_key(sub):
    """What _build_floor_sub_zone_polygons reads from a sub-zone, as a cache key.

    None for a sub-zone it skips (fewer than 3 cords): its points are never
    read, so a broken draft keeps being ignored instead of raising. As with
    _zone_cache_key, a point this cannot describe makes it raise and an odd
    value (an array) makes the key unhashable, and the caller then builds the
    floor uncached. The name and the parent go in through _name_cache_key.
    """
    cords = sub.get("cords") or ()
    if len(cords) < 3:
        return None
    return (_name_cache_key(sub.get("entity_id")), _name_cache_key(sub.get("parent")),
            tuple((c["x"], c["y"]) for c in cords))


def _floor_sub_zone_cache_key(floor_name, floor):
    """Everything _build_floor_sub_zone_polygons reads from a floor, as a cache key.

    That is each zone's (zone_id or entity_id, entity_id) pair, which names
    the sub-zones' parents (so renaming a parent zone misses), and each
    sub-zone's _sub_zone_cache_key, all in their saved order. The zone_id is
    only looked up, never reported, so it needs no _name_cache_key.
    """
    parents = []
    for zone in floor.get("zones") or ():
        name = zone.get("entity_id")
        parents.append((zone.get("zone_id") or name, _name_cache_key(name)))
    return (floor_name, tuple(parents),
            tuple(_sub_zone_cache_key(sub) for sub in floor.get("subzones") or ()))


def _build_floor_sub_zone_polygons(floor):
    """Yield (sub-zone name, parent zone name, polygon) for one floor, uncached."""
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
        yield sub.get("entity_id"), zone_name_by_id.get(parent_ref, parent_ref), polygon


def _floor_sub_zone_polygons(data, entity, floor_name):
    """Yield (sub-zone name, parent zone name, polygon) for the entity's floor.

    Sub-zones are small precise areas drawn inside a zone (a couch, a desk), so
    they are matched strictly (no soft buffer). They live in a separate
    "subzones" list, so the main-zone election/snap/nearest logic is untouched.

    Each floor's polygons are cached on what the floor says (see
    _floor_sub_zone_cache_key), so the tracking loop does not rebuild them for
    every tracker on every pass, and a saved edit is a new key.
    """
    for entity_data in data:
        if entity_data["entity"] != entity:
            continue
        for floor in entity_data["data"]["floor"]:
            if floor["name"] != floor_name:
                continue
            try:
                cache_key = _floor_sub_zone_cache_key(floor_name, floor)
                cached = _FLOOR_SUBZONE_POLY_CACHE.get(cache_key)
            except (TypeError, KeyError, AttributeError):
                # A hand-edited sub-zone, zone or floor name the key can't
                # describe or hash: build this floor uncached, so the tracking
                # loop gets the answer, or the error, it got before the cache.
                cache_key = cached = None
            if cached is None and cache_key is not None:
                try:
                    cached = tuple(_build_floor_sub_zone_polygons(floor))
                except Exception:  # noqa: BLE001
                    # A point the key took but Shapely refuses (a word for a
                    # number). Remember that, so later passes go straight to
                    # the lazy build below, which raises it again after the
                    # sub-zones ahead of it have matched, as before the cache.
                    cached = _SUBZONE_BUILD_FAILED
                if len(_FLOOR_SUBZONE_POLY_CACHE) >= 256:
                    _FLOOR_SUBZONE_POLY_CACHE.clear()
                _FLOOR_SUBZONE_POLY_CACHE[cache_key] = cached
            if cached is None or cached is _SUBZONE_BUILD_FAILED:
                yield from _build_floor_sub_zone_polygons(floor)
                continue
            yield from cached


def find_sub_zone_for_point(data, entity, floor_name, point):
    """The sub-zone containing the point and its parent zone name.

    Returns (sub_zone_name, parent_zone_name); ("unknown", None) when the point
    is in no sub-zone.
    """
    for sub_id, parent_id, polygon in _floor_sub_zone_polygons(data, entity, floor_name):
        if polygon.covers(point):
            return sub_id, parent_id
    return "unknown", None


def _configured_update_interval(hass, config):
    """Tracking-pass interval (s) from the entry options, clamped to the allowed range."""
    options = getattr(config, "options", None)
    if options is None:
        entries = hass.config_entries.async_entries(DOMAIN)
        options = entries[0].options if entries else {}
    return clamp_update_interval(options.get(OPTION_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))


def _apply_update_interval(hass, config):
    """Set the tracking loop's interval from the entry options.

    A function of its own because the interval lives in the module global
    secToUpdate: assigned inside async_setup's nested initialize_bps, the name
    would be a local of that closure, and the loop would keep running every 1 s.
    """
    global secToUpdate
    secToUpdate = _configured_update_interval(hass, config)
    _LOGGER.info("BPS tracking cycle: every %s s", secToUpdate)


async def async_setup(hass, config):
    """Set up the BPS integration."""
    _LOGGER.info("BPS integration initierad.")

    if hass.data.get("bps_initialized", False):
        _LOGGER.debug("BPS already initialized in current runtime; skipping duplicate init.")
        return True  # Abort if already running

    hass.data["bps_initialized"] = True  # Set flag

    async def initialize_bps():
        """Initialize the BPS component"""
        _LOGGER.info("Initializing BPS...")

        if "bps_views_registered" not in hass.data:
            hass.http.register_view(BPSFrontendView())
            hass.http.register_view(BPSSaveAPIText())
            hass.http.register_view(BPSMapsListAPI())
            hass.http.register_view(BPSRenameFloorAPI())
            hass.http.register_view(BPSFloorPictureAPI())
            hass.http.register_view(BPSMapImageAPI())
            hass.http.register_view(BPSTrackerIconsListAPI())
            hass.http.register_view(BPSUploadTrackerIconAPI())
            hass.http.register_view(BPSReadAPIText())
            hass.http.register_view(BPSAdjustZonesAPI())
            hass.http.register_view(BPSReceiverStatusAPI())
            hass.http.register_view(BPSScannerLinkingAPI())
            hass.http.register_view(BPSCordsAPI(hass))
            hass.http.register_view(BPSCalibrationAPI())
            hass.http.register_view(BPSSelfTestAPI(hass))
            hass.http.register_view(BPSTrackerTuneAPI())
            hass.http.register_view(BPSHistoryAPI(hass))
            hass.http.register_view(BPSSurveyAPI())
            hass.http.register_view(BPSPlacementAPI())
            hass.data["bps_views_registered"] = True

        config_path = hass.config.path()
        # Floor-plan images: config/bps_maps, outside www so /local/ never
        # serves them (migrate_legacy moves any old www/bps_maps images here).
        target_dir = str(maps_dir(hass))
        tracker_icons_dir = os.path.join(config_path, "www", "bps_icons")

        try:
            await aiofiles.os.makedirs(target_dir, exist_ok=True)
            _LOGGER.info(f"Folder {target_dir} has been created or already existed")
        except Exception as e:
            _LOGGER.error(f"Could not create the folder {target_dir}: {e}")
            return

        try:
            await aiofiles.os.makedirs(tracker_icons_dir, exist_ok=True)
            _LOGGER.info(f"Folder {tracker_icons_dir} has been created or already existed")
        except Exception as e:
            _LOGGER.error(f"Could not create the folder {tracker_icons_dir}: {e}")
            return

        show_sidebar_panel = True
        if hasattr(config, "options"):
            show_sidebar_panel = config.options.get(OPTION_SHOW_SIDEBAR_PANEL, True)
        else:
            entries = hass.config_entries.async_entries(DOMAIN)
            if entries:
                show_sidebar_panel = entries[0].options.get(OPTION_SHOW_SIDEBAR_PANEL, True)
        # Saving the options reloads the entry, so a new interval applies at once.
        _apply_update_interval(hass, config)
        panels = hass.data.get("frontend_panels", {})
        if "bps" in panels:
            async_remove_panel(hass, "bps")

        if show_sidebar_panel:
            try:
                _LOGGER.debug("Registering the custom panel for BPS...")
                # A custom panel (not a bare iframe) so the panel element
                # receives `hass` and can hand the app an HA access token to
                # authenticate its /api/bps/* calls (those views now require
                # auth). The element (bps-panel.js) still hosts the existing
                # app in an inner iframe and only couriers the token in.
                await panel_custom.async_register_panel(
                    hass,
                    frontend_url_path="bps",
                    webcomponent_name="bps-panel",
                    module_url="/bps/bps-panel.js",
                    sidebar_title="BPS",
                    sidebar_icon="mdi:map",
                    require_admin=False,
                    embed_iframe=False,
                )
                _LOGGER.info("Panel registered successfully.")
            except Exception as e:
                _LOGGER.error(f"Failed to register panel: {e}")
        else:
            _LOGGER.info("BPS sidebar panel is disabled by integration options.")

        # Move any legacy www/bps_maps flat files into the Store (once) and the
        # map images into config/bps_maps (every boot), then load the layout
        # into the in-memory cache. Store writes are atomic, so a crash can no
        # longer leave a 0-byte layout (issue #104).
        await migrate_legacy(hass)
        await load_bps_data(hass)
        # Layout is loaded, so the history settings are readable: bring the
        # retained window back before the tracking loop starts appending.
        await restore_position_history(hass)
        # The robot survey's saved state. A run the last shutdown cut short is
        # marked interrupted here, for the panel to offer sending the robot
        # home; nothing is sent to the robot at startup. Never fatal to BPS.
        try:
            await async_setup_survey(hass)
        except Exception as e:
            _LOGGER.error("Could not load the robot survey state: %s", e)

        old_task = hass.data.get("bps_update_task")
        if old_task:
            old_task.cancel()
        hass.data["bps_update_task"] = hass.async_create_task(update_tracked_entities(hass))

        async def handle_homeassistant_stop(event):
            """Stop background work promptly so shutdown cannot drag or leave
            the unload half-done (which strands stale registry entries)."""
            # A survey run normally went already (its shutdown job runs before
            # this event); this is the fallback, and it releases the hold.
            try:
                await async_shutdown_survey(hass, "Home Assistant is stopping")
            except Exception as e:
                _LOGGER.error("Stopping the robot survey failed: %s", e)
            update_task = hass.data.pop("bps_update_task", None)
            if update_task:
                update_task.cancel()
            try:
                await flush_position_history(hass)
            except Exception as e:
                _LOGGER.debug("BPS position history final flush failed: %s", e)
            await async_shutdown_calibration(hass)

        hass.bus.async_listen_once("homeassistant_stop", handle_homeassistant_stop)

        register_links_listener(hass)

        await async_restore_calibration_state(hass)
        await async_start_auto_if_enabled(hass)

        _LOGGER.info("The BPS integration is fully initialized")

    async def handle_homeassistant_started(event):
        """Handles the 'homeassistant_started' event"""
        await initialize_bps()

    if hass.is_running:
        await initialize_bps()
    else:
        hass.bus.async_listen_once("homeassistant_started", handle_homeassistant_started)

    return True

async def async_unload_entry(hass: HomeAssistant, entry):
    """Remove a configuration entry"""
    _LOGGER.info("Attempting to offload platforms for entry: %s", entry.entry_id)

    # A running robot survey goes first, while everything it leans on still
    # stands: its cancel sends the robot home once, and its finally releases
    # the calibration hold (calibration is shut down further on). Saving the
    # integration's options reloads it, so that ends a run too.
    try:
        await async_shutdown_survey(hass, "BPS was unloaded or reloaded")
    except Exception as e:
        _LOGGER.error("Stopping the robot survey on unload failed: %s", e)

    state_listener_unsub = hass.data.pop("bps_state_listener_unsub", None)
    if state_listener_unsub:
        state_listener_unsub()
    links_unsub = hass.data.pop("bps_links_listener_unsub", None)
    if links_unsub:
        links_unsub()

    # Get whatever the tracking loop buffered since the last 60 s flush onto
    # disk before the task goes away. The in-memory ring survives an unload
    # (hass.data[DOMAIN] is not cleared), so this is belt-and-braces, but an
    # unload followed by a hard stop would otherwise lose that minute.
    try:
        await flush_position_history(hass)
    except Exception as e:
        _LOGGER.debug("BPS position history flush on unload failed: %s", e)

    cleanup_legacy_bps_registry_and_states(hass)

    entity_registry = er.async_get(hass)

    # Find and remove all entities that belong to "bps"
    entities_to_remove = [
        entity.entity_id for entity in entity_registry.entities.values()
        if entity.platform == "bps"
    ]

    for entity_id in entities_to_remove:
        _LOGGER.info(f"Removes sensor: {entity_id}")
        entity_registry.async_remove(entity_id)

    try: # Attempt to unload platforms
        unload_ok = await hass.config_entries.async_unload_platforms(entry, ["sensor"])
    except Exception as e:
        _LOGGER.error(f"Error during offloading of platforms for entry {entry.entry_id}: {e}")
        return False

    if not unload_ok:
        _LOGGER.error("Failed to offload platforms for entry: %s", entry.entry_id)
        return False

    try: #Remove the frontend panel
        async_remove_panel(hass, frontend_url_path="bps")
        _LOGGER.info("Frontend-panel removed for entry: %s", entry.entry_id)
    except Exception as e:
        _LOGGER.error(f"Error when removing frontend-panel for entry {entry.entry_id}: {e}")
        return False

    update_task = hass.data.pop("bps_update_task", None)
    if update_task:
        update_task.cancel()

    await async_shutdown_calibration(hass)

    # Remove BPS states from the state machine when integration is unloaded.
    bps_state_ids = [
        state.entity_id
        for state in hass.states.async_all()
        if state.entity_id.startswith("sensor.")
        and state.entity_id.endswith(("_bps_zone", "_bps_floor", "_bps_nearest_zone", "_bps_sub_zone"))
    ]
    for entity_id in bps_state_ids:
        hass.states.async_remove(entity_id)

    # Allow clean setup after integration reload/removal.
    hass.data.pop("bps_initialized", None)
    hass.data.pop("bps_sensors", None)

    return True


async def async_setup_entry(hass, entry):
    """Set the integration from a configuration entry"""
    _LOGGER.info("async_setup_entry called")
    cleanup_legacy_bps_registry_and_states(hass)
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
    entry.async_on_unload(entry.add_update_listener(async_update_options))

    """Set up BPS from a config entry."""
    return await async_setup(hass, entry)


async def async_update_options(hass, entry):
    """Reload integration when options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)

class BPSFrontendView(HomeAssistantView):
    """Serve the frontend files."""

    url = "/bps/{file_name}"
    name = "bps:frontend"
    requires_auth = False

    async def get(self, request, file_name):
        """Serve static files from the frontend folder."""
        # file_name is client-supplied and this view is unauthenticated (the
        # panel module has to load before there is a session), so it must never
        # reach the filesystem unfiltered. aiohttp's {file_name} segment cannot
        # hold a literal "/", but it UNQUOTES the captured value after routing,
        # and pathlib discards the base when the right operand is absolute — so
        # "GET /bps/%2Fconfig%2F.storage%2Fauth" arrived here as
        # "/config/.storage/auth" and served HA's refresh tokens to anyone who
        # could reach the port. HA's own security filter does not catch it: it
        # blocks "..//" and that payload contains no "..". Same containment the
        # save_text handler already used.
        frontend_path = _safe_maps_child(FRONTEND_PATH, file_name)

        if frontend_path is None or not frontend_path.is_file():
            _LOGGER.error("Requested file not found: %s", file_name)
            return web.Response(status=404, text="File not found")

        _LOGGER.debug("Serving file: %s", frontend_path)

        response = web.FileResponse(path=str(frontend_path))
        # The panel's script.js/CSS change on every integration update. Without
        # an explicit directive, browsers cache these heuristically and keep
        # serving the old panel after an update. "no-cache" keeps the cached
        # copy but forces revalidation (a cheap 304 when unchanged, the new file
        # when it changed), so updates show up on a normal reload.
        response.headers["Cache-Control"] = "no-cache"
        # bps-panel.js is loaded as an ES module (panel_custom), and browsers
        # refuse a module served with a non-JS MIME type. Force it rather than
        # trust the host's mimetypes registry (a Windows HA host can map .js to
        # text/plain, which would silently blank the panel).
        if file_name.endswith(".js"):
            response.headers["Content-Type"] = "text/javascript"
        return response

class BPSSaveAPIText(HomeAssistantView):
    """Handle saving of BPS coordinates to a text file."""

    url = "/api/bps/save_text"
    name = "api:bps:save_text"
    requires_auth = True

    @admin_only
    async def post(self, request):
        """Handle saving coordinates to a text file."""
        hass = request.app["hass"]
        data = await request.post()

        coordinates = data.get("coordinates")

        if not coordinates:
            return web.Response(status=400, text="Missing coordinates")
        # Reject a non-JSON layout blob before it can reach the store.
        try:
            coords_obj = json.loads(coordinates)
        except (ValueError, TypeError):
            return web.Response(status=400, text="Coordinates must be valid JSON")

        maps_path = str(maps_dir(hass))

        try: # Persist the layout to the store + handle map upload/removal
            # Serialized with the calibration writers so read-modify-write
            # cycles on the layout cannot interleave.
            async with BPS_FILE_LOCK:
                error = await self._write_save(hass, maps_path, data, coords_obj)
            if error is not None:
                return error
            # A calibration window may be sampling right now; hand it the
            # edited placements so a re-linked/added receiver starts matching
            # on the next dump instead of after the next window/solve cycle.
            refresh_receivers_from_coords(hass, coordinates)
            _LOGGER.info(f"Saved coordinates to bpsdata: {coordinates}")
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
        # A panel loaded before a floor rename would write the old name back
        # over it (the pictures and everything else have the new one).
        if _layout_renames(coords_obj) < _layout_renames(get_bps_data(hass)):
            return web.Response(status=409, text=(
                "A floor was renamed since this page was loaded (here or on another device). "
                "Reload the page, then make your changes again."))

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
            map_bytes = map_file.file.read()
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
            # A link is removed itself, never what it points to (another
            # floor's picture, say).
            link = Path(maps_path) / str(remove_file)
            if Path(str(remove_file)).name == remove_file and not str(remove_file).startswith(".") \
                    and os.path.islink(link):
                remove_target = link
            else:
                remove_target = _safe_maps_child(maps_path, remove_file, None)
            if remove_target is None or remove_target.name in _PROTECTED_MAPS_FILES:
                return web.Response(status=400, text="Invalid remove target")

        # --- Inputs valid: persist. Map first (so the saved layout never names
        # a map that failed to write), then the layout, then delete the old map. ---
        if map_target is not None:
            try:
                async with aiofiles.open(map_target, "wb") as f:
                    await f.write(map_bytes)
            except Exception as e:
                _LOGGER.error(f"Failed to save maps: {e}")
                return web.Response(status=500, text="Failed to save maps")

        await save_bps_data(hass, coords_obj)

        # Never delete the map we just wrote (a replace with the same filename).
        if remove_target is not None and remove_target != map_target \
                and (remove_target.exists() or remove_target.is_symlink()):
            try:
                remove_target.unlink()
                _LOGGER.info(f"Removed file: {remove_target.name}")
            except Exception as e:
                _LOGGER.error(f"Failed to remove file {remove_target.name}: {e}")
                return web.Response(status=500, text="Failed to remove file")
        if remove_target is not None:
            await hass.async_add_executor_job(
                _remove_deleted_floor_copies, maps_path, remove_target.name, coords_obj, map_target)
        return None


class BPSAdjustZonesAPI(HomeAssistantView):
    """Propose a cleaned-up set of zones (square boxy rooms, snap shared
    boundaries incl. T-junctions, remove overlaps, re-clamp sub-zones).

    Pure-geometry PREVIEW: computes and returns a proposal plus a per-zone
    change report; it does NOT save. The panel renders the proposal, lets the
    user accept/reject, then persists via the existing save_text endpoint.
    """

    url = "/api/bps/adjust_zones"
    name = "api:bps:adjust_zones"
    requires_auth = True

    @admin_only
    async def post(self, request):
        hass = request.app["hass"]
        try:
            body = await request.json()
        except Exception:
            return web.Response(status=400, text="Invalid JSON body")
        if not isinstance(body, dict):
            return web.Response(status=400, text="Body must be a JSON object")
        target = "subzones" if body.get("target") == "subzones" else "zones"
        zones = body.get("zones") or []
        subzones = body.get("subzones") or []
        options = body.get("options") or {}
        if not isinstance(zones, list):
            zones = []
        if not isinstance(subzones, list):
            subzones = []
        if not isinstance(options, dict):
            options = {}
        if target == "subzones":
            if not subzones:
                return web.Response(status=400, text="No sub-zones to adjust")
        elif not zones:
            return web.Response(status=400, text="No zones to adjust")
        func = adjust_subzones if target == "subzones" else adjust_zones
        try:
            # shapely work is synchronous; keep it off the event loop.
            result = await hass.async_add_executor_job(func, zones, subzones, options)
        except Exception as e:
            _LOGGER.error(f"adjust_zones ({target}) failed: {e}")
            return web.Response(status=500, text="Zone adjustment failed")
        return web.json_response(result)


class BPSReadAPIText(HomeAssistantView):
    """Return the stored BPS layout plus the tracked-device / receiver lists."""

    url = "/api/bps/read_text"
    name = "api:bps:read_text"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        # Both the tracked devices and their receivers come from the same
        # Bermuda "_distance_to_" sensors — the device is the part before
        # "_distance_to_", the receiver (scanner) the part after. Filtering to
        # Bermuda's own sensors keeps look-alike sensors from other integrations
        # out of both the tracked-device list and the receiver picker.
        entities = []
        receivers = []
        try:
            allowed = _bermuda_distance_sensor_ids(hass)
            entities = sorted({eid[len("sensor."):].split("_distance_to_")[0] for eid in allowed})
            receivers = sorted({eid.split("_distance_to_", 1)[1] for eid in allowed})
        except Exception as e:
            _LOGGER.info(f"Error listing Bermuda distance sensors: {e}")

        # Offline scanners come from the Bermuda-liveness poller (proximity-
        # independent), refreshed on a slower cadence by the background loop.
        offline_receivers = list(hass.data.get(DOMAIN, {}).get("rl_offline", []))

        try:
            # The layout now lives in the Store; a fresh install has none, and
            # the frontend's `if (data.coordinates)` guard expects "" (not "[]")
            # in that case so it never JSON.parses an empty layout.
            layout = get_bps_data(hass)
            content = json.dumps(layout) if layout else ""
            return web.json_response({
                "coordinates": content,
                "entities": entities,
                "receivers": receivers,
                "offline_receivers": offline_receivers,
                # Naming-mismatch diagnostics (issue #64): placed receivers whose
                # slug has no Bermuda distance sensor, and reporting scanners not
                # placed anywhere.
                "scanner_diagnostics": _scanner_diagnostics(hass, content),
                # Only admins may change BPS (access.py); the panel shows a
                # view-only notice instead of letting a non-admin edit and then
                # lose the edits on Save.
                "is_admin": is_admin(request),
            })

        except Exception as e:
            _LOGGER.error(f"Failed to read coordinates: {e}")
            return web.Response(status=500, text="Failed to read coordinates")

class BPSReceiverStatusAPI(HomeAssistantView):
    """Current offline receivers (Bermuda liveness), polled live by the panel."""
    url = "/api/bps/receiver_status"
    name = "api:bps:receiver_status"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        offline = hass.data.get(DOMAIN, {}).get("rl_offline", [])
        return web.json_response({"offline": list(offline)})


class BPSScannerLinkingAPI(HomeAssistantView):
    """On-demand debug view (issue #64): how each placed receiver links to its
    Bermuda distance sensors and whether each is reporting right now. Fetched
    live only when the panel's 'Scanner linking' section is expanded, so it
    never adds cost to a normal panel load or the tracking loop."""
    url = "/api/bps/scanner_linking"
    name = "api:bps:scanner_linking"
    requires_auth = True

    async def get(self, request):
        hass = request.app["hass"]
        # No placements to compare against is fine; still report the sensors.
        layout = get_bps_data(hass)
        content = json.dumps(layout) if layout else ""
        try:
            data = _scanner_linking(hass, content)
        except Exception as e:
            _LOGGER.error(f"scanner_linking failed: {e}")
            data = {"placed": [], "unplaced": []}
        try:
            data["beacons"] = _beacon_links(hass)
        except Exception as e:
            _LOGGER.error(f"beacon_links failed: {e}")
            data["beacons"] = []
        return web.json_response(data)


class BPSMapImageAPI(HomeAssistantView):
    """Serve one floor-plan image from config/bps_maps to logged-in users.

    Replaces the old /local/bps_maps/<file>, which Home Assistant served to
    anyone without a login. The panel and the card fetch it with their Bearer
    token and draw it from a blob: URL. Reading is for every logged-in user
    (like the panel and the card); changing maps stays admin-only, through
    save_text.
    """

    url = "/api/bps/map/{filename}"
    name = "api:bps:map"
    requires_auth = True

    @staticmethod
    def _find(maps_path, filename):
        """(target, exists) for a requested name; blocking, run in the executor.

        aiohttp hands {filename} over percent-decoded, so "%2F" arrives as
        "/": the same containment as uploads and the frontend view, plus the
        image allowlist, keeps it to an image directly in config/bps_maps.
        """
        target = _safe_maps_child(maps_path, filename, _ALLOWED_MAP_EXTS)
        if target is None or target.is_file():
            return target, target is not None
        # The floor's picture under another extension now (Change picture…
        # replaced a .png with a .jpg): a map card set up with map_file: or
        # image: still finds it. Only pictures directly in bps_maps, as above.
        stem = floor_edit.norm(Path(target.name).stem)
        try:
            with os.scandir(maps_path) as entries:
                same = [(e.stat().st_mtime, e.name) for e in entries
                        if e.is_file() and Path(e.name).suffix.lower() in _ALLOWED_MAP_EXTS
                        and floor_edit.norm(Path(e.name).stem) == stem]
        except OSError:
            same = []
        found = _safe_maps_child(maps_path, max(same)[1], _ALLOWED_MAP_EXTS) if same else None
        return (found, True) if found is not None else (target, False)

    async def get(self, request, filename):
        hass = request.app["hass"]
        # Resolving the path touches the disk, so it stays off the event loop.
        target, exists = await hass.async_add_executor_job(
            self._find, maps_dir(hass), filename)
        if target is None:
            return web.Response(status=400, text="Invalid map filename")
        if not exists:
            return web.Response(status=404, text="Map not found")
        return web.FileResponse(
            path=target,
            headers={
                "Content-Type": _MAP_CONTENT_TYPES[target.suffix.lower()],
                # Never let a shared cache keep a floor plan, and revalidate so
                # a map replaced under the same name shows up straight away.
                "Cache-Control": "private, no-cache",
                # An uploaded .svg must not run script if it is opened directly.
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
                "X-Content-Type-Options": "nosniff",
            },
        )


# A floor renamed (BPSRenameFloorAPI) bumps this. A tracking pass planned
# before the rename works with the old names, and publishing it would undo
# _rename_floor_in_tracking: it's dropped instead, and the next pass plans
# with the new names (_plan_floor_solves / _publish_trilateration).
_floor_names_gen = 0

# In the layout: how many floor renames it has been through. A panel
# loaded before a rename (left open on another device, or a tab whose rename
# answer got lost) posts its older count back with the old name, and its
# Save would write that name back over the rename: BPSSaveAPIText refuses
# it. Kept in the layout itself, so it holds across a restart, and a count
# tells a stale page apart where names can't (two floors swapping names).
_RENAMES_KEY = "floor_renames"

# hass.data key: {old name, normalized: the name it has now} for the floors
# renamed since Home Assistant started. A robot check or a calibration solve
# asked for under the old name while the rename ran follows it.
_RENAMED_FLOORS = "bps_renamed_floors"

# A rename runs as a task of its own (BPSRenameFloorAPI.post): kept here so
# it isn't garbage collected while the request that started it is gone.
_FLOOR_EDIT_TASKS = set()


def _record_floor_rename(hass, old, new):
    log = hass.data.setdefault(_RENAMED_FLOORS, {})
    old_key = floor_edit.norm(old)
    # A floor renamed twice: a panel from before either rename has the first name.
    for key, name in list(log.items()):
        if floor_edit.norm(name) == old_key:
            log[key] = new
    log[old_key] = new
    for key in [k for k, name in log.items() if k == floor_edit.norm(name)]:
        log.pop(key)   # renamed back: nothing to refuse


def _layout_renames(layout):
    """The layout's rename count (_RENAMES_KEY): 0 when it has none."""
    count = layout.get(_RENAMES_KEY) if isinstance(layout, dict) else None
    return count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 0


def _remove_deleted_floor_copies(maps_path, removed, layout, keep):
    """A floor deleted in the panel sends its listed picture to remove; a
    copy of it under another extension (saved once as .jfif, again as .jpg)
    would then show up in the floor list as the deleted floor. It goes too,
    unless a floor of that name is still in the layout. Blocking: run in the
    executor."""
    stem = Path(removed).stem
    floors = layout.get("floor") if isinstance(layout, dict) else None
    if floor_edit.floors_named({"floor": floors if isinstance(floors, list) else []}, stem):
        return
    keep_name = keep.name if keep is not None else None
    for name in floor_edit.floor_files(_list_maps(maps_path), stem, MAP_IMAGE_EXTS):
        if name in (removed, keep_name) or name in _PROTECTED_MAPS_FILES:
            continue
        try:
            os.remove(Path(maps_path) / name)
            _LOGGER.info("Removed %s too: a copy of the deleted floor's picture", name)
        except OSError as e:
            _LOGGER.warning("Could not remove %s, a copy of the deleted floor's picture: %s", name, e)


def _rename_floor_in_tracking(hass, old, new):
    """The tracking loop's memory of floors, renamed with the floor
    (BPSRenameFloorAPI). Without it each tracker on that floor would lose its
    smoothed floor probability, its pending challenge and its Kalman state
    (they key floors by name), and could flick to another floor for a few
    cycles. What's published from it goes too: the map's tracker rows and
    each tracker's floor sensor, which would keep the old name until the
    tracker is placed again. Runs on the event loop, right after the layout
    is saved."""
    global _floor_names_gen
    _floor_names_gen += 1
    key = floor_edit.norm(old)

    def hit(name):
        return isinstance(name, str) and floor_edit.norm(name) == key

    def move_keys(table):
        for name in [f for f in table if hit(f) and f != new]:
            table[new] = table.get(new, 0.0) + table.pop(name)

    for probs in _floor_probability.values():
        move_keys(probs)
    for challenge in _floor_challenge.values():
        if isinstance(challenge, dict) and hit(challenge.get("floor")):
            challenge["floor"] = new
    last = getattr(update_trilateration_and_zone, "last_floor", None) or {}
    for entity, name in list(last.items()):
        if hit(name):
            last[entity] = new
    for state in _kf_position_state.values():
        if isinstance(state, dict) and hit(state.get("floor")):
            state["floor"] = new
    for row in apitricords:
        if not isinstance(row, dict):
            continue
        if hit(row.get("floor")):
            row["floor"] = new
        if isinstance(row.get("floors"), dict):
            move_keys(row["floors"])
    for entity_id, sensor in list((hass.data.get("bps_sensors") or {}).items()):
        if str(entity_id).endswith("_bps_floor") and hit(getattr(sensor, "_state", None)):
            try:
                update_bps_sensor_state(hass, entity_id, new)
            except Exception as e:  # noqa: BLE001  (a disabled sensor has no hass to write to)
                sensor._state = new
                _LOGGER.debug("Rename floor: %s not written: %s", entity_id, e)


async def _rename_floor_history(hass, old, new, before=None):
    """The position history's points on the floor: in memory, queued, and
    on disk (every day segment rewritten, as a per-tracker clear does).
    before: when the layout took the new name (history_mod.rename_floor_segments).
    Returns (rows changed on disk, days that couldn't be rewritten)."""
    hist = get_position_history(hass)
    async with _history_lock(hass):
        hist.rename_floor(old, new, before)
        open_cuts = set()
        result = await hass.async_add_executor_job(
            history_mod.rename_floor_segments, history_dir(hass), old, new, before, open_cuts)
        # Still under the lock: no flush has taken the rows queued after them.
        hist.mark_next_dropout(open_cuts)
        return result


def _floor_error(message, status=400):
    return web.json_response({"error": message}, status=status)


def _list_maps(maps_path):
    """File names directly in bps_maps, or [] before there is a folder."""
    try:
        with os.scandir(maps_path) as entries:
            return [e.name for e in entries if e.is_file()]
    except FileNotFoundError:
        return []


class _MoveFailed(OSError):
    """_move_files failed; stuck: the moved files that couldn't go back."""

    def __init__(self, error, stuck):
        super().__init__(str(error))
        self.stuck = stuck


def _move_files(pairs):
    """os.replace each (src, dst) in turn; on a failure, put back the ones
    already moved and raise _MoveFailed. Blocking: run in the executor."""
    done = []
    try:
        for src, dst in pairs:
            os.replace(src, dst)
            done.append((src, dst))
    except OSError as e:
        raise _MoveFailed(e, _put_back([(dst, src) for src, dst in reversed(done)])) from e


def _put_back(pairs):
    """os.replace each (src, dst) it can, going on past one that fails
    (never undoing the ones that worked). Returns the names it couldn't move.
    Blocking: run in the executor."""
    failed = []
    for src, dst in pairs:
        try:
            os.replace(src, dst)
        except OSError as e:
            _LOGGER.error("Rename floor: could not put %s back as %s: %s", src.name, dst.name, e)
            failed.append(src.name)
    return failed


async def _rename_floor_files_and_layout(hass, old, new):
    """With BPS_FILE_LOCK held: the floor's pictures, then the layout. The
    pictures go first and come back if the layout can't be saved, so the
    layout never names a floor whose picture has another name. Returns
    (the new name, {old file: new file}) or an error Response."""
    layout = get_bps_data_for_edit(hass)
    if not isinstance(layout, dict):
        return _floor_error("Nothing is saved in BPS yet.")
    new, error = floor_edit.validate_name(layout, old, new)
    if error:
        return _floor_error(error)
    maps_path = maps_dir(hass)
    base = Path(maps_path)
    files = await hass.async_add_executor_job(_list_maps, maps_path)
    mine = floor_edit.floor_files(files, old, MAP_IMAGE_EXTS)
    moves = []
    targets = {}
    for name in mine:
        target = new + Path(name).suffix.lower()
        if _safe_maps_child(maps_path, target, _ALLOWED_MAP_EXTS) is None:
            return _floor_error(floor_edit.BAD_NAME_TEXT)
        targets.setdefault(target.casefold(), []).append(name)
        # The entry as listed (a link itself, never what it points to), and
        # the new one spelled as asked: resolving can hand back an existing
        # file's case on a disk that ignores case, undoing a case-only rename.
        if name != target:
            moves.append((base / name, base / target))
    # Ground.png and ground.png (a disk that tells case apart) would both
    # become Main.png, and the second would overwrite the first.
    twins = next((names for names in targets.values() if len(names) > 1), None)
    if twins:
        return _floor_error(
            f'The floor has two pictures that would both get the same name: {" and ".join(twins)}. '
            "Give it a new picture with Change picture… first (that keeps one), then rename it.", 409)
    # A picture with the new name that isn't this floor's (a stray one, or
    # one left by a floor deleted by hand): moving onto it would lose it, or
    # leave the floor with two pictures. With none to move (the floor has no
    # picture), the floor takes that one.
    taken = [f for f in floor_edit.floor_files(files, new, MAP_IMAGE_EXTS) if f not in mine]
    if taken and moves:
        return _floor_error(f'There is already a picture named "{taken[0]}" in bps_maps. '
                            "Move it away, or pick another name.", 409)
    try:
        await hass.async_add_executor_job(_move_files, moves)
    except OSError as e:
        _LOGGER.error("Rename floor: could not rename its picture: %s", e)
        stuck = getattr(e, "stuck", None)
        if stuck:
            return _floor_error("Could not rename the floor's picture, and some of it kept the new name "
                                f"({', '.join(stuck)}): the Home Assistant log says why.", 500)
        return _floor_error("Could not rename the floor's picture.", 500)
    floor_edit.rename_layout(layout, old, new)
    layout[_RENAMES_KEY] = _layout_renames(layout) + 1
    # From here the tracking loop may record the floor under its new name:
    # what the history has under it from before was a deleted floor's.
    renamed_at = time.time()
    try:
        # Shielded: cut off here (Home Assistant stopping), the write still
        # lands, and the layout follows the pictures that moved.
        await asyncio.shield(save_bps_data(hass, layout))
    except Exception as e:  # noqa: BLE001
        _LOGGER.error("Rename floor: could not save the layout: %s", e)
        stuck = await hass.async_add_executor_job(_put_back, [(d, s) for s, d in moves])
        if stuck:
            return _floor_error("Could not save the renamed floor, and its picture kept the new name "
                                f"({', '.join(stuck)}): the Home Assistant log says why.", 500)
        return _floor_error("Could not save the renamed floor.", 500)
    _record_floor_rename(hass, old, new)
    try:
        _rename_floor_in_tracking(hass, old, new)
    except Exception as e:  # noqa: BLE001
        _LOGGER.error("Rename floor: the tracking loop's memory: %s", e)
    return new, {s.name: d.name for s, d in moves}, layout[_RENAMES_KEY], renamed_at


class BPSRenameFloorAPI(HomeAssistantView):
    """Rename a saved floor (issue #134): POST {"old": name, "new": name}.

    A floor has no id: its name keys its picture, its calibration, the robot
    survey, robot calibration and the position history, so they all move
    together (floor_edit). The survey's lock comes first, then robot
    calibration's check lock, then the layout lock: the order survey actions
    and checks already take them in, so no Start or check lands halfway.
    What names the floor outside BPS (a map card's floor: or map_file:
    option, automations reading a tracker's floor sensor) is the user's to
    update: the panel says so before it renames. Started from upstream
    Hogster/BPS 0.4.2's rename (MIT)."""

    url = "/api/bps/rename_floor"
    name = "api:bps:rename_floor"
    requires_auth = True

    @admin_only
    async def post(self, request):
        hass = request.app["hass"]
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("old"), str):
            return _floor_error("Send the floor's name and its new name.")
        survey = get_survey_manager(hass)
        robot = get_robot_calibration(hass)
        try:
            await survey.async_ensure_loaded()
            await robot.async_ensure_loaded()
        except Exception as e:  # noqa: BLE001
            _LOGGER.error("Rename floor: could not load the robot survey's state: %s", e)
            return _floor_error("Could not read the robot survey's state. Try again.", 500)
        # Once started, a rename runs to its end even if the request goes
        # (the page closed, a proxy gave up): stopped halfway, the pictures
        # would have the new name and the layout the old one.
        # A Home Assistant task, so a restart waits for it too.
        coro = self._rename(hass, survey, robot, body["old"], body.get("new"))
        create = getattr(hass, "async_create_task", None)
        task = create(coro) if callable(create) else asyncio.ensure_future(coro)
        _FLOOR_EDIT_TASKS.add(task)
        task.add_done_callback(_FLOOR_EDIT_TASKS.discard)
        return await asyncio.shield(task)

    @staticmethod
    async def _rename(hass, survey, robot, old, asked):
        warnings = []
        moved = {}
        async with survey.lock:
            cal = get_calibration_state(hass)
            if cal.get("state") == "sampling" and cal.get("mode") == "manual":
                return _floor_error("A calibration run is on. Rename the floor once it's over.", 409)
            if survey.active:
                return _floor_error("A robot survey is running. Rename the floor once it's over.", 409)
            if robot.is_checking():
                return _floor_error("Robot calibration is checking the runs. Try again in a minute.", 409)
            async with robot.check_lock, BPS_FILE_LOCK:
                result = await _rename_floor_files_and_layout(hass, old, asked)
                if isinstance(result, web.Response):
                    return result
                new, moved["files"], renames, renamed_at = result
                moved["layout"] = True
                # The layout has the new name now: the rest follows, each on
                # its own, so one that fails doesn't hold up the others (the
                # log and the answer say which).
                try:
                    moved["calibration"] = floor_edit.rename_calibration(cal, old, new)
                    if moved["calibration"] and not await save_calibration_state(hass):
                        warnings.append("calibration")
                except Exception as e:  # noqa: BLE001
                    _LOGGER.error("Rename floor: calibration: %s", e)
                    warnings.append("calibration")
                try:
                    moved["robot_calibration"] = await robot.async_rename_floor(old, new)
                except Exception as e:  # noqa: BLE001
                    _LOGGER.error("Rename floor: robot calibration: %s", e)
                    warnings.append("robot calibration")
                try:
                    moved["survey"] = await survey.async_rename_floor_locked(old, new)
                except Exception as e:  # noqa: BLE001
                    _LOGGER.error("Rename floor: robot survey: %s", e)
                    warnings.append("robot survey")
            # The layout is free again (the tracking loop and calibration
            # want it); the survey's lock stays held, so a second rename
            # right after can't rewrite the history before this one does.
            try:
                moved["history"], stuck = await _rename_floor_history(hass, old, new, renamed_at)
                if stuck:
                    _LOGGER.error("Rename floor: position history of %s kept the old name", ", ".join(stuck))
                    warnings.append("position history")
            except Exception as e:  # noqa: BLE001
                _LOGGER.error("Rename floor: position history: %s", e)
                warnings.append("position history")
        _LOGGER.info('Renamed floor "%s" to "%s": %s', old, new, moved)
        return web.json_response({"name": new, "moved": moved, "warnings": warnings, "renames": renames})


class BPSFloorPictureAPI(HomeAssistantView):
    """Change a saved floor's picture (issue #134): multipart {floor, file}.

    Receivers, zones and the scale stay as they are: they're kept in a frame
    2000 px wide laid over whatever picture is shown (as tall as the picture's
    shape makes it), so a picture of the same plan at another size lines up
    as before, and one of another shape doesn't (the panel says so, and shows
    the new picture under them before sending it). The file is written next
    to the old one and moved into place, so a failed write keeps the old
    picture, and copies under another extension (a .png replaced by a .jpg)
    are removed after."""

    url = "/api/bps/floor_picture"
    name = "api:bps:floor_picture"
    requires_auth = True

    @admin_only
    async def post(self, request):
        hass = request.app["hass"]
        try:
            data = await request.post()
        except web.HTTPRequestEntityTooLarge:
            # Home Assistant takes at most 16 MB in one request.
            return _floor_error("That picture is too large for Home Assistant to take (16 MB at most).", 413)
        except Exception:  # noqa: BLE001
            return _floor_error("Send the floor and its new picture.")
        floor = data.get("floor")
        upload = data.get("file")
        if not isinstance(floor, str) or not floor.strip() or upload is None \
                or not hasattr(upload, "file"):
            return _floor_error("Send the floor and its new picture.")
        suffix = Path(str(getattr(upload, "filename", "") or "")).suffix.lower()
        if suffix not in _ALLOWED_MAP_EXTS:
            return _floor_error("That isn't a picture BPS takes: "
                                + ", ".join(sorted(e.lstrip(".") for e in _ALLOWED_MAP_EXTS)) + ".")
        content = await hass.async_add_executor_job(upload.file.read, MAX_MAP_UPLOAD_BYTES + 1)
        if len(content) > MAX_MAP_UPLOAD_BYTES:
            return _floor_error("That picture is too large (25 MB at most).", 413)
        if not content:
            return _floor_error("That picture is empty.")
        maps_path = maps_dir(hass)
        base = Path(maps_path)
        async with BPS_FILE_LOCK:
            layout = get_bps_data(hass)
            mine = floor_edit.floors_named(layout if isinstance(layout, dict) else {}, floor)
            if not mine:
                return _floor_error(f'There is no floor named "{floor}".')
            name = mine[0]["name"]
            files = await hass.async_add_executor_job(_list_maps, maps_path)
            old = floor_edit.floor_files(files, name, MAP_IMAGE_EXTS)
            # The file keeps the spelling the floor's picture already had. A
            # floor with none gets one under its name, if that can be a file
            # name (a floor saved by hand may have a "/" in it, say).
            if not old and not floor_edit.file_safe(name):
                return _floor_error("This floor's name can't be a file name. Rename it first, "
                                    "then give it a picture.")
            file_name = (Path(old[0]).stem if old else name) + suffix
            # Entries as listed, never what a link points to: a link that
            # stood for this floor's picture is replaced (or removed) itself,
            # wherever it points.
            target = base / file_name
            if Path(file_name).name != file_name or file_name.startswith(".") or (
                    not os.path.islink(target)
                    and _safe_maps_child(maps_path, file_name, _ALLOWED_MAP_EXTS) is None):
                return _floor_error(floor_edit.BAD_NAME_TEXT)
            gone = [base / f for f in old if f != file_name]
            try:
                removed = await hass.async_add_executor_job(
                    _write_floor_picture, maps_path, target, content, gone)
            except OSError as e:
                _LOGGER.error("Floor picture: could not write %s: %s", target.name, e)
                return _floor_error("Could not save the new picture.", 500)
        _LOGGER.info('Floor "%s" has a new picture: %s', name, target.name)
        return web.json_response({"floor": name, "file": target.name, "removed": removed})


def _write_floor_picture(maps_path, target, content, gone):
    """Write target through a temp file, then drop the floor's other
    pictures. Returns the names removed. Blocking: run in the executor."""
    os.makedirs(maps_path, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(content)
        os.replace(tmp, target)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    removed = []
    for path in gone:
        try:
            # On a disk that ignores case, "Plan.PNG" is the file just written.
            if os.path.exists(path) and os.path.samefile(path, target):
                continue
            os.remove(path)
            removed.append(path.name)
        except OSError as e:
            _LOGGER.warning("Floor picture: could not remove the old %s: %s", path.name, e)
    return removed


class BPSMapsListAPI(HomeAssistantView):
    """API to list map files in config/bps_maps."""
    url = "/api/bps/maps"
    name = "api:bps:maps"
    requires_auth = True

    @staticmethod
    def _list_map_files(maps_path):
        """List map file names from disk (runs in executor): every picture
        an upload takes (a .gif or .svg floor plan used to save, then never
        show up in the list), sorted so the list keeps its order. One per
        name: a floor saved once under an extension the list didn't show and
        again under another has both on disk, and the newest is its picture
        (Change picture… removes the other)."""
        newest = {}
        with os.scandir(maps_path) as entries:
            for entry in entries:
                if not entry.is_file() or Path(entry.name).suffix.lower() not in MAP_IMAGE_EXTS:
                    continue
                key = floor_edit.norm(Path(entry.name).stem)
                rank = (entry.stat().st_mtime, entry.name)
                if key not in newest or rank > newest[key]:
                    newest[key] = rank
        names = [name for _mtime, name in newest.values()]
        return sorted(names, key=lambda n: (n.casefold(), n))

    async def get(self, request):
        """Return a list of map files as JSON."""
        hass = request.app["hass"]
        maps_path = str(maps_dir(hass))

        try:
            file_names = await hass.async_add_executor_job(self._list_map_files, maps_path)
            return web.json_response(file_names)
        except Exception as e:
            _LOGGER.error(f"Error listing map files: {e}")
            return web.Response(status=500, text="Error listing map files")


class BPSTrackerIconsListAPI(HomeAssistantView):
    """API to list tracker icon files."""

    url = "/api/bps/tracker_icons"
    name = "api:bps:tracker_icons"
    requires_auth = True

    @staticmethod
    def _list_tracker_icons(icons_path):
        if not os.path.isdir(icons_path):
            return []
        with os.scandir(icons_path) as entries:
            return [
                {"value": f"/local/bps_icons/{entry.name}", "label": entry.name}
                for entry in entries
                if entry.is_file() and Path(entry.name).suffix.lower() in _ALLOWED_ICON_EXTS
            ]

    async def get(self, request):
        hass = request.app["hass"]
        icons_path = hass.config.path("www/bps_icons")
        try:
            custom_icons = await hass.async_add_executor_job(self._list_tracker_icons, icons_path)
            defaults = [
                {"value": "/bps/person.svg", "label": "Person (default)"},
                {"value": "/bps/beacon.svg", "label": "Beacon"},
            ]
            return web.json_response(defaults + custom_icons)
        except Exception as e:
            _LOGGER.error(f"Error listing tracker icons: {e}")
            return web.Response(status=500, text="Error listing tracker icons")


class BPSUploadTrackerIconAPI(HomeAssistantView):
    """API to upload custom tracker icons."""

    url = "/api/bps/upload_tracker_icon"
    name = "api:bps:upload_tracker_icon"
    requires_auth = True

    @admin_only
    async def post(self, request):
        hass = request.app["hass"]
        data = await request.post()
        icon_file = data.get("icon")
        if not icon_file:
            return web.Response(status=400, text="Missing icon")

        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(icon_file.filename).name)
        if not safe_name:
            return web.Response(status=400, text="Invalid filename")
        # These are served publicly from /local: images only (see _ALLOWED_ICON_EXTS).
        if Path(safe_name).suffix.lower() not in _ALLOWED_ICON_EXTS:
            return web.Response(status=400, text="Icons must be PNG, JPEG, WebP or SVG images.")
        icon_bytes = icon_file.file.read()
        if len(icon_bytes) > MAX_ICON_UPLOAD_BYTES:
            return web.Response(status=413, text="Icons can be at most 5 MB.")

        icons_path = hass.config.path("www/bps_icons")
        try:
            await aiofiles.os.makedirs(icons_path, exist_ok=True)
            target_path = Path(icons_path) / safe_name
            async with aiofiles.open(target_path, "wb") as f:
                await f.write(icon_bytes)
        except Exception as e:
            _LOGGER.error(f"Failed to upload tracker icon: {e}")
            return web.Response(status=500, text="Failed to upload icon")

        return web.json_response({
            "icon_url": f"/local/bps_icons/{safe_name}",
            "icon_name": safe_name,
        })


class BPSCordsAPI(HomeAssistantView):
    """API endpoint that returns apitricords."""

    url = "/api/bps/cords"
    name = "api:bps:cords"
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
# Floor on the distance used in the Jacobian's direction vector. Only guards
# the 0/0 at a fit sitting exactly on a receiver; far below any real geometry.
_JAC_MIN_DIST = 1e-9


def trilaterate(known_points, bounds=None, min_weight_radius=1e-3):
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

    def objective_function(X):
        return sqrt_w * (np.hypot(px - X[0], py - X[1]) - pr)

    def jacobian(X):
        """Exact derivative of the residual: d/dX sqrt(w)(|X - p| - r).

        Supplying it saves least_squares the finite-difference pass, which
        costs one extra objective evaluation per unknown per iteration.
        The distance is floored before dividing: a fit sitting exactly on a
        receiver has an undefined direction, and a NaN there would poison the
        whole step rather than just that row.
        """
        dx = X[0] - px
        dy = X[1] - py
        d = np.maximum(np.hypot(dx, dy), _JAC_MIN_DIST)
        return np.column_stack((sqrt_w * dx / d, sqrt_w * dy / d))

    # Start from the receiver centroid: it is always a plausible position,
    # unlike the map corner, and it must lie inside any given bounds.
    x0 = np.array([
        float(np.mean([p[0] for p in known_points])),
        float(np.mean([p[1] for p in known_points])),
    ])
    # Robust least squares: soft_l1 down-weights a single spatial outlier so it
    # can't drag the fit. least_squares already defaults to TRF (which supports
    # both bounds and a robust loss), so this only adds the loss and makes the
    # method + bounds explicit; without bounds the search is the whole plane,
    # seeded at the plausible centroid.
    if bounds is not None:
        minx, miny, maxx, maxy = bounds
        x0[0] = np.clip(x0[0], minx, maxx)
        x0[1] = np.clip(x0[1], miny, maxy)
        lo, hi = [minx, miny], [maxx, maxy]
    else:
        lo, hi = [-np.inf, -np.inf], [np.inf, np.inf]
    result = least_squares(
        objective_function, x0, jac=jacobian,
        bounds=(lo, hi), method="trf",
        loss="soft_l1", f_scale=SOLVER_ROBUST_F_SCALE,
    )

    if not result.success:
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
# per-receiver correction + slant the live tracker uses -- and compared to where
# it actually is (leave-one-out). This measures the SOLVER, per-receiver
# calibration, and geometry with no parked beacon and no hand-measured truth.
# It does NOT exercise the temporal filtering (a static, always-fresh anchor has
# no motion to smooth or stale readings to reject), and it is an OPTIMISTIC
# bound on real tracker accuracy: calibration is fit on these very inter-receiver
# links, and receiver-to-receiver paths (ceiling height, clean line of sight)
# are easier than a body-worn beacon's. Consumed by tools/bps_eval.py `selftest`.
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


def run_selftest(hass, samples=None):
    """Leave-one-out receiver self-localization accuracy against known positions.

    Solves on the RAW inter-receiver distances BPS collects for calibration
    (median per link), not the Bermuda-filtered distance sensor the live tracker
    reads — so the numbers also exclude Bermuda's own smoothing.

    ``samples`` may be a pre-snapshotted ``{"tx|rx": [floats]}`` taken on the
    event loop; callers running this in the executor MUST pass one, since the
    live calibration deques are appended to on the loop and iterating them off
    thread would race ("deque mutated during iteration"). Defaults to the live
    samples for direct/synchronous callers.
    """
    coords = get_bps_data(hass)
    receivers = _selftest_receivers(coords)
    floor_bounds = _selftest_floor_bounds(coords, receivers)
    if samples is None:
        samples = get_calibration_state(hass).get("samples", {})

    def _measured_m(target, rx):
        # The live tracker sees the beacon (target) transmit and a receiver hear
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
        if len(pts) < 3:
            unsolved.append({"entity": slug, "floor": tgt["floor"], "heard_by": len(pts)})
            continue
        fix = trilaterate(
            [(px, py, pr, 1.0, psl) for (px, py, pr, psl) in pts],
            bounds=floor_bounds.get(tgt["floor"]),
            min_weight_radius=MIN_WEIGHT_RADIUS_M * tgt["scale"],
        )
        if fix is None:
            unsolved.append({"entity": slug, "floor": tgt["floor"], "heard_by": len(pts), "reason": "no convergence"})
            continue
        err_px = math.hypot(fix[0] - tgt["x"], fix[1] - tgt["y"])
        solved.append({
            "entity": slug, "floor": tgt["floor"],
            "known": [round(tgt["x"], 1), round(tgt["y"], 1)],
            "est": [round(float(fix[0]), 1), round(float(fix[1]), 1)],
            "error_m": round(err_px / tgt["scale"], 3),
            "heard_by": len(pts),
        })
    return {
        "receivers": solved,
        "unsolved": unsolved,
        "counts": {"placed": len(receivers), "solved": len(solved), "unsolved": len(unsolved)},
    }


def _selftest_summary(result):
    """(state, attributes) for the accuracy sensor from a run_selftest result.

    State is CEP95 in metres (lower is better), or None (-> "unknown") when no
    receiver was solvable. Attributes stay compact (no per-receiver list) so
    they don't bloat recorder history; the full detail is on /api/bps/selftest.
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
    return attrs["cep95_m"], attrs


class BPSTrackerTuneAPI(HomeAssistantView):
    """Set one tracker's ref-power trim and apply it immediately (issue #92).

    The panel's "Save Floor Plan" writes the WHOLE layout, so it can't be used
    for live tuning: it would also commit whatever zone/receiver edits happen to
    be staged. This writes just the one field under the layout lock, so the
    tracking loop picks the new value up on its next tick (~1 s) and the map
    updates on the panel's next poll — the real-time feedback the request asked
    for — while the panel keeps its own copy in sync so a later full save agrees.
    """

    url = "/api/bps/tracker_tune"
    name = "api:bps:tracker_tune"
    requires_auth = True

    @admin_only
    async def post(self, request):
        hass = request.app["hass"]
        try:
            body = await request.json()
        except Exception:
            # Not just JSONDecodeError: a bad charset raises UnicodeDecodeError,
            # which is a sibling ValueError and would otherwise escape as a 500.
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            # A valid non-object body ([], null, 5) parses fine but has no .get.
            return web.json_response({"error": "Body must be a JSON object"}, status=400)

        entity = body.get("entity")
        if not isinstance(entity, str) or not entity:
            return web.json_response({"error": "entity is required"}, status=400)

        raw = body.get("ref_offset_db")
        offset = None  # None = clear the trim for this tracker
        if raw is not None:
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return web.json_response({"error": "ref_offset_db must be a number"}, status=400)
            try:
                # Coerce FIRST: a JSON integer literal with hundreds of digits
                # parses to a Python int that math.isfinite() can't convert,
                # raising OverflowError (a 500) for what is just out of range.
                value = float(raw)
            except (OverflowError, ValueError):
                return web.json_response(
                    {"error": f"ref_offset_db must be within +/-{TRACKER_REF_OFFSET_MAX_DB} dB"},
                    status=400,
                )
            if not math.isfinite(value) or abs(value) > TRACKER_REF_OFFSET_MAX_DB:
                return web.json_response(
                    {"error": f"ref_offset_db must be within +/-{TRACKER_REF_OFFSET_MAX_DB} dB"},
                    status=400,
                )
            offset = value

        async with BPS_FILE_LOCK:
            coords = get_bps_data_for_edit(hass)
            if not isinstance(coords, dict):
                return web.json_response({"error": "No layout saved yet"}, status=400)
            offsets = coords.get("tracker_ref_offsets")
            if not isinstance(offsets, dict):
                offsets = {}
            if offset is None or offset == 0.0:
                offsets.pop(entity, None)  # unset -> back to no trim
            else:
                offsets[entity] = offset
            coords["tracker_ref_offsets"] = offsets
            await save_bps_data(hass, coords)

        applied = 0.0 if offset is None else offset
        return web.json_response({
            "entity": entity,
            "ref_offset_db": applied,
            "distance_factor": round(10.0 ** (applied / (10.0 * PATH_LOSS_EXPONENT)), 4),
        })


# Points returned per history query when the caller does not ask. Enough to
# draw a smooth trail on a floor plan; the decimation still spans the window.
HISTORY_DEFAULT_POINTS = 3000
HISTORY_MAX_QUERY_POINTS = 20000


class BPSHistoryAPI(HomeAssistantView):
    """Past positions of a tracked device, for the map's time scrubber.

    GET with no ``entity`` returns the index (what is retained, for whom, plus
    the effective settings) so the panel can populate its picker and size the
    slider. GET with an ``entity`` returns that tracker's trail over
    [from, to], decimated to ``max_points``.

    Coordinates come back in METRES in the named floor's frame together with
    that floor's scale, so the panel projects them with the CURRENT map scale
    and a re-exported floor plan does not misplace the past.
    """

    url = "/api/bps/history"
    name = "api:bps:history"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass

    @staticmethod
    def _num(raw, default):
        """A query param as a float, falling back rather than 400-ing on junk."""
        if raw is None:
            return default
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            return default
        return value if math.isfinite(value) else default

    async def get(self, request):
        hass = self.hass
        hist = get_position_history(hass)
        hist.configure(history_mod.history_config(get_bps_data(hass)))
        # Drop anything now outside the window before answering: record() only
        # ages the tracker it touched, so a device that stopped reporting would
        # otherwise still be served long past the configured retention.
        hist.evict_all()
        cfg = dict(hist.cfg)
        now = time.time()

        entity = request.query.get("entity")
        if not entity:
            files, size = await hass.async_add_executor_job(
                history_mod.disk_usage, history_dir(hass))
            return web.json_response({
                "now": now,
                "config": cfg,
                "trackers": [dict(hist.retained(e) or {}, ent=e) for e in hist.entities()],
                "disk": {"files": files, "bytes": size},
                "pending": hist.pending_count(),
                "dropped": hist.dropped_pending,
            })

        to = self._num(request.query.get("to"), now)
        # Default window = the whole retained span, so the slider opens showing
        # everything there is rather than an arbitrary slice.
        frm = self._num(request.query.get("from"), to - cfg["max_age"])
        if frm > to:
            frm, to = to, frm
        max_points = int(min(max(2.0, self._num(request.query.get("max_points"),
                                                HISTORY_DEFAULT_POINTS)),
                             HISTORY_MAX_QUERY_POINTS))

        data = hist.query(entity, frm, to, max_points)
        data["now"] = now
        data["from"] = frm
        data["to"] = to
        data["retained"] = hist.retained(entity)
        data["config"] = cfg
        return web.json_response(data)

    @admin_only
    async def post(self, request):
        """Clear the record — for one tracker, or all of it.

        Settings live in the layout (``history_*``) and are written by the
        normal floor-plan save; the only stateful action worth its own endpoint
        is forgetting, which nothing else can do.
        """
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "Body must be a JSON object"}, status=400)
        if body.get("action") != "clear":
            return web.json_response({"error": "Unsupported action"}, status=400)

        hass = self.hass
        hist = get_position_history(hass)
        entity = body.get("entity")
        if entity is not None and not isinstance(entity, str):
            return web.json_response({"error": "entity must be a string"}, status=400)

        dirpath = history_dir(hass)
        # Under the flush lock from end to end: otherwise a flush that has
        # already drained its rows lands after the delete and puts the
        # forgotten positions straight back on disk.
        async with _history_lock(hass):
            # Forget in memory FIRST - this also drops that tracker's queued
            # rows, so the next flush cannot write back what we just erased.
            hist.forget(entity or None)
            if entity:
                # Segments are shared by every tracker, so a per-tracker clear
                # cannot just delete files: rewrite them without its rows.
                removed = await hass.async_add_executor_job(
                    history_mod.drop_entity, dirpath, entity)
            else:
                removed = await hass.async_add_executor_job(
                    history_mod.clear_segments, dirpath)
        return web.json_response({"cleared": entity or "*", "removed": removed})


class BPSSelfTestAPI(HomeAssistantView):
    """Read-only receiver leave-one-out self-localization accuracy (see run_selftest)."""

    url = "/api/bps/selftest"
    name = "api:bps:selftest"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request):
        # One scipy solve per receiver; run off the event loop. Snapshot the
        # calibration sample deques HERE (on the loop) before handing to the
        # executor, so iterating them off-thread can't race calibration's ingest.
        samples = {k: list(v) for k, v in get_calibration_state(self.hass).get("samples", {}).items()}
        data = await self.hass.async_add_executor_job(run_selftest, self.hass, samples)
        return web.json_response(data)


PLACEMENT_MAX_EXCLUDE = 100   # trackers a request may name in exclude / include


def _placement_exclude(raw):
    """A comma-separated `exclude` / `include` query value as tracker names.

    Absent or empty is an empty list. Bounded, so a hand-made URL cannot hand
    the executor a giant set.
    """
    if raw is None:
        return []
    names = [n.strip() for n in str(raw).split(",")]
    return [n for n in names if n and len(n) <= 255][:PLACEMENT_MAX_EXCLUDE]


def _robot_survey_tags(hass):
    """The tracker that rides the robot: the robot survey's tag (runs use the
    saved one). The placement map leaves it, and its `_unfiltered` twin, out
    unless ticked. Not the tags of older runs: a tag once taped to the robot
    may be back on someone's keys."""
    manager = (hass.data.get(DOMAIN) or {}).get("survey")
    data = getattr(manager, "data", None)
    settings = data.get("settings") if isinstance(data, dict) else None
    tag = settings.get("tracker") if isinstance(settings, dict) else None
    return {tag} if isinstance(tag, str) and tag else set()


class BPSPlacementAPI(HomeAssistantView):
    """Receiver placement advice (issue #81, adapted from upstream Hogster/BPS).

    GET returns, per floor, the expected position error on a grid, the zones
    worst first, and the one or two spots where an extra receiver would lower
    the time-weighted error most (placement.py). Nothing is changed.

    Administrators only, although it only reads: it is the advice for whoever
    places receivers, it summarises where every tracked person spent their
    week, and each request costs a moment of the executor. The inputs are
    snapshotted on the event loop (the tracking loop appends to the history and
    the calibration samples there) and the analysis runs in the executor, one
    at a time: a request whose client went away (the page was closed) cannot
    stop its executor job, so the next request waits for that job to finish
    before it starts its own.

    Query: `exclude` lists trackers whose time should not count, `include`
    lists `_unfiltered` twins, and robot survey tags, that should count after
    all (the others are left out: a tag is not counted twice, and a robot's
    tag is not a person).
    """
    url = "/api/bps/placement"
    name = "api:bps:placement"
    requires_auth = True

    @admin_only
    async def get(self, request):
        hass = request.app["hass"]
        exclude = _placement_exclude(request.query.get("exclude"))
        include = _placement_exclude(request.query.get("include"))
        dom = hass.data.setdefault(DOMAIN, {})
        lock = dom.get("_placement_lock")
        if lock is None:
            lock = dom["_placement_lock"] = asyncio.Lock()
        async with lock:
            left = dom.get("_placement_job")
            if left is not None and not left.done():
                await asyncio.wait({left})
            try:
                layout = copy.deepcopy(get_bps_data(hass) or {})
                cal = get_calibration_state(hass)
                calib = {
                    "results": copy.deepcopy(dict(cal.get("results") or {})),
                    "samples": {k: list(v) for k, v in (cal.get("samples") or {}).items()},
                }
                cfg = history_mod.history_config(layout)
                tracks = (placement_mod.snapshot_tracks(get_position_history(hass))
                          if cfg.get("enabled", True) else {})
                offline = list(dom.get("rl_offline", []))
                robots = _robot_survey_tags(hass)
                job = asyncio.ensure_future(hass.async_add_executor_job(
                    placement_mod.analyze, layout, calib, tracks, time.time(),
                    exclude, offline, cfg["heartbeat"], include, robots))
                dom["_placement_job"] = job
                # Shielded: if this request is cancelled the job runs on, and
                # stays in dom for the next request to wait for.
                report = await asyncio.shield(job)
                report["history"] = {"enabled": bool(cfg.get("enabled", True)),
                                     "max_age_h": round(cfg["max_age"] / 3600, 1)}
            except Exception:
                _LOGGER.exception("Placement analysis failed")
                return web.json_response({"error": "Placement analysis failed"}, status=500)
        return web.json_response(report)
