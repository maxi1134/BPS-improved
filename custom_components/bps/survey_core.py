"""The robot survey's core: layout, registration, scoring, planning and the
drive loop, with no Home Assistant in it.

Two callers share this file. `tools/bps_eval.py` (the command line) loads it
by file path, and the integration imports it as `bps.survey_core` for the
panel's Robot survey tab. That is why it must stay as it is: standard library
only (no numpy, no homeassistant) and no relative imports, so it loads the
same way from a repo checkout, from /config/custom_components/bps/ on the HA
host, or from anywhere BPS_SURVEY_CORE points.

Nothing here does I/O of its own. The driver reaches the robot only through
an injected async `link` (see drive_survey), and BPS's fixes only through an
injected `heard`, so the same loop runs over HA's REST API from the CLI and
in-process from the integration, and against a simulated robot in the tests.
"""
import asyncio
import hashlib
import json
import math
import re
import time
import unicodedata


# --------------------------------------------------------------------------- #
# Layout: what scoring needs to know about the house
# --------------------------------------------------------------------------- #
def parse_layout(raw):
    """The layout dict, from a read_text response, a read_text dump, or a copy
    of config/.storage/bps. {} when there is none."""
    if isinstance(raw, dict) and isinstance(raw.get("data"), dict) and "floor" in raw["data"]:
        return raw["data"]
    coords = raw.get("coordinates") if isinstance(raw, dict) and "coordinates" in raw else raw
    if isinstance(coords, str):
        coords = json.loads(coords) if coords.strip() else {}
    return coords if isinstance(coords, dict) else {}


def _xy_list(cords):
    """Zone corners as [(x, y), ...], tolerating a JSON-string legacy form."""
    if isinstance(cords, str):
        try:
            cords = json.loads(cords)
        except json.JSONDecodeError:
            return []
    out = []
    for c in cords or []:
        if isinstance(c, dict) and isinstance(c.get("x"), (int, float)) \
                and isinstance(c.get("y"), (int, float)):
            out.append((float(c["x"]), float(c["y"])))
    return out


def zone_points(zone):
    """A zone's polygon in drawing order, exactly as BPS builds it.

    Legacy rectangle zones (poly false, four corners) were stored in scan
    order, and BPS sorts those around their centre; polygon zones keep their
    drawn order. Getting this different from BPS would give a different room.
    """
    pts = list(zone.get("cords") or [])
    if not zone.get("poly") and len(pts) == 4:
        cx = sum(p[0] for p in pts) / 4.0
        cy = sum(p[1] for p in pts) / 4.0
        pts.sort(key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
    return pts


def layout_snapshot(layout):
    """What scoring needs to know about the house, frozen at record time:
    per floor the scale, zones and receivers (position, height, correction),
    plus tracker heights and trims. Auto-calibration rewrites corrections
    every 15 minutes, so a score has to know which ones it ran under."""
    floors = {}
    for floor in layout.get("floor", []) or []:
        name = floor.get("name") if isinstance(floor, dict) else None
        if not name:
            continue
        scale = floor.get("scale")
        receivers = {}
        for r in floor.get("receivers") or []:
            c = r.get("cords") if isinstance(r, dict) else None
            if not r.get("entity_id") or not isinstance(c, dict):
                continue
            if not isinstance(c.get("x"), (int, float)) or not isinstance(c.get("y"), (int, float)):
                continue
            receivers[r["entity_id"]] = {
                "x": float(c["x"]), "y": float(c["y"]),
                "height": r.get("height") if isinstance(r.get("height"), (int, float)) else None,
                "correction": r.get("correction"),
            }
        floors[name] = {
            "scale": float(scale) if isinstance(scale, (int, float)) and scale > 0 else None,
            "zones": [{"name": z.get("entity_id"), "cords": _xy_list(z.get("cords")),
                       "poly": bool(z.get("poly")), "no_go": bool(z.get("no_go"))}
                      for z in floor.get("zones") or [] if isinstance(z, dict)],
            "receivers": receivers,
        }
    return {
        "floors": floors,
        "tracker_heights": dict(layout.get("tracker_heights") or {}),
        "tracker_ref_offsets": dict(layout.get("tracker_ref_offsets") or {}),
        "auto_calibration": bool(layout.get("auto_calibration")),
    }


def corrections_hash(snapshot):
    """A short fingerprint of everything calibration can change between two
    runs: every receiver's correction and every tracker trim. Two recordings
    with different hashes were not scored under the same calibration."""
    parts = []
    for fname in sorted(snapshot.get("floors") or {}):
        for rid, r in sorted(snapshot["floors"][fname]["receivers"].items()):
            parts.append([fname, rid, r.get("correction")])
    parts.append(sorted((snapshot.get("tracker_ref_offsets") or {}).items()))
    return hashlib.sha1(json.dumps(parts, sort_keys=True).encode("utf-8")).hexdigest()[:12]


_LENGTH_TO_M = {"m": 1.0, "cm": 0.01, "mm": 0.001, "km": 1000.0,
                "ft": 0.3048, "in": 0.0254, "yd": 0.9144, "mi": 1609.344}


def sensor_metres(state):
    """A distance sensor's state in metres. Bermuda reports in the user's
    unit; BPS converts a known length unit to metres and takes anything else
    as metres already, and so does this."""
    if not isinstance(state, dict):
        return None
    value = _state_number(state.get("state"))
    if value is None:
        return None
    unit = (state.get("attributes") or {}).get("unit_of_measurement")
    return value * _LENGTH_TO_M.get(unit, 1.0)


def _state_number(state):
    try:
        v = float(state)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #
def _ts(sample):
    """A sample's `updated` epoch; missing/null/non-numeric sorts first as 0.0."""
    t = sample.get("updated")
    return float(t) if isinstance(t, (int, float)) else 0.0


def percentile(values, pct):
    """Linear-interpolation percentile of an unsorted list (pct in 0..100)."""
    if not values:
        return float("nan")
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    rank = (pct / 100.0) * (len(s) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (rank - lo)


def _point_seg_dist(p, a, b):
    """Distance from point p to segment a-b (all (x, y) tuples)."""
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    if seg2 == 0.0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


# --------------------------------------------------------------------------- #
# Robot ground truth: registration (pure - unit tested)
# --------------------------------------------------------------------------- #
# Registration gates. Room-box centres and drawn zones never agree exactly
# (the robot's rooms stop at furniture, a drawn zone often runs to the wall),
# so these are about catching a WRONG match, not demanding a perfect one.
REG_MAX_RMS_M = 0.75
REG_MAX_LOO_M = 1.5
REG_SCALE_TOL = 0.10
# A scale the user holds, as a ratio to the floor's own px/m: past these the
# floor's scale is what's wrong, and that is fixed in Map & Setup.
SCALE_RATIO_MIN = 0.5
SCALE_RATIO_MAX = 2.0
STOP_MAX_MOVE_M = 0.15     # the robot moved during a stop: not a stop
STOP_SETTLE_S = 30.0       # Bermuda smoothing + BPS's Kalman filter settling
DEFAULT_TRACKER_HEIGHT_M = 1.0   # BPS's own default (TRACKER_HEIGHT_M)


def polygon_centroid(pts):
    """Area centroid of a polygon [(x, y), ...]; the vertex mean if it has no area."""
    n = len(pts)
    area = cx = cy = 0.0
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        cross = x0 * y1 - x1 * y0
        area += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    if abs(area) < 1e-9:
        return (sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n)
    return (cx / (3.0 * area), cy / (3.0 * area))


def _bbox_centre(pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0)


def _norm_name(name):
    return "".join(ch for ch in str(name or "").casefold() if ch.isalnum())


def _room_field(room, key):
    """One field of a robot room, from a dict (the attribute as JSON, over the
    REST API or from a file) or from an object (in-process, the attribute is
    {segment id: Room dataclass}). None when it has no such field."""
    if isinstance(room, dict):
        return room.get(key)
    return getattr(room, key, None)


def robot_rooms(rooms):
    """[{name, box: (x0, y0, x1, y1)}] from roborock_custom_map's `rooms`
    attribute - a dict keyed by segment (or a list) of x0/y0/x1/y1 boxes in
    the robot's own millimetres. The keys are never used, so string (JSON)
    and int (in-process) segment ids are the same. Unnamed or malformed rooms
    are dropped."""
    values = rooms.values() if isinstance(rooms, dict) else (rooms or [])
    out = []
    for r in values:
        name = _room_field(r, "name")
        if not name:
            continue
        try:
            box = tuple(float(_room_field(r, k)) for k in ("x0", "y0", "x1", "y1"))
        except (TypeError, ValueError):
            continue  # a missing corner reads as None: float(None) is a TypeError
        if all(math.isfinite(v) for v in box):
            out.append({"name": name, "box": box})
    return out


def match_rooms(rooms, zones, aliases=None, zone_point="bbox"):
    """Pair robot rooms with BPS zones of the same name.

    Returns (pairs, unmatched rooms, unmatched zones). A pair holds the robot
    room's box centre in mm and the zone's point in px: its bounding-box
    centre (zone_point="bbox") or area centroid ("centroid"). Box against box
    is the right comparison when the two maps are square to each other, which
    they almost always are (a robot aligns its map to the walls, and floor
    plans are drawn square); `register` tries both and keeps the better fit.
    aliases maps a robot room name to a BPS zone name for rooms named
    differently in the two places.
    """
    by_name = {}
    for z in zones:
        if z.get("no_go") or len(z.get("cords") or []) < 3 or not z.get("name"):
            continue
        by_name.setdefault(_norm_name(z["name"]), z)
    alias = {_norm_name(k): _norm_name(v) for k, v in (aliases or {}).items()}
    pairs, unmatched, used = [], [], set()
    for room in robot_rooms(rooms):
        key = alias.get(_norm_name(room["name"]), _norm_name(room["name"]))
        zone = by_name.get(key)
        if zone is None or key in used:
            unmatched.append(room["name"])
            continue
        used.add(key)
        x0, y0, x1, y1 = room["box"]
        pts = zone_points(zone)
        px = _bbox_centre(pts) if zone_point == "bbox" else polygon_centroid(pts)
        pairs.append({"name": zone["name"], "room": room["name"],
                      "mm": ((x0 + x1) / 2.0, (y0 + y1) / 2.0), "px": px, "weight": 1.0})
    unmatched_zones = sorted(z["name"] for k, z in by_name.items() if k not in used)
    return pairs, unmatched, unmatched_zones


def _robot_complex(mm, flip):
    """A robot point as a complex number. Robot maps are y-up and floor-plan
    pixels are y-down, so the expected mapping mirrors y (flip=True)."""
    return complex(mm[0], -mm[1]) if flip else complex(mm[0], mm[1])


def fit_similarity(pairs, flip=True, scale=None, rotation=None):
    """Weighted least-squares px = a*z + b, z the robot point as a complex number.

    a carries rotation and scale (px per mm), b the shift. With `scale` given
    (px per mm), |a| is held there; with `rotation` given (radians, the angle
    of a), that is held. Whatever isn't held is fitted around what is, and
    the shift always is. Needs two distinct points; returns None otherwise,
    and for a held rotation that only fits with a negative scale (turned the
    wrong way round: no scale can make it fit).
    """
    if len(pairs) < 2:
        return None
    ws = [float(p.get("weight", 1.0)) for p in pairs]
    zs = [_robot_complex(p["mm"], flip) for p in pairs]
    ps = [complex(p["px"][0], p["px"][1]) for p in pairs]
    total = sum(ws)
    zm = sum(w * z for w, z in zip(ws, zs)) / total
    pm = sum(w * q for w, q in zip(ws, ps)) / total
    num = sum(w * (q - pm) * (z - zm).conjugate() for w, z, q in zip(ws, zs, ps))
    den = sum(w * abs(z - zm) ** 2 for w, z in zip(ws, zs))
    if den <= 0:
        return None
    if rotation is None:
        if abs(num) == 0:
            return None
        a = num / den
        if scale is not None:
            a = scale * num / abs(num)
    else:
        turn = complex(math.cos(rotation), math.sin(rotation))
        if scale is None:
            # The least-squares scale along the held direction.
            s = (turn.conjugate() * num).real / den
            if s <= 0:
                return None
        else:
            s = scale
        a = s * turn
    b = pm - a * zm
    return {"a": [a.real, a.imag], "b": [b.real, b.imag], "flip": bool(flip)}


def apply_registration(reg, mm):
    """Robot millimetres -> floor-plan pixels."""
    a = complex(reg["a"][0], reg["a"][1])
    b = complex(reg["b"][0], reg["b"][1])
    p = a * _robot_complex(mm, reg["flip"]) + b
    return (p.real, p.imag)


def registration_report(pairs, floor_scale, flip=True, scale=None, rotation=None):
    """Fit, then judge the fit: residual per pair (m), RMS, leave-one-out
    error per pair (refit without it, predict it), fitted scale against the
    floor's, and rotation. Leave-one-out is what catches a mismatched room:
    with it left out, the others put it somewhere else entirely. The
    refits hold what the fit holds (scale, rotation: see fit_similarity)."""
    reg = fit_similarity(pairs, flip, scale, rotation)
    if reg is None:
        return None
    s = floor_scale or 1.0
    rows = []
    for i, p in enumerate(pairs):
        pred = apply_registration(reg, p["mm"])
        resid = math.hypot(pred[0] - p["px"][0], pred[1] - p["px"][1]) / s
        loo = None
        if len(pairs) >= 4:
            sub = fit_similarity(pairs[:i] + pairs[i + 1:], flip, scale, rotation)
            if sub is not None:
                q = apply_registration(sub, p["mm"])
                loo = math.hypot(q[0] - p["px"][0], q[1] - p["px"][1]) / s
        rows.append({"name": p["name"], "residual_m": resid, "loo_m": loo})
    a = complex(reg["a"][0], reg["a"][1])
    wsum = sum(float(p.get("weight", 1.0)) for p in pairs)
    rms = math.sqrt(sum(float(p.get("weight", 1.0)) * r["residual_m"] ** 2
                        for p, r in zip(pairs, rows)) / wsum)
    loos = [r["loo_m"] for r in rows if r["loo_m"] is not None]
    return {
        **reg,
        "px_per_m": abs(a) * 1000.0,
        "scale_ratio": (abs(a) * 1000.0 / floor_scale) if floor_scale else None,
        "rotation_deg": math.degrees(math.atan2(a.imag, a.real)),
        "rms_m": rms,
        "loo_max_m": max(loos) if loos else None,
        "pairs": [{**{k: p[k] for k in ("name", "room", "mm", "px") if k in p}, **r}
                  for p, r in zip(pairs, rows)],
    }


def registration_problems(report, mirrored=None, max_rms=REG_MAX_RMS_M,
                          max_loo=REG_MAX_LOO_M, scale_tol=REG_SCALE_TOL,
                          fixed_scale=False, unmirrored=None):
    """Plain-language reasons not to trust a registration; [] when it holds.

    mirrored is the mirrored fit, compared against `unmirrored` (the normal
    fit, by default the report itself). With a rotation or scale held, both
    must be the fits with nothing held: a held value that is off makes the
    report bad, which says nothing about the floor plan being flipped, and
    must not hide a plan that is."""
    if report is None:
        return ["need at least 2 distinct matched points to fit anything"]
    problems = []
    n = len(report["pairs"])
    if n < 3:
        problems.append(f"only {n} matched rooms/pins: 3 or more are needed to check a fit")
    if report["rms_m"] > max_rms:
        problems.append(f"rooms disagree by {report['rms_m']:.2f} m RMS (limit {max_rms} m)")
    if report["loo_max_m"] is not None and report["loo_max_m"] > max_loo:
        worst = max((p for p in report["pairs"] if p["loo_m"] is not None),
                    key=lambda p: p["loo_m"])
        problems.append(f"'{worst['name']}' lands {worst['loo_m']:.2f} m away when fitted "
                        f"from the others (limit {max_loo} m): wrong room match?")
    if not fixed_scale and report["scale_ratio"] is not None \
            and abs(report["scale_ratio"] - 1.0) > scale_tol:
        problems.append(f"the robot map implies {report['px_per_m']:.1f} px/m but the floor says "
                        f"{report['px_per_m'] / report['scale_ratio']:.1f} px/m "
                        f"({(report['scale_ratio'] - 1) * 100:+.0f}%): the floor's scale, or a room "
                        "match, is wrong")
    normal = report if unmirrored is None else unmirrored
    if mirrored is not None and mirrored["rms_m"] < 0.5 * normal["rms_m"]:
        problems.append("a MIRRORED fit matches far better: is the floor plan image flipped?")
    return problems


PIN_WEIGHT = 4.0   # a pin is an exact point pair; a room centre is only roughly one


class RegistrationError(ValueError):
    """Nothing to fit. Carries the room match, so a caller can show which
    rooms found no zone of their name (and offer aliases for them)."""

    def __init__(self, message, matched=0, unmatched=(), unmatched_zones=()):
        super().__init__(message)
        self.matched = matched
        self.unmatched = list(unmatched)
        self.unmatched_zones = list(unmatched_zones)


class HeldRotationError(ValueError):
    """A held rotation the rooms only take with the map the wrong way round
    (a negative scale). Not a RegistrationError: there is a fit, just not at
    that angle. Its own type so a caller can tell that the holds, not the
    rooms, are what stopped the fit."""


def _pin_pairs(pins):
    """Pins as fit pairs. A pin is {"mm": [x, y], "px": [x, y]} (the panel's
    form: where the robot stood, and where that is on the floor plan), or a
    pair the CLI already built from --pin, whose name and weight are kept."""
    out = []
    for i, pin in enumerate(pins or [], 1):
        try:
            mm = tuple(float(v) for v in pin["mm"])
            px = tuple(float(v) for v in pin["px"])
        except (KeyError, TypeError, ValueError):
            mm = px = ()
        if len(mm) != 2 or len(px) != 2:
            raise ValueError(f"a pin needs [x, y] in robot mm and in floor px, got {pin!r}")
        out.append({"name": pin.get("name") or f"pin {i}", "mm": mm, "px": px,
                    "weight": float(pin.get("weight", PIN_WEIGHT))})
    return out


def _real(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{what} must be a number")
    try:
        # An integer too big for a float is not a finite number either.
        return float(value)
    except OverflowError:
        return math.inf


def held_rotation_deg(value):
    """A rotation the user holds, in degrees as `rotation_deg` reports it,
    normalised to (-180, 180]; None (not held) stays None. ValueError for
    anything but a finite number."""
    if value is None:
        return None
    deg = _real(value, "the rotation")
    if not math.isfinite(deg):
        raise ValueError("the rotation must be a finite number of degrees")
    deg = math.fmod(deg, 360.0)
    if deg <= -180.0:
        deg += 360.0
    elif deg > 180.0:
        deg -= 360.0
    return deg + 0.0   # never -0.0


def held_scale_ratio(value):
    """A scale the user holds, as a ratio to the floor's own px/m (1 = the
    floor's scale); None (not held) stays None. ValueError outside
    SCALE_RATIO_MIN..SCALE_RATIO_MAX, or for anything but a number."""
    if value is None:
        return None
    ratio = _real(value, "the scale")
    if not (math.isfinite(ratio) and SCALE_RATIO_MIN <= ratio <= SCALE_RATIO_MAX):
        raise ValueError(f"the scale must be between {SCALE_RATIO_MIN:g} and {SCALE_RATIO_MAX:g} "
                         "(1 = the floor's own scale)")
    return ratio


def register_floor(floor_info, rooms, *, aliases=None, pins=None, fix_scale=False,
                   scale_ratio=None, rotation_deg=None, floor_name, map_entity,
                   max_rms=REG_MAX_RMS_M, max_loo=REG_MAX_LOO_M, scale_tol=REG_SCALE_TOL):
    """Line the robot's map up with one BPS floor: the registration `register`
    writes to reg.json, its problems included ([] when the fit holds up).
    Whether to keep a fit that has problems is the caller's call.

    floor_info is a layout_snapshot floor, rooms the map entity's `rooms`
    attribute. Both ways of placing a zone (bbox and centroid, see
    match_rooms) are fitted and the lower RMS kept. The mirrored fit is made
    only to compare: far better mirrored means a flipped floor plan image.
    That check is made with nothing held, so no hold can fake or hide it.

    scale_ratio holds the scale at that ratio to the floor's own px/m
    (fix_scale=True is scale_ratio=1.0; a scale_ratio given wins), and
    rotation_deg holds the rotation (degrees, as rotation_deg reports it).
    What isn't held is fitted around what is; "fit_free" is the fit with
    nothing held, for comparison (None if there is none).

    Raises ValueError for a floor with no scale, a malformed pin, a hold out
    of range, or a held rotation that only fits the map the wrong way round
    (HeldRotationError); and RegistrationError (a ValueError) when fewer
    than 2 distinct rooms and pins match: nothing to fit.
    """
    scale = floor_info.get("scale")
    if not scale:
        raise ValueError(f"floor '{floor_name}' has no scale set; set it in the BPS panel first")
    ratio = held_scale_ratio(scale_ratio)
    if ratio is None and fix_scale:
        ratio = 1.0
    rot_deg = held_rotation_deg(rotation_deg)
    zones = floor_info.get("zones") or []
    pin_pairs = _pin_pairs(pins)
    fixed = scale * ratio / 1000.0 if ratio is not None else None
    rot = math.radians(rot_deg) if rot_deg is not None else None

    best = free_best = None
    for zone_point in ("bbox", "centroid"):
        pairs, _unmatched, _unmatched_zones = match_rooms(rooms, zones, aliases, zone_point)
        report = registration_report(pairs + pin_pairs, scale, True, fixed, rot)
        if report is not None and (best is None or report["rms_m"] < best[0]["rms_m"]):
            best = (report, zone_point, pairs)
        # The fit with nothing held, its zones placed its own best way: what
        # the rooms say on their own. With nothing held it is the fit itself.
        free = (report if fixed is None and rot is None
                else registration_report(pairs + pin_pairs, scale))
        if free is not None and (free_best is None or free["rms_m"] < free_best[0]["rms_m"]):
            free_best = (free, pairs)
    if best is None and rot is not None and free_best is not None:
        # There is a fit, just not at that angle: with the rotation held, only
        # a negative scale would line the rooms up.
        raise HeldRotationError("the rotation you set turns the map the wrong way round: the rooms "
                                f"say about {round(free_best[0]['rotation_deg'], 1) + 0.0:.1f} deg")
    if best is None:
        pairs, unmatched, unmatched_zones = match_rooms(rooms, zones, aliases)
        raise RegistrationError(
            f"need at least 2 matched rooms to line the maps up, matched {len(pairs)} "
            f"(robot rooms with no zone of that name: {', '.join(map(str, unmatched)) or 'none'}; "
            f"zones with no robot room of that name: {', '.join(map(str, unmatched_zones)) or 'none'})",
            len(pairs), unmatched, unmatched_zones)
    report, zone_point, pairs = best
    if rot_deg is not None:
        # The angle as held, not its round trip through radians and atan2
        # (-1.6 can come back as -1.6000000000000003).
        report = {**report, "rotation_deg": rot_deg}
    everything = pairs + pin_pairs
    # The flip check is the rooms' own: normal and mirrored with nothing held
    # (the zones placed as the free fit places them), so it says the same
    # whatever is held. A held angle or scale that's off makes the held fit
    # bad, which says nothing about the floor plan being flipped; nor may it
    # make the mirrored fit look no better than a normal one (a scale held a
    # few percent off would hide a plan that really is flipped).
    normal, free_pairs = free_best if free_best is not None else (None, pairs)
    mirrored = (registration_report(free_pairs + pin_pairs, scale, False)
                if normal is not None else None)
    problems = registration_problems(report, mirrored, max_rms, max_loo, scale_tol,
                                     fixed_scale=fixed is not None, unmirrored=normal)
    free = report if fixed is None and rot is None else registration_report(everything, scale)
    fit_free = None if free is None else {
        "rotation_deg": free["rotation_deg"], "scale_ratio": free["scale_ratio"],
        "rms_m": free["rms_m"]}
    return {"version": 1, "created": time.time(), "floor": floor_name, "floor_scale": scale,
            "map_entity": map_entity, "zone_point": zone_point,
            "fixed_scale": fixed is not None, "rotation_set": rot is not None,
            "scale_set": fixed is not None, "fit_free": fit_free, "problems": problems, **report}


# --------------------------------------------------------------------------- #
# Robot ground truth: zones and stop scoring (pure - unit tested)
# --------------------------------------------------------------------------- #
def _point_in_polygon(pt, poly):
    x, y = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xc = (x2 - x1) * (y - y1) / (y2 - y1) + x1
            if x < xc:
                inside = not inside
    return inside


def _poly_edge_distance(pt, poly):
    return min(_point_seg_dist(pt, poly[i], poly[(i + 1) % len(poly)]) for i in range(len(poly)))


def zone_for_point(zones, pt):
    """The zone BPS would report for a point, by BPS's own rule
    (find_zone_for_point): a zone that covers it (boundary included) first,
    else the nearest edge among zones whose 5% buffer reaches it, no-go zones
    never, else "unknown"."""
    candidates = []
    for z in zones:
        if z.get("no_go") or not z.get("name"):
            continue
        poly = zone_points(z)
        if len(poly) < 3:
            continue
        edge = _poly_edge_distance(pt, poly)
        if edge <= 1e-9 or _point_in_polygon(pt, poly):
            return z["name"]
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        buffer_size = ((max(xs) - min(xs)) + (max(ys) - min(ys))) / 2.0 * 0.05
        if edge < buffer_size:
            candidates.append((edge, z["name"]))
    if candidates:
        candidates.sort()
        return candidates[0][1]
    return "unknown"


def _mode(values):
    counts = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    return max(counts, key=lambda k: (counts[k], str(k))) if counts else None


# Nearer than this to a receiver, the ~0.5 m line-up between the two maps is
# a large share of the true distance, and the ratio says more about the
# line-up than about the receiver.
RATIO_MIN_TRUTH_M = 2.0
# A truth this close to a room's edge is within the line-up's own error of
# the next room, so whether BPS named "the right room" there is a coin toss.
ZONE_EDGE_MARGIN_M = 0.5
SIGN_TEST_MIN_PAIRS = 6


def _zone_edge_distance(zones, name, pt):
    for z in zones:
        if z.get("name") == name:
            poly = zone_points(z)
            if len(poly) >= 3:
                return _poly_edge_distance(pt, poly)
    return None


def tracker_trim_factor(layout, tracker):
    """BPS's distance factor for a tracker's ref-power trim: 10^(dB/30)."""
    off = ((layout or {}).get("tracker_ref_offsets") or {}).get(tracker)
    return 10.0 ** (off / 30.0) if isinstance(off, (int, float)) else 1.0


def score_stop(stop, fixes, sensor_rows, floor_info, settle_s=STOP_SETTLE_S, tracker_factor=1.0):
    """Score one ground-truth stop.

    fixes are the tracker's recorded BPS fixes and sensor_rows its recorded
    Bermuda distances (both on HA's clock). Only the part of the stop after
    `settle_s` counts: Bermuda smooths over ~15 cycles and BPS's Kalman filter
    then has to walk over from wherever the tracker was before.

    The floor comes first. If most fixes in the window are on another floor,
    the stop is a failure - wrong floor is wrong room, whatever the few
    right-floor fixes say - and it stays in the results as one.

    Per receiver, two ratios against the true 3-D distance (above 1 reads
    long): Bermuda's own reading, and that reading after BPS's correction for
    the receiver and the tracker's trim - the distance BPS actually solves
    with. The first says what correction a receiver needs, the second whether
    the one it has does its job. Without the receiver's mount height the
    truth is only horizontal, and the row says so.
    """
    t0 = float(stop["t0"]) + settle_s
    t1 = float(stop["t1"])
    truth = stop["truth_px"]
    scale = floor_info.get("scale") or 1.0
    units = "m" if floor_info.get("scale") else "px"
    window = [f for f in fixes if t0 <= _ts(f) <= t1]
    on_floor = [f for f in window if f.get("floor") == stop["floor"]]

    def points(key):
        out = []
        for f in on_floor:
            c = f.get(key)
            if isinstance(c, (list, tuple)) and len(c) >= 2 \
                    and isinstance(c[0], (int, float)) and isinstance(c[1], (int, float)):
                out.append((c[0], c[1]))
        return out

    def errors(key):
        return [math.hypot(x - truth[0], y - truth[1]) / scale for x, y in points(key)]

    pub, raw = errors("cords"), errors("raw")
    # Where BPS put the tag during the stop, for drawing next to the truth:
    # the per-axis median of what it published, which one stray fix can't drag.
    published = points("cords")
    fix_px = [percentile([p[0] for p in published], 50),
              percentile([p[1] for p in published], 50)] if published else None
    floor_share = len(on_floor) / len(window) if window else None
    floor_ok = floor_share is not None and floor_share >= 0.5

    zones = floor_info.get("zones") or []
    zone_truth = zone_for_point(zones, truth)
    zone_note = None
    if zone_truth == "unknown":
        zone_note = "truth is outside every room"
    elif floor_info.get("scale"):
        edge = _zone_edge_distance(zones, zone_truth, truth)
        if edge is not None and edge / floor_info["scale"] < ZONE_EDGE_MARGIN_M:
            zone_note = f"truth within {ZONE_EDGE_MARGIN_M:g} m of a room edge"
    names = [f.get("zone") for f in on_floor]
    zone_share = sum(1 for z in names if z == zone_truth) / len(names) if names else None
    if not window:
        zone_ok = None
    elif not floor_ok:
        zone_ok = False
    elif zone_note:
        zone_ok = None
    else:
        zone_ok = zone_share > 0.5

    result = {
        "label": stop.get("label"), "tracker": stop.get("tracker"), "floor": stop["floor"],
        "truth_px": list(truth), "scale": floor_info.get("scale"), "units": units,
        "n_window": len(window), "n": len(on_floor), "wrong_floor": len(window) - len(on_floor),
        "floor_share": floor_share, "floor_ok": floor_ok,
        "error": percentile(pub, 50) if pub else None,
        "error_p90": percentile(pub, 90) if pub else None,
        "raw_error": percentile(raw, 50) if raw else None,
        "zone_truth": zone_truth, "zone_reported": _mode(names), "zone_share": zone_share,
        "zone_ok": zone_ok, "zone_note": zone_note,
        "receivers": {}, "fix_px": fix_px,
    }
    height = stop.get("height_m")
    by_receiver = {}
    for row in sensor_rows:
        t = row.get("t")
        if isinstance(t, (int, float)) and t0 <= t <= t1 and isinstance(row.get("value"), (int, float)):
            by_receiver.setdefault(row.get("receiver"), []).append(float(row["value"]))
    for receiver, values in by_receiver.items():
        rx = (floor_info.get("receivers") or {}).get(receiver)
        if rx is None or len(values) < 3 or not floor_info.get("scale"):
            continue
        horizontal = math.hypot(rx["x"] - truth[0], rx["y"] - truth[1]) / floor_info["scale"]
        known_height = isinstance(rx.get("height"), (int, float)) and isinstance(height, (int, float))
        true_m = math.hypot(horizontal, rx["height"] - height) if known_height else horizontal
        corr = rx.get("correction")
        corr = float(corr) if isinstance(corr, (int, float)) and corr > 0 else 1.0
        reading = percentile(values, 50)
        applied = reading * corr * tracker_factor
        usable = true_m >= RATIO_MIN_TRUTH_M
        result["receivers"][receiver] = {
            "reading_m": reading, "applied_m": applied, "correction": corr,
            "true_m": true_m, "height_known": known_height,
            "ratio": reading / true_m if usable else None,
            "applied_ratio": applied / true_m if usable else None,
        }
    return result


def score_stops(stops, header, fixes_by_ent, sensors_by_ent, settle_s=STOP_SETTLE_S):
    """Score every valid stop, then summarise per tracker: how many stops BPS
    put on the wrong floor, the median and p90 error over the stops it got the
    floor right, how often it named the right room, and each receiver's
    median ratios across stops (with dB equivalents at BPS's attenuation 3:
    30*log10(ratio), positive = reads long)."""
    layout = header.get("layout") or {}
    floors = layout.get("floors") or {}
    scales = header.get("scales") or {}
    per_stop, skipped = [], []
    for stop in stops:
        if not stop.get("valid", True):
            skipped.append((stop.get("label"), stop.get("reason") or "invalid"))
            continue
        info = dict(floors.get(stop.get("floor")) or {})
        if not info.get("scale") and scales.get(stop.get("floor")):
            info["scale"] = scales[stop["floor"]]
        tracker = stop.get("tracker")
        res = score_stop(stop, fixes_by_ent.get(tracker, []), sensors_by_ent.get(tracker, []),
                         info, settle_s, tracker_trim_factor(layout, tracker))
        if res["n_window"] == 0:
            if fixes_by_ent.get(tracker):
                why = "no fixes after the settle time"
            else:
                why = f"tracker '{tracker}' has no fixes in this recording (it has: {sorted(fixes_by_ent)})"
            skipped.append((stop.get("label"), why))
            continue
        per_stop.append(res)
    summary = {}
    for res in per_stop:
        s = summary.setdefault(res["tracker"], {
            "stops": 0, "wrong_floor_stops": 0, "errors": [], "raw": [], "zone_ok": 0,
            "zone_n": 0, "zone_unscored": 0, "ratios": {}, "units": res["units"]})
        s["stops"] += 1
        if not res["floor_ok"]:
            s["wrong_floor_stops"] += 1
        elif res["error"] is not None:
            s["errors"].append(res["error"])
            if res["raw_error"] is not None:
                s["raw"].append(res["raw_error"])
        if res["zone_ok"] is None:
            s["zone_unscored"] += 1
        else:
            s["zone_n"] += 1
            s["zone_ok"] += 1 if res["zone_ok"] else 0
        for receiver, r in res["receivers"].items():
            if r["ratio"] is None:
                continue
            slot = s["ratios"].setdefault(receiver, {"raw": [], "applied": [], "height_known": True,
                                                     "correction": r["correction"]})
            slot["raw"].append(r["ratio"])
            slot["applied"].append(r["applied_ratio"])
            slot["height_known"] &= r["height_known"]
    for s in summary.values():
        errs, raws = s.pop("errors"), s.pop("raw")
        s["error_median"] = percentile(errs, 50) if errs else None
        s["error_p90"] = percentile(errs, 90) if errs else None
        s["raw_median"] = percentile(raws, 50) if raws else None
        s["zone_accuracy"] = s["zone_ok"] / s["zone_n"] if s["zone_n"] else None
        for r in s["ratios"].values():
            raw_values, applied_values = r.pop("raw"), r.pop("applied")
            ratio, applied = percentile(raw_values, 50), percentile(applied_values, 50)
            r.update({"ratio": ratio, "db": 30.0 * math.log10(ratio),
                      "applied_ratio": applied, "applied_db": 30.0 * math.log10(applied),
                      "stops": len(raw_values)})
    return {"stops": per_stop, "skipped": skipped, "summary": summary}


def median_interval(values, level=0.95):
    """A distribution-free interval for the median of `values` (sign-test
    order statistics), or None when there are too few for `level` - fewer
    than 6 at 95%. It says honestly when one survey can't tell you anything,
    where a bootstrap on 2 values happily invents an interval."""
    n = len(values)
    s = sorted(values)
    k_best, cdf = None, 0.0
    for k in range(0, (n + 1) // 2):
        cdf += math.comb(n, k) / 2.0 ** n
        if 1.0 - 2.0 * cdf >= level:
            k_best = k
        else:
            break
    return None if k_best is None else (s[k_best], s[n - 1 - k_best])


def paired_compare(current, baseline, max_apart_m=1.0):
    """Compare two stop scorings stop by stop, matched on label and tracker.

    Stops whose truths are more than max_apart_m apart are not the same spot
    (a label reused for somewhere else) and are listed, not compared. A
    floor that went right or wrong is counted on its own; errors are
    compared only where both runs had the floor right. Returns the median
    error change (negative = better now) with its 95% interval - None when
    fewer than 6 stops pair up.
    """
    base = {(s["label"], s["tracker"]): s for s in baseline["stops"]}
    deltas, mismatched = [], []
    counts = {"zone_better": 0, "zone_worse": 0, "floor_better": 0, "floor_worse": 0}
    for s in current["stops"]:
        b = base.get((s["label"], s["tracker"]))
        if b is None:
            continue
        scale = s.get("scale") or 1.0
        if math.hypot(s["truth_px"][0] - b["truth_px"][0],
                      s["truth_px"][1] - b["truth_px"][1]) / scale > max_apart_m:
            mismatched.append(s["label"])
            continue
        if s["floor_ok"] != b["floor_ok"]:
            counts["floor_better" if s["floor_ok"] else "floor_worse"] += 1
        elif s["floor_ok"] and s["error"] is not None and b["error"] is not None:
            deltas.append(s["error"] - b["error"])
        if s["zone_ok"] is not None and b["zone_ok"] is not None and s["zone_ok"] != b["zone_ok"]:
            counts["zone_better" if s["zone_ok"] else "zone_worse"] += 1
    out = {"pairs": len(deltas), "mismatched": mismatched, **counts}
    if deltas:
        out["median_change"] = percentile(deltas, 50)
        out["ci95"] = median_interval(deltas)
    return out


def dedupe_stops(stops):
    """Keep the last valid stop per (label, tracker) - a re-marked stop
    replaces the earlier one - and report which keys were repeated."""
    kept, seen, repeated = [], {}, []
    for stop in stops:
        if not stop.get("valid", True):
            kept.append(stop)
            continue
        key = (stop.get("label"), stop.get("tracker"))
        if key in seen:
            repeated.append(key)
            kept[seen[key]] = None
        seen[key] = len(kept)
        kept.append(stop)
    return [s for s in kept if s is not None], repeated


def calibration_differences(layout_a, layout_b, trackers):
    """What calibration differs between two recordings, for the trackers being
    scored: receiver corrections, and those trackers' trims. [] if nothing."""
    diffs = []
    fa, fb = (layout_a or {}).get("floors") or {}, (layout_b or {}).get("floors") or {}
    for fname in sorted(set(fa) | set(fb)):
        ra = (fa.get(fname) or {}).get("receivers") or {}
        rb = (fb.get(fname) or {}).get("receivers") or {}
        changed = sorted(r for r in set(ra) | set(rb)
                         if (ra.get(r) or {}).get("correction") != (rb.get(r) or {}).get("correction"))
        if changed:
            diffs.append(f"{len(changed)} receiver correction(s) on '{fname}' "
                         f"(e.g. {', '.join(changed[:3])})")
    oa = (layout_a or {}).get("tracker_ref_offsets") or {}
    ob = (layout_b or {}).get("tracker_ref_offsets") or {}
    for t in sorted(trackers):
        if oa.get(t) != ob.get(t):
            diffs.append(f"the trim of '{t}' ({oa.get(t)} vs {ob.get(t)} dB)")
    return diffs


# --------------------------------------------------------------------------- #
# Linking: the receivers BPS can hear a tracker through
# --------------------------------------------------------------------------- #
def _bermuda_range_uid(unique_id):
    """(device part, scanner part) of a Bermuda per-scanner distance sensor's
    unique_id ("<device>_<scanner address>_range", or "..._range_raw" for the
    unfiltered one), or (None, None) for any other unique_id."""
    uid = str(unique_id or "")
    for suffix in ("_range_raw", "_range"):
        if uid.endswith(suffix):
            head = uid[:-len(suffix)]
            if "_" not in head:
                return None, None
            device, scanner = head.rsplit("_", 1)
            scanner = scanner.strip().lower()
            return (device.strip().lower() or None, scanner) if scanner else (None, None)
    return None, None


def bermuda_scanner_key(unique_id):
    """The scanner part of a Bermuda per-scanner distance sensor's unique_id,
    lowercased; None for any other unique_id. The same physical scanner gives
    the same key on every tracker's sensor, whatever either was renamed to.
    It is an address: match on it, never show it."""
    return _bermuda_range_uid(unique_id)[1]


def bermuda_device_key(unique_id):
    """The tracker-device part of the same unique_id (shared by a tracker and
    its _unfiltered twin), or None. An address too: never show it."""
    return _bermuda_range_uid(unique_id)[0]


_DISTANCE_TO = re.compile(r"distance to\s+", re.IGNORECASE)


def _scanner_text(name):
    """The scanner's name inside a Bermuda distance sensor's name ("Distance
    to Salon TV probe", "Unfiltered Distance to ...", or a friendly name that
    ends that way), as written; None if it has none."""
    found = list(_DISTANCE_TO.finditer(str(name or "")))
    return (str(name)[found[-1].end():].strip() or None) if found else None


def _scanner_label(name):
    """_scanner_text as _norm_name compares names; None if it has none."""
    return _norm_name(_scanner_text(name)) or None


def receiver_links(tracker, receivers, sensors, also_placed=()):
    """The placed receivers BPS can't hear `tracker` through, and why.

    BPS reads sensor.<tracker>_distance_to_<receiver> and nothing else. Bermuda
    names that sensor once, after the scanner's name when it makes it, so a
    scanner renamed later keeps its old name in the sensors made before (the
    tag's), while trackers that came along after get the new one (the
    phone's): the receiver counts for the phone and silently not for the tag.
    A disabled sensor has no state at all, so it doesn't count either. Nor
    does one left over from another scanner under the receiver's name (a
    probe swapped for a new board, a name given to another probe).

    sensors: Bermuda's distance sensors, every tracker's, enabled or not, as
    dicts {"entity_id"; "name": Bermuda's own name for it ("Distance to
    <scanner>") or a friendly name ending that way, may be None; "scanner" and
    "device": bermuda_scanner_key / bermuda_device_key of its unique_id, or
    None; "disabled_by": None when enabled; "live": False for a sensor no
    integration provides right now (Home Assistant's restored placeholder: a
    leftover, or a scanner that is offline), None when that isn't known (a
    disabled sensor has no state), True when not given}.

    Returns a dict per receiver that doesn't count, in `receivers` order:
    {"receiver", "expected" (the entity id BPS reads), "kind", "sensor",
    "disabled_by", "unmatched", "offline", "live"}. kind is
      "disabled":      `expected` exists but is disabled;
      "renamed":       `expected` doesn't exist, but this tracker's sensor for
                       the same scanner does, as `sensor` (disabled_by is that
                       one's);
      "wrong_scanner": `expected` is another scanner's than the receiver's:
                       the other trackers' working sensors for the receiver
                       carry another scanner key. `sensor` is this
                       tracker's sensor for the right scanner, if it has one;
                       "live" is True when `expected` still works, so BPS
                       places that other probe's distances at the receiver;
      "dead":          `expected` exists but no integration provides it.
                       `sensor` is `expected`, or this tracker's sensor named
                       after the same probe for another scanner: the new
                       board's, IF the board was replaced (Bermuda names it
                       <receiver>_2) - nothing here tells that from an
                       offline probe;
      "missing":       this tracker has no sensor for that scanner at all;
      "contested":     `expected` works, the other trackers' working
                       sensors for the receiver disagree with it, and only
                       Bermuda's names for the probes could settle which is
                       right. Those names can lag behind a rename (Bermuda
                       keeps a probe's first ESPHome name), so no fix is
                       offered. "named" is True when this probe's own name
                       is the receiver's (the names back `expected`), False
                       when it isn't (they back neither, or another probe:
                       "Salon" isn't salon_2's while a probe is "Salon 2").
    also_placed: receivers placed where the loop doesn't read them (a floor
    with no scale): their names count when weighing the probes' names, as
    identity_links_all weighs them. A contested receiver stays contested
    when the loop reads the disagreeing trackers through this one's probe:
    that link follows the same names (see identity_links_all's known limit).
    "unmatched" is True when no tracker has a sensor named after the receiver
    either: the placement's own name is the likelier culprit then. "offline"
    is True when no tracker's sensor for the receiver works, though some
    exist: the probe is likely offline, and nothing on this tracker's side
    would fix it. A tracker none of whose own sensors works (not seen since
    Home Assistant started) gets no "dead" findings: they'd say nothing about
    the receivers.
    A same-scanner match goes by scanner key where both sensors have one, and
    by the scanner's name in the sensor names otherwise."""
    prefix = f"sensor.{tracker}_distance_to_"
    by_id = {}
    for s in sensors or ():
        eid = s.get("entity_id") if isinstance(s, dict) else None
        if isinstance(eid, str) and eid.startswith("sensor.") and "_distance_to_" in eid:
            by_id[eid] = s

    def dead(s):
        return s.get("live", True) is False

    def working(s):
        return not dead(s) and not s.get("disabled_by")

    placed = list(dict.fromkeys(r for r in receivers or () if isinstance(r, str) and r))
    placed_set = set(placed)
    names_placed = placed_set | {r for r in also_placed or () if isinstance(r, str) and r}
    own = {eid[len(prefix):]: s for eid, s in by_id.items() if eid.startswith(prefix)}
    # This tracker's device (and so its _unfiltered twin): not "another tracker".
    own_devices = {s.get("device") for s in own.values() if s.get("device")}
    own_alive = any(working(s) for s in own.values())
    # What identifies each placed receiver's scanner, from every tracker's
    # sensor named after it (and the receiver's own name, for the label).
    keys_live, keys_all, others_live, labels, named, heard = {}, {}, {}, {}, set(), set()
    others_any, others_strong = {}, {}
    current = _current_labels(by_id.values())
    # Which placed receivers each scanner's counted sensors put it at. Its
    # name may make it this one's too, or be frozen (Bermuda kept the board's
    # first one): the votes that count once that name is set aside are the
    # "weak" ones, and they only ever make a finding "contested".
    at = {}
    for o_eid, o in by_id.items():
        o_rx = o_eid.split("_distance_to_", 1)[1]
        if o_rx in names_placed and o.get("scanner") and working(o) \
                and _counts_as_vote(_sensor_label(o), o_rx, current, names_placed):
            at.setdefault(o["scanner"], set()).add(o_rx)
    current_for = {}

    def counts(s, rx):
        if rx not in current_for:
            current_for[rx] = _current_labels(
                [o for o in by_id.values() if not (at.get(o.get("scanner"), set()) - {rx})])
        return _counts_as_vote(_sensor_label(s), rx, current_for[rx], names_placed)

    for eid, s in by_id.items():
        rx = eid.split("_distance_to_", 1)[1]
        if rx not in placed_set:
            continue
        named.add(rx)
        key = s.get("scanner")
        if key:
            keys_all.setdefault(rx, set()).add(key)
        if working(s):
            heard.add(rx)
            # As identity_links_all weighs it: a sensor whose own name says
            # it's another scanner's now says nothing about this receiver.
            if key and not eid.startswith(prefix) and s.get("device") not in own_devices:
                others_any.setdefault(rx, set()).add(key)
                if _counts_as_vote(_sensor_label(s), rx, current, names_placed):
                    others_strong.setdefault(rx, set()).add(key)
                if counts(s, rx):
                    others_live.setdefault(rx, set()).add(key)
        if key and not dead(s):
            keys_live.setdefault(rx, set()).add(key)
        label = _scanner_label(s.get("name"))
        if label:
            labels.setdefault(rx, set()).add(label)

    # Scanners Bermuda doesn't know today: a tracker that is around has a
    # placeholder for them (it makes every tracker's sensors for every
    # scanner it knows at once).
    alive_devices = {o.get("device") for o in by_id.values() if o.get("device") and working(o)}
    gone = {o.get("scanner") for o in by_id.values()
            if o.get("scanner") and dead(o) and o.get("device") in alive_devices}

    def backed(k, rx):
        """Does scanner k go by the receiver's name now? Not by the base name
        ("Salon" for salon_2) while a probe goes by the receiver's own, as
        _counts_as_vote weighs a vote."""
        full = _fold_label(rx)
        return any(_label_names(lab, rx, names_placed) and (lab == full or full not in current)
                   for lab in _current_labels([o for o in by_id.values() if o.get("scanner") == k]))

    def pick(found):
        """The enabled one first, then a working one, then by entity id."""
        off, slug, cand = min(found, key=lambda f: (f[0], dead(f[2]), f[1]))
        return prefix + slug, (str(cand["disabled_by"]) if cand.get("disabled_by") else None)

    out = []
    for rx in placed:
        expected = prefix + rx
        s = by_id.get(expected)
        base = {"receiver": rx, "expected": expected, "unmatched": False, "offline": False,
                "live": False}
        if s is not None:
            if s.get("disabled_by"):
                out.append({**base, "kind": "disabled", "sensor": expected,
                            "disabled_by": str(s["disabled_by"])})
                continue
            right = others_strong.get(rx)
            weak = others_live.get(rx) or set()   # always holds `right`'s
            key = s.get("scanner")
            if key and not dead(s) and (
                    (right and key not in right and key in weak)
                    or (not right and weak and key not in weak)
                    or (not right and not weak and others_any.get(rx)
                        and key not in others_any[rx])):
                # Only the probes' names (which can lag behind a rename, or
                # have followed a move) set the trackers apart: neither
                # silence nor a rename to suggest.
                out.append({**base, "kind": "contested", "sensor": None,
                            "disabled_by": None, "live": True, "named": backed(key, rx)})
            elif key and right and key not in right:
                found = [(bool(c.get("disabled_by")), slug, c) for slug, c in own.items()
                         if slug != rx and c.get("scanner") in right]
                sensor, disabled_by = pick(found) if found else (None, None)
                out.append({**base, "kind": "wrong_scanner", "sensor": sensor,
                            "disabled_by": disabled_by, "live": not dead(s)})
            elif dead(s) and own_alive:
                # Nothing provides what BPS reads: a probe that's offline, or a
                # swapped-out board's leftover (the new board's sensor got a _2
                # name, and Bermuda makes those disabled). Nothing here tells
                # those apart, so a same-name sibling is only offered as "if
                # the board was replaced", and not one the data rules out: one
                # the user disabled, or a scanner that a tracker which is
                # around has only a placeholder for (Bermuda doesn't know it).
                # Named as this scanner is (or was), not as whatever other
                # scanner another tracker's sensor for the receiver is.
                rx_labels = {_norm_name(rx), _scanner_label(s.get("name"))} | {
                    _scanner_label(o.get("name")) for o in by_id.values()
                    if key and o.get("scanner") == key}
                rx_labels.discard(None)
                found = [(bool(c.get("disabled_by")), slug, c) for slug, c in own.items()
                         if slug not in placed_set and not dead(c)
                         and str(c.get("disabled_by") or "") != "user"
                         and not (c.get("scanner") and c.get("scanner") in gone)
                         and _scanner_label(c.get("name")) in rx_labels
                         and not (key and c.get("scanner") == key)]
                sensor, disabled_by = pick(found) if found else (expected, None)
                out.append({**base, "kind": "dead", "sensor": sensor, "disabled_by": disabled_by,
                            "offline": rx not in heard})
            continue
        rx_keys = keys_live.get(rx) or keys_all.get(rx, set())
        rx_labels = labels.get(rx, set()) | {_norm_name(rx)}
        found = []
        for slug, cand in own.items():
            if slug in placed_set:
                continue   # named after another placed receiver: that one's
            key = cand.get("scanner")
            same = key in rx_keys if (key and rx_keys) else \
                _scanner_label(cand.get("name")) in rx_labels
            if same:
                found.append((bool(cand.get("disabled_by")), slug, cand))
        if found:
            sensor, disabled_by = pick(found)
            out.append({**base, "kind": "renamed", "sensor": sensor, "disabled_by": disabled_by})
        else:
            out.append({**base, "kind": "missing", "sensor": None, "disabled_by": None,
                        "unmatched": rx not in named,
                        "offline": rx not in heard and any(
                            dead(c) for eid, c in by_id.items()
                            if eid.split("_distance_to_", 1)[1] == rx)})
    return out


def identity_links(tracker, receivers, sensors):
    """{placed receiver: sensor entity id} for the receivers whose distance to
    `tracker` BPS should read from a sensor other than
    sensor.<tracker>_distance_to_<receiver>: see identity_links_all."""
    return identity_links_all(receivers, sensors).get(tracker, {})


def _fold_label(name):
    """A scanner name (or a receiver slug) folded for comparing the two: as
    _norm_name, with accents dropped the way Home Assistant's slugify drops
    them ("Entrée" and entree match). None when something non-ASCII is left
    (slugify transliterates those its own way, so pass its slug when there is
    one, as bermuda_distance_entries does): such a name settles nothing."""
    text = unicodedata.normalize("NFKD", str(name or ""))
    out = _norm_name("".join(ch for ch in text if not unicodedata.combining(ch)))
    return out if out and out.isascii() else None


def _sensor_label(s):
    """A distance sensor's scanner name, folded: from Home Assistant's slug of
    it when the caller has one ("label_slug"), else from its name."""
    return _fold_label(s.get("label_slug") or _scanner_text(s.get("name")))


def _label_names(label, rx, placed=()):
    """Whether a sensor's scanner name `label` (_fold_label'd) is receiver
    slug `rx`'s: True, False, or None when either can't be compared. A second
    scanner given a name already taken gets _2 in its entity ids, so "Salon"
    names salon_2 too, unless salon is itself placed (`placed`): the name is
    that receiver's then."""
    if label is None:
        return None
    full = _fold_label(rx)
    if full is None:
        return None
    if label == full:
        return True
    head, _sep, tail = rx.rpartition("_")
    if head and tail.isdigit() and label == _fold_label(head):
        return head not in placed
    return False


def _current_labels(sensors):
    """The names scanners go by now, folded: each scanner's from the sensors
    Bermuda provides (a reload gives those its current name), or, for one it
    provides none of (offline), from its leftovers. A leftover of a tracker
    Bermuda no longer tracks keeps the name the scanner had back then."""
    provided, leftover = {}, {}
    for s in sensors:
        label = _sensor_label(s)
        if label is None:
            continue
        working = s.get("live", True) is not False and not s.get("disabled_by")
        key = s.get("scanner") or ("", s.get("entity_id"))
        (provided if working else leftover).setdefault(key, set()).add(label)
    out = set()
    for key, labels in leftover.items():
        if key not in provided:
            out |= labels
    for labels in provided.values():
        out |= labels
    return out


def _counts_as_vote(label, rx, current, placed):
    """A sensor named after receiver rx says which scanner rx is, unless its
    own name says it is another scanner's now while some scanner is called rx
    (that sensor kept rx's name from a probe since renamed), or it names rx
    only through the base name ("Salon" for salon_2) while a scanner goes by
    rx's own."""
    full = _fold_label(rx)
    names = _label_names(label, rx, placed)
    if names and label != full and full in current:
        return False   # "Salon" for salon_2, while a scanner is called "Salon 2"
    called = any(_label_names(lab, rx, placed) for lab in current)
    return not (called and names is False)


def identity_link_kind(rx, sensor, sensors=()):
    """How receiver rx's link to the sensor with entity id `sensor` came
    about, for what BPS says about it. Home Assistant gives an entity id
    _2, _3, ... when the plain one is taken, so when `sensor` is rx_<n>
    (n >= 2) and the tracker's sensor named rx exists (in `sensors`, as
    receiver_links takes them):
      "new_tracker": that one is another Bermuda device's: the tracker was
                     added again under the same name, the probe is the same;
      "new_board":   it is the same device's, for another scanner: a newer
                     board took over the probe's name.
    "other_name" otherwise: the tracker's sensor kept the probe's old name,
    or the receiver is placed under one, and nothing says which (a sensor's
    scanner name is Bermuda's, which needn't follow Home Assistant's)."""
    if not (isinstance(sensor, str) and "_distance_to_" in sensor):
        return "other_name"
    head_id, slug = sensor.split("_distance_to_", 1)
    head, _sep, tail = slug.rpartition("_")
    if not (head == rx and tail.isdigit() and int(tail) >= 2):
        return "other_name"
    devices = {s.get("entity_id"): s.get("device") for s in sensors or () if isinstance(s, dict)}
    named = f"{head_id}_distance_to_{rx}"
    if named not in devices:
        return "other_name"
    mine, theirs = devices.get(sensor), devices[named]
    return "new_tracker" if mine and theirs and mine != theirs else "new_board"


def identity_links_all(receivers, sensors, also_placed=()):
    """{tracker: {placed receiver: sensor entity id}}: for each tracker, the
    receivers whose distance BPS should read from a sensor other than
    sensor.<tracker>_distance_to_<receiver>, because that one is missing or
    belongs to another probe, while the tracker's sensor for the receiver's
    own probe goes by another name (the probe was renamed, or its board
    replaced, after Bermuda made it). `sensors` as for receiver_links, with
    "label_slug" (Home Assistant's slug of the scanner's name) when known;
    `also_placed`: receivers placed where the loop doesn't read them (a floor
    with no scale), never taken as another receiver's sensor. Trackers with
    nothing to relink are left out.

    Only where the evidence is unambiguous, since a wrong link puts another
    probe's distance at the receiver, worse than none:
    - the receiver's probe is the ONE scanner key that other trackers' working
      sensors named after the receiver carry (the tracker's own device, and so
      its _unfiltered twin, doesn't vote). Bermuda names the sensors it
      provides after its current name for the scanner, so when some scanner
      is called like the receiver now (_current_labels), a vote from a sensor
      whose name says its scanner is called something else doesn't count:
      that sensor kept the receiver's name from a probe since renamed.
      Bermuda's name for a scanner needn't be the one Home Assistant shows:
      the real registry has probes whose every sensor still says the first
      ESPHome name while the newer ones are named after the device. Where a
      board's frozen name is the receiver's while another board took the
      receiver's place, these names pick the wrong one: a known limit, as
      nothing in the registry says which tracker is newer. The rules below
      hold back wherever the names and the trackers disagree otherwise;
    - the tracker's sensor named after the receiver is missing, or carries
      another scanner key (one with no key can't be judged: left alone), and
      it doesn't still say its scanner is the receiver's while another live
      probe than the voted one goes by that name (two scanners with one name:
      which is placed there is anyone's guess; a dead or disabled old board's
      leftover, its probe gone or renamed, doesn't count). A
      working one whose name says its probe is called something else now is
      only relinked on a vote whose name is the receiver's (both renamed:
      anyone's guess again), unless that name is another placed receiver's. Where its name can't be compared, it is left
      alone too if other trackers know its probe, working or not, under a
      name of their own, unless the one sensor for the probe carries its
      very name and no other live probe does (a replaced board);
    - exactly one of the tracker's own sensors carries that key, enabled and
      provided right now, and it isn't named after another placed receiver;
    - the tracker's sensors are one Bermuda device's (two devices with one
      name share a slug: never mix their distances), counting only devices
      Bermuda still provides sensors for (a replaced tracker's leftovers are
      no one's reading, and its sensor named after the receiver counts as
      missing);
    - no other receiver claims the same sensor.
    Everything else (disabled sensors, offline probes, a receiver no other
    tracker agrees on) stays as receiver_links reports it."""
    def working(s):
        return s.get("live", True) is not False and not s.get("disabled_by")

    placed = list(dict.fromkeys(r for r in receivers or () if isinstance(r, str) and r))
    if not placed:
        return {}
    placed_set = set(placed) | {r for r in also_placed or () if isinstance(r, str) and r}
    by_tracker, votes, labels, elsewhere, kept = {}, {}, {}, {}, []
    heard_labels = {}   # {scanner key: its names, folded and raw, from working sensors}
    for s in sensors or ():
        eid = s.get("entity_id") if isinstance(s, dict) else None
        if not (isinstance(eid, str) and eid.startswith("sensor.") and "_distance_to_" in eid):
            continue
        kept.append(s)
        tracker, slug = eid[len("sensor."):].split("_distance_to_", 1)
        by_tracker.setdefault(tracker, {})[slug] = s
        label = _sensor_label(s)
        labels[eid] = label
        key = s.get("scanner")
        if not key:
            continue
        if working(s):
            heard_labels.setdefault(key, set()).update(
                x for x in (label, _scanner_label(s.get("name"))) if x)
        if slug in placed_set:
            if working(s):
                votes.setdefault(slug, []).append((tracker, s.get("device"), key, label))
        else:
            # Which devices know this probe under a name no receiver has.
            elsewhere.setdefault(key, set()).add(s.get("device"))
    current = _current_labels(kept)
    placed_names = {_fold_label(r) for r in placed_set} - {None}
    # {receiver: {scanner key: [(tracker, device, its name names rx, its
    # name)]}}, from the votes that count.
    agg = {}
    for rx, found in votes.items():
        for tracker, device, key, label in found:
            if _counts_as_vote(label, rx, current, placed_set):
                agg.setdefault(rx, {}).setdefault(key, []).append(
                    (tracker, device, _label_names(label, rx, placed_set), label))

    out = {}
    for tracker, own in by_tracker.items():
        own_devices = {s.get("device") for s in own.values() if s.get("device")}
        live_devices = {s.get("device") for s in own.values() if s.get("device") and working(s)}
        if len(live_devices) > 1:
            continue
        own_by_key = {}
        for slug, c in own.items():
            if c.get("scanner") and working(c):
                own_by_key.setdefault(c["scanner"], []).append(slug)
        found = {}
        for rx in placed:
            keys, voter_labels = {}, {}
            for k, voters in agg.get(rx, {}).items():
                found_names = [n for t, d, n, _l in voters if t != tracker and d not in own_devices]
                if found_names:
                    keys[k] = any(found_names)
                    voter_labels[k] = {lab for t, d, _n, lab in voters
                                       if t != tracker and d not in own_devices}
            if len(keys) != 1:
                continue
            key, named = next(iter(keys.items()))
            cands = [slug for slug in own_by_key.get(key, ())
                     if slug != rx and slug not in placed_set]
            mine = own.get(rx)
            if mine is not None and live_devices and mine.get("device") \
                    and mine.get("device") not in live_devices:
                mine = None   # a replaced tracker's leftover: nothing reads it
            if mine is not None:
                if not mine.get("scanner") or mine.get("scanner") == key:
                    continue
                says = _label_names(labels.get(f"sensor.{tracker}_distance_to_{rx}"), rx,
                                    placed_set)
                mine_label = labels.get(f"sensor.{tracker}_distance_to_{rx}")
                if says and {k for k, labs in heard_labels.items() if mine_label in labs} - {key}:
                    # Another live probe than the voted one goes by the
                    # receiver's name (this sensor's own, if it works): two
                    # with one name, anyone's guess. A dead or disabled old
                    # board's sensor, its probe gone or renamed, doesn't count.
                    continue
                if says is False and working(mine) and not named and (
                        mine_label not in placed_names or voter_labels[key] & placed_names):
                    continue   # both say their probe goes by another name now
                if says is None and elsewhere.get(mine["scanner"], set()) - own_devices:
                    # Unless it's a dead board's and the one sensor for the
                    # probe carries its very name: a board replaced under a
                    # name that can't be compared (no slug for it).
                    lab = _scanner_label(mine.get("name"))
                    if not (len(cands) == 1 and lab
                            and lab == _scanner_label(own[cands[0]].get("name"))
                            and not {k for k, labs in heard_labels.items() if lab in labs}
                            - {key}):
                        continue
            if len(cands) == 1:
                found[rx] = f"sensor.{tracker}_distance_to_{cands[0]}"
        claimed = {}
        for rx, eid in found.items():
            claimed.setdefault(eid, []).append(rx)
        found = {rx: eid for rx, eid in found.items() if len(claimed[eid]) == 1}
        if found:
            out[tracker] = found
    return out


def stop_from_reads(read_a, read_b, max_move_m=STOP_MAX_MOVE_M):
    """(truth_mm, moved_m, valid) from the robot's position at both ends of a
    stop, in its own millimetres. A robot that moved more than max_move_m in
    between was not parked, and its stop says nothing about one place."""
    moved = math.hypot(read_b[0] - read_a[0], read_b[1] - read_a[1]) / 1000.0
    truth = ((read_a[0] + read_b[0]) / 2.0, (read_a[1] + read_b[1]) / 2.0)
    return truth, moved, moved <= max_move_m


# --------------------------------------------------------------------------- #
# Robot survey: the robot drives itself to planned spots (go-to)
# --------------------------------------------------------------------------- #
# The driver below is the only code that commands the vacuum (go-to, stop,
# return to base), and nothing else. It never sends vacuum.start, which with
# no job running starts a full clean.
SURVEY_SPACING_M = 1.5
SURVEY_EDGE_MARGIN_M = 0.75    # from a zone's edges: walls, doorways, the next room
SURVEY_BOX_MARGIN_MM = 300     # inside the robot's own box for the room
SURVEY_PER_ROOM = 2
# A planned spot this far from every earlier run's stop counts as new: in
# the 2026-12 robot runs, a spot's readings largely repeated from visit to
# visit (stops within about a metre shared half their error), so a spot
# that close tells BPS little that it doesn't already know.
SURVEY_NEW_SPOT_M = 1.0
# How much searching one plan gets, shared by the rooms whose spread from
# their deepest new spot came up short of spots or of new ones (_best_spots):
# candidates x spots per first pick tried, and one unit a distance in the
# search over sets. At most about a second of Python on a desktop, a few on
# a Raspberry Pi; it runs in the executor. A plan with earlier stops and
# rooms the places switched off narrow gets twice that (plan_targets).
SURVEY_PLAN_BUDGET = 3_000_000
SURVEY_DWELL_S = 90.0          # STOP_SETTLE_S of it settles, the rest counts
# The night no run starts in (preflight), unless allowed: from 22:00 to 07:00.
NIGHT_START_H, NIGHT_END_H = 22, 7
SURVEY_MIN_BATTERY = 60
SURVEY_HOME_BATTERY = 35
# How long a run may go on before the robot is sent home, from how many spots
# it has (survey_time_limit). A spot takes its dwell plus about 45-95 s
# (travel, two position reads, settling): on my first four runs, 55 s typical
# and 141 s at worst.
SURVEY_STOP_OVERHEAD_S = 90.0   # per spot, on top of its dwell: the estimate
SURVEY_STOP_ALLOW_S = 120.0     # per spot, on top of its dwell: the limit
SURVEY_LIMIT_SLACK_MIN = 15.0   # and a few map reads that fail and are tried again
SURVEY_LIMIT_CAP_MIN = 360.0    # never longer, however many spots
SURVEY_READ_GAP_S = 20.0       # each position read is a cloud map fetch
# Roborock's map fetch fails now and then ("Something went wrong creating the
# map"), sometimes for minutes on end: a failed read is tried again, further
# apart each time (the last wait repeats), for up to SURVEY_READ_BUDGET_S.
SURVEY_READ_BUDGET_S = 360.0
SURVEY_READ_RETRY_S = (20.0, 30.0, 45.0, 60.0)
SURVEY_POLL_S = 3.0
SURVEY_DEPART_S = 75.0
SURVEY_ARRIVE_HOLD_S = 10.0    # mid-job the robot can show idle for ~6 s
SURVEY_MIN_FIXES = 3           # fixes BPS must publish during a stop: is the tag heard?
SURVEY_FRAME_TOL_M = 0.3       # the robot's map moved: register again
SURVEY_HOME_BLIND_S = 60.0     # sent home, status unreadable this long after: stop waiting


def survey_estimate_minutes(spots, dwell):
    """About how long a run of `spots` spots at `dwell` s each takes."""
    return max(0, int(spots)) * (float(dwell) + SURVEY_STOP_OVERHEAD_S) / 60.0


def survey_time_limit(spots, dwell, cap=SURVEY_LIMIT_CAP_MIN):
    """Minutes a run may go on before the robot is sent home: every spot its
    dwell plus SURVEY_STOP_ALLOW_S, and SURVEY_LIMIT_SLACK_MIN for map reads
    that fail and are tried again, rounded up, at most SURVEY_LIMIT_CAP_MIN.
    It used to be 90 minutes whatever the plan: a 43-spot run at 120 s needs
    about two hours, and was sent home after 33. The limit is checked before
    each spot, so the spot under way always finishes. cap=None: uncapped."""
    minutes = max(0, int(spots)) * (float(dwell) + SURVEY_STOP_ALLOW_S) / 60.0 \
        + SURVEY_LIMIT_SLACK_MIN
    minutes = float(math.ceil(minutes))
    return minutes if cap is None else min(float(cap), minutes)


# Values of the Roborock status sensor (python-roborock RoborockStateCode).
# The vacuum entity can't be used: it reads "cleaning" during a go-to.
ROBOT_DOCKED = {"charging", "charging_complete"}
ROBOT_DOCK_BUSY = {"emptying_the_bin", "washing_the_mop", "going_to_wash_the_mop",
                   "air_drying_stopping", "attaching_the_mop", "detaching_the_mop",
                   "updating", "back_to_dock_washing_duster",
                   # On its dock: a Qrevo re-seating on its contacts reads
                   # charging -> docking -> charging for 30-70 s.
                   "docking"}
ROBOT_TRAVEL = {"going_to_target", "starting"}
ROBOT_STOPPED = {"idle", "charger_disconnected"}
# "paused" is deliberately in no set: the survey never pauses the robot, so a
# pause is a person (button, app) or the robot after a short error. Either
# way it's not ours to drive on from - _classify makes it a takeover.
# "unknown" is deliberately NOT a fault: it is how Home Assistant shows a
# sensor with no value yet (a restart, a reconnect), not something the robot
# said. As a fault it ended the survey sending nothing, stranding the robot
# mid-house; _classify makes it an outage like "unavailable" instead.
ROBOT_FAULT = {"error", "charging_problem", "device_offline", "locked", "shutting_down"}


class SurveyAbort(Exception):
    """Ends a survey. kind "fault" (the robot reports a problem: a person has
    to look) and "takeover" (someone else is driving it) send nothing more;
    "stopped" sends the robot home."""

    def __init__(self, kind, message, status=None):
        super().__init__(message)
        self.kind = kind
        self.status = status          # the robot's status that ended it, when one did


class PositionUnread(Exception):
    """A position read that failed every time it was tried, for the whole of
    SURVEY_READ_BUDGET_S. Costs the spot it happened at, not the survey."""


def robot_dock_problem(status, status_entity):
    """Preflight's words for a robot that can't start from its dock (its
    status read as `status`), or None when it's on it."""
    if status is None:
        return (f"{status_entity} doesn't exist: is this a Roborock on Home Assistant's own "
                "Roborock integration?")
    if status not in ROBOT_DOCKED:
        return f"the robot must start on its dock, charging (it's '{status}')"
    return None


def registration_fingerprint(reg):
    """Identifies a registration, so a plan can't be driven with another."""
    return hashlib.sha1(json.dumps([reg.get("floor"), reg.get("a"), reg.get("b"),
                                    reg.get("flip")]).encode("utf-8")).hexdigest()[:12]


def robot_mm_for_px(reg, px):
    """Floor-plan pixels -> robot millimetres: apply_registration backwards."""
    a = complex(reg["a"][0], reg["a"][1])
    b = complex(reg["b"][0], reg["b"][1])
    z = (complex(px[0], px[1]) - b) / a
    return (z.real, -z.imag) if reg["flip"] else (z.real, z.imag)


def _slug(name):
    return "".join(ch if ch.isalnum() else "-" for ch in str(name).lower()).strip("-") or "room"


def plan_targets(reg, floor_info, rooms, spacing_m=SURVEY_SPACING_M, per_room=SURVEY_PER_ROOM,
                 edge_margin_m=SURVEY_EDGE_MARGIN_M, box_margin_mm=SURVEY_BOX_MARGIN_MM,
                 step_m=0.25, visited_px=(), avoid_px=()):
    """Pick go-to targets, room by room.

    For each room the registration matched, a candidate is a point inside the
    BPS zone, at least edge_margin_m from its edges (walls, doorways, the room
    next door), that also falls inside the robot's own box for that room. The
    deepest one comes first, then the one farthest from those already chosen,
    while it is at least spacing_m away. Room boxes and zones know nothing
    about furniture: the plan is a proposal for a person to look at, and a
    stop's truth is always where the robot actually stopped.

    visited_px: where the robot stopped on earlier runs (floor-plan pixels).
    A spot is new when it is at least SURVEY_NEW_SPOT_M from every one of
    them. A room starts from its deepest new spot, then takes the one
    farthest from the earlier stops and the spots already chosen, new ones
    first (the spacing_m between this plan's spots holds as ever). When that
    leaves it short of spots, or with spots that aren't new, it searches for
    better ones (_best_spots, out of one SURVEY_PLAN_BUDGET for the plan, and
    one more for what rooms avoid_px narrows get without earlier stops):
    never fewer spots than it gets without earlier stops, then as many new
    ones as it can find, and the spots that still aren't new as far from the
    earlier stops as the spacing lets.
    Readings at one spot repeat from run to run, so new spots are what adds
    evidence; with none given, the plan is the same spots every time, which
    is what a before-and-after comparison wants.

    Returns (targets, skipped). Targets carry a label per room (zone-1,
    zone-2), near_m, how far the spot is from the nearest earlier stop (m,
    rounded down; None with none given), new (near_m None or at least
    SURVEY_NEW_SPOT_M) and cut (its room's search ran out of budget: that
    room may have had more new spots); with earlier stops, zone-1 can be
    somewhere else than last time.

    avoid_px: places to keep a metre clear of (the ones the user switched
    off): a room plans from its candidates at least SURVEY_NEW_SPOT_M from
    every one of them, as if the others weren't there. One whose spots
    without them would have had one that near is narrowed, and searches for
    as many spots as it can fit; any other gets the spots it gets without
    them. Only a room with no such candidate plans from all of its own, and its targets nearer than
    SURVEY_NEW_SPOT_M to one carry off_near (never new). With avoid_px
    given, every target carries off_near. They count for nothing else:
    near_m and new go by the earlier stops alone.
    """
    scale = floor_info["scale"]
    zones = {z["name"]: z for z in floor_info.get("zones") or [] if not z.get("no_go")}
    boxes = {r["name"]: r["box"] for r in robot_rooms(rooms)}
    visited = [(float(p[0]), float(p[1])) for p in visited_px]
    avoid = [(float(p[0]), float(p[1])) for p in avoid_px]

    def too_near(pt):
        return any(math.hypot(pt[0] - v[0], pt[1] - v[1]) / scale < SURVEY_NEW_SPOT_M for v in avoid)
    targets, skipped, planned = [], [], []
    for pair in reg.get("pairs", []):
        if "room" not in pair:
            continue  # a pin, not a room
        name = pair["name"]
        zone, box = zones.get(name), boxes.get(pair["room"])
        if zone is None or box is None:
            skipped.append((name, "the zone or the robot's room is gone; register again"))
            continue
        poly = zone_points(zone)
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        step = step_m * scale
        m = box_margin_mm
        cands = []
        x = min(xs) + step / 2
        while x < max(xs):
            y = min(ys) + step / 2
            while y < max(ys):
                pt = (x, y)
                if _point_in_polygon(pt, poly):
                    edge = _poly_edge_distance(pt, poly) / scale
                    if edge >= edge_margin_m:
                        mm = robot_mm_for_px(reg, pt)
                        if box[0] + m <= mm[0] <= box[2] - m and box[1] + m <= mm[1] <= box[3] - m:
                            cands.append((edge, pt, mm))
                y += step
            x += step
        if not cands:
            skipped.append((name, f"no spot {edge_margin_m:g} m from its edges inside the "
                                  "robot's room: mark it by hand"))
            continue
        cands.sort(key=lambda c: (-c[0], c[1]))
        # A metre clear of the places switched off, when the room has room.
        clear = [c for c in cands if not too_near(c[1])] if avoid else cands
        # Narrowed: a spot of its own spread is too near one, so it searches
        # for as many spots as fit. Otherwise those spots stand (taking out
        # candidates it never picks changes nothing in a spread).
        narrowed = bool(clear) and len(clear) < len(cands) and any(
            too_near(cands[i][1]) for i in
            _spread_spots(cands, [math.inf] * len(cands), [True] * len(cands), scale, spacing_m, per_room, 0))
        cands = clear or cands
        # Per candidate, in pixels: to the nearest earlier stop, and whether
        # that makes it new.
        near = [min((math.hypot(c[1][0] - v[0], c[1][1] - v[1]) for v in visited),
                    default=math.inf) for c in cands]
        fresh = [d / scale >= SURVEY_NEW_SPOT_M for d in near]
        # The first pick: the deepest new spot, else the one farthest from
        # the earlier stops (the deepest of those that tie).
        order = [i for i in range(len(cands)) if fresh[i]] + sorted(
            (i for i in range(len(cands)) if not fresh[i]), key=lambda i: -near[i])
        chosen = _spread_spots(cands, near, fresh, scale, spacing_m, per_room, order[0])
        planned.append([name, pair["room"], cands, near, fresh, order, chosen, False, narrowed])
    # Rooms short of spots or of new ones look for better ones, sharing one
    # budget (what a room doesn't spend goes to the rooms after it).
    cap = max(per_room, 1)
    # A room the places narrow searches for as many spots as it fits. With
    # earlier stops, what it gets without them comes first, worked out as a
    # plan without them would (its own budget): the least it may end with.
    least = {}
    if visited:
        alone = []
        for r in planned:
            if r[8]:
                n = len(r[2])
                inf, every = [math.inf] * n, [True] * n
                first = _spread_spots(r[2], inf, every, scale, spacing_m, per_room, 0)
                if len(first) < cap:        # else its plain spread, as _best_spots counts
                    alone.append((r, inf, every, first))
        budget = [SURVEY_PLAN_BUDGET]
        for k, (r, inf, every, first) in enumerate(alone):
            share = [max(budget[0], 0) // (len(alone) - k)]
            budget[0] -= share[0]
            least[id(r)] = _best_spots(r[2], inf, every, scale, spacing_m, per_room,
                                       list(range(len(r[2]))), first, share)[0]
            budget[0] += share[0]
    hunt = [r for r in planned if (visited or r[8]) and not (len(r[6]) >= cap and all(r[4][i] for i in r[6]))]
    budget = [SURVEY_PLAN_BUDGET]
    for k, r in enumerate(hunt):
        share = [max(budget[0], 0) // (len(hunt) - k)]
        budget[0] -= share[0]
        r[6], r[7] = _best_spots(r[2], r[3], r[4], scale, spacing_m, per_room, r[5], r[6], share,
                                 least=least.get(id(r)))
        budget[0] += share[0]           # what it left, or less what it overran
    for name, room, cands, near, fresh, _order, chosen, cut, _narrowed in planned:
        for n, i in enumerate(chosen, 1):
            edge, pt, mm = cands[i]
            off = bool(avoid) and too_near(pt)
            target = {"label": f"{_slug(name)}-{n}", "zone": name, "room": room,
                      "px": [round(pt[0], 1), round(pt[1], 1)],
                      "mm": [int(round(mm[0])), int(round(mm[1]))],
                      "edge_m": round(edge, 2),
                      # Rounded down, so a spot short of the metre never reads 1.00.
                      "near_m": math.floor(near[i] / scale * 100) / 100 if visited else None,
                      "new": fresh[i] and not off, "cut": cut}
            if avoid:
                target["off_near"] = off
            targets.append(target)
    return targets, skipped


def _best_spots(cands, near, fresh, scale, spacing_m, per_room, order, chosen, budget, least=None):
    """A room whose spread from its deepest new spot came up short of spots or
    of new ones. Keep the plan that has, in this order of importance: at
    least as many spots as the room gets without earlier stops (least, when
    given: the spots it gets then; else the spread from its deepest
    candidate), the most new spots, the most spots, and the farthest from the
    earlier stops. Tried, out of budget (a one-item list, spent in place):
    every other first pick with up to half of it (ties: the earlier one),
    least, then a search over sets of spots (_more_new_spots). Last, every
    spot that still isn't new moves to the candidate farthest from the
    earlier stops that keeps the spacing.
    Returns (spots, cut): cut when the search ran out of budget before it had
    weighed every set and more new spots could fit than it found (_cells)."""
    n = len(cands)
    cap = max(per_room, 1)
    standard = _spread_spots(cands, [math.inf] * n, [True] * n, scale, spacing_m, per_room, 0)
    budget[0] -= n * cap
    want = max(len(standard), len(least or ()))
    fits = min(cap, _cells(cands, range(n), scale, spacing_m))

    def score(spots):
        return (len(spots) >= want, sum(1 for i in spots if fresh[i]), len(spots),
                min(near[i] for i in spots))

    def unbeatable(spots):
        # Every spot new, and no room for another: nothing left to gain.
        return len(spots) >= max(want, fits) and all(fresh[i] for i in spots)

    best, top = chosen, score(chosen)
    starts = budget[0] // 2
    for first in order[1:]:
        if unbeatable(best) or starts < n * cap:
            break
        starts -= n * cap
        budget[0] -= n * cap
        alt = _spread_spots(cands, near, fresh, scale, spacing_m, per_room, first)
        got = score(alt)
        if got > top:
            best, top = alt, got
    if score(standard) > top:
        best, top = standard, score(standard)
    if least and score(least) > top:
        best, top = least, score(least)
    cut = False
    if not unbeatable(best):
        more, cut = _more_new_spots(cands, near, fresh, scale, spacing_m, cap, want, top[1:], budget)
        if more is not None:
            best = more
    best = list(best)
    moved = True
    while moved:
        moved = False
        for k, i in enumerate(best):
            if fresh[i]:
                continue
            others = [cands[j][1] for j in best if j != i]
            pick = i
            for c in range(n):
                if near[c] > near[pick] and c not in best and all(
                        not math.hypot(cands[c][1][0] - o[0], cands[c][1][1] - o[1]) / scale < spacing_m
                        for o in others):
                    pick = c
            if pick != i:
                best[k] = pick
                moved = True
    # Cut only if more new spots could fit than it found.
    if cut:
        cut = sum(1 for i in best if fresh[i]) < min(
            cap, _cells(cands, [i for i in range(n) if fresh[i]], scale, spacing_m))
    return best, cut


def _cells(cands, idx, scale, spacing_m):
    """At most how many of these candidates fit spacing_m apart: two in one
    square of side spacing/sqrt(2) are closer than that (a hair smaller, so
    rounding never lets two share one)."""
    idx = list(idx)
    side = spacing_m * scale / math.sqrt(2) * (1 - 1e-9)
    if not side > 0:
        return len(idx)
    try:
        return len({(math.floor(cands[i][1][0] / side), math.floor(cands[i][1][1] / side)) for i in idx})
    except (OverflowError, ValueError):     # a spacing too small for a cell index
        return len(idx)


def _more_new_spots(cands, near, fresh, scale, spacing_m, cap, want, beat, budget):
    """Depth first over sets of want to cap spots, each spacing_m from the
    others, the new candidates first: the set that beats beat = (new spots,
    spots, nearest earlier stop) on those, in that order, by the most it can,
    out of budget (a one-item list, spent in place, one unit a distance);
    None when it finds none. A branch that can't beat the best so far is cut
    (what still fits is bounded by _cells, and the nearest earlier stop only
    gets nearer as spots join), so in a small room this weighs every set
    there is. Returns (spots, deepest first, or None; cut), cut when the
    budget ran out with sets still to weigh."""
    n = len(cands)
    line = [i for i in range(n) if fresh[i]] + sorted(
        (i for i in range(n) if not fresh[i]), key=lambda i: -near[i])
    found = [None, tuple(beat)]
    picked = []

    def apart(a, b):
        return not math.hypot(cands[a][1][0] - cands[b][1][0],
                              cands[a][1][1] - cands[b][1][1]) / scale < spacing_m

    def worth(new, closest, rest):
        # Score the set picked so far; whether a branch from it can do better.
        budget[0] -= 2 * len(rest) + 1
        if len(picked) >= want and (new, len(picked), closest) > found[1]:
            found[:] = [list(picked), (new, len(picked), closest)]
        room = cap - len(picked)
        if not room or len(picked) + len(rest) < want:
            return False
        fit = min(room, _cells(cands, rest, scale, spacing_m))
        if len(picked) + fit < want:
            return False                         # it can never reach want spots
        bound = (new + min(fit, _cells(cands, [i for i in rest if fresh[i]], scale, spacing_m)),
                 len(picked) + fit, closest)
        return bound > found[1]

    # An explicit stack (frames: rest, next index, new, closest), not
    # recursion: the CLI takes any number of spots per room.
    stack = [[line, 0, 0, math.inf]] if worth(0, math.inf, line) else []
    cut = False
    while stack:
        frame = stack[-1]
        rest, k, new, closest = frame
        if k >= len(rest) or budget[0] <= 0:
            cut = cut or k < len(rest)
            stack.pop()
            if stack:
                picked.pop()
            continue
        frame[1] = k + 1
        i = rest[k]
        budget[0] -= len(rest) - k                   # its distance to each one after it
        nxt = [j for j in rest[k + 1:] if apart(i, j)]
        picked.append(i)
        if worth(new + fresh[i], min(closest, near[i]), nxt):
            stack.append([nxt, 0, new + fresh[i], min(closest, near[i])])
        else:
            picked.pop()
    return (None if found[0] is None else sorted(found[0])), cut


def _spread_spots(cands, near, fresh, scale, spacing_m, per_room, first):
    """One room's spots: first, then over and over the candidate farthest from
    the earlier stops (near, px) and the spots already chosen, among the new
    ones (fresh) while any is left, while it is at least spacing_m from every
    chosen spot. Returns candidate indexes. With no earlier stops (near all
    inf) and first 0 these are the spots plan_targets always picked."""
    own = [math.inf] * len(cands)
    gap = list(near)
    chosen, taken = [], set()
    best = first
    while True:
        chosen.append(best)
        taken.add(best)
        if len(chosen) >= per_room:
            break
        bx, by = cands[best][1]
        for i, c in enumerate(cands):
            d = math.hypot(c[1][0] - bx, c[1][1] - by)
            if d < own[i]:
                own[i] = d
                gap[i] = min(gap[i], d)
        # Metres, as ever: comparing pixels rounds differently at exactly
        # the spacing. "Not closer than", as 2.6.1 stopped (a NaN spacing
        # never stops it).
        pool = [i for i in range(len(cands)) if not own[i] / scale < spacing_m]
        if not pool:
            break
        # New ones first, then any other, before one already chosen (a
        # spacing of 0 or less keeps those in the pool; with every candidate
        # chosen it repeats one, as 2.6.1 did).
        best = max([i for i in pool if fresh[i] and i not in taken]
                   or [i for i in pool if i not in taken] or pool, key=lambda i: gap[i])
    return chosen


def order_targets(targets, start_mm):
    """A short tour from start_mm and back: nearest neighbour, then 2-opt.
    Straight lines in robot millimetres - the robot plans its own way."""
    def d(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1])
    rest, route, cur = list(targets), [], start_mm
    while rest:
        nxt = min(rest, key=lambda t: (d(cur, t["mm"]), t["label"]))
        route.append(nxt)
        rest.remove(nxt)
        cur = nxt["mm"]
    n = len(route)
    improved = True
    while improved:
        improved = False
        pts = [start_mm] + [t["mm"] for t in route] + [start_mm]
        for i in range(1, n):
            for j in range(i + 1, n + 1):
                if d(pts[i - 1], pts[j]) + d(pts[i], pts[j + 1]) < \
                        d(pts[i - 1], pts[i]) + d(pts[j], pts[j + 1]) - 1e-6:
                    route[i - 1:j] = reversed(route[i - 1:j])
                    improved = True
                    break
            if improved:
                break
    return route


def plan_svg(floor_info, targets, dock_px=None, earlier_px=()):
    """A picture of the plan in floor-plan pixels, to look at before driving:
    zones, receivers, earlier runs' stops (small grey dots), the dock, and the
    numbered spots in driving order."""
    earlier = [tuple(p) for p in earlier_px]
    pts = [p for z in floor_info.get("zones") or [] for p in z.get("cords") or []]
    pts += [(r["x"], r["y"]) for r in (floor_info.get("receivers") or {}).values()]
    pts += [tuple(t["px"]) for t in targets] + ([tuple(dock_px)] if dock_px else []) + earlier
    if not pts:
        return "<svg xmlns='http://www.w3.org/2000/svg'/>"
    pad = 40
    x0, y0 = min(p[0] for p in pts) - pad, min(p[1] for p in pts) - pad
    w, h = max(p[0] for p in pts) + pad - x0, max(p[1] for p in pts) + pad - y0
    r = max(6.0, (floor_info.get("scale") or 40) * 0.25)
    out = [f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='{x0:.0f} {y0:.0f} {w:.0f} {h:.0f}' "
           "width='100%' style='background:#fff;font-family:sans-serif'>"]
    for z in floor_info.get("zones") or []:
        poly = zone_points(z)
        if len(poly) < 3:
            continue
        fill = "#f2c4c4" if z.get("no_go") else "#e8eef5"
        out.append("<polygon points='" + " ".join(f"{x:.1f},{y:.1f}" for x, y in poly) +
                   f"' fill='{fill}' stroke='#8a99aa' stroke-width='2'/>")
        cx, cy = polygon_centroid(poly)
        out.append(f"<text x='{cx:.0f}' y='{cy:.0f}' font-size='{r * 1.6:.0f}' fill='#556' "
                   f"text-anchor='middle'>{_xml(z.get('name'))}</text>")
    for rid, rx in (floor_info.get("receivers") or {}).items():
        out.append(f"<rect x='{rx['x'] - r / 2:.1f}' y='{rx['y'] - r / 2:.1f}' width='{r:.1f}' "
                   f"height='{r:.1f}' fill='#334'><title>{_xml(rid)}</title></rect>")
    for x, y in earlier:
        out.append(f"<circle cx='{x:.1f}' cy='{y:.1f}' r='{r * 0.35:.1f}' fill='#9e9e9e'>"
                   "<title>an earlier stop</title></circle>")
    route = ([tuple(dock_px)] if dock_px else []) + [tuple(t["px"]) for t in targets]
    if len(route) > 1:
        out.append("<polyline points='" + " ".join(f"{x:.1f},{y:.1f}" for x, y in route) +
                   "' fill='none' stroke='#d9822b' stroke-width='3' stroke-dasharray='10 6'/>")
    if dock_px:
        out.append(f"<rect x='{dock_px[0] - r:.1f}' y='{dock_px[1] - r:.1f}' width='{2 * r:.1f}' "
                   f"height='{2 * r:.1f}' fill='#2b8a3e'><title>dock</title></rect>")
    for i, t in enumerate(targets, 1):
        x, y = t["px"]
        out.append(f"<circle cx='{x:.1f}' cy='{y:.1f}' r='{r:.1f}' fill='#d9822b'>"
                   f"<title>{_xml(t['label'])}</title></circle>")
        out.append(f"<text x='{x:.1f}' y='{y + r * 0.45:.1f}' font-size='{r * 1.2:.0f}' "
                   f"fill='#fff' text-anchor='middle'>{i}</text>")
    out.append("</svg>")
    return "\n".join(out)


def _xml(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace("'", "&apos;"))


def frame_drift_m(reg, rooms):
    """How far, at most, the robot's rooms have moved since registering (m).
    A robot that re-mapped the house has new millimetres: every target would
    land in the wrong place. None when no room can be compared."""
    boxes = {r["name"]: r["box"] for r in robot_rooms(rooms)}
    worst = None
    for pair in reg.get("pairs", []):
        box = boxes.get(pair.get("room"))
        if box is None or "mm" not in pair:
            continue
        cx, cy = (box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0
        moved = math.hypot(cx - pair["mm"][0], cy - pair["mm"][1]) / 1000.0
        worst = moved if worst is None else max(worst, moved)
    return worst


def tour_length_m(start_mm, targets):
    """The tour's length in metres: from start_mm through the targets in
    order and back again, in straight lines (the robot's own paths around
    furniture are longer, so this is a floor, not an estimate of travel)."""
    pts = [start_mm] + [t["mm"] for t in targets] + [start_mm]
    return sum(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
               for i in range(len(pts) - 1)) / 1000.0


def build_plan(reg, floor_info, rooms, *, dock_mm=None, spacing=SURVEY_SPACING_M,
               per_room=SURVEY_PER_ROOM, edge_margin=SURVEY_EDGE_MARGIN_M, map_entity,
               visited_px=(), avoid_px=()):
    """The plan `survey plan` writes to plan.json: spots picked room by room
    (plan_targets), put in driving order from the dock - or, with no dock
    position, from the first spot - and tied to the registration they were
    picked with, so the plan can't be driven with another one.

    visited_px: earlier runs' stops on this floor, for new spots (see
    plan_targets); the plan keeps them as earlier_px, to draw. avoid_px:
    places to keep a metre clear of (plan_targets), not drawn.

    With no spot qualifying anywhere, targets is empty and skipped says why
    for every room; refusing that plan is the caller's call. So is checking
    first that the robot's map still matches the registration (frame_drift_m).
    """
    earlier = [[round(float(p[0]), 1), round(float(p[1]), 1)] for p in visited_px]
    avoid = [[round(float(p[0]), 1), round(float(p[1]), 1)] for p in avoid_px]
    targets, skipped = plan_targets(reg, floor_info, rooms, spacing, per_room, edge_margin,
                                    visited_px=earlier, avoid_px=avoid)
    start = dock_mm or (targets[0]["mm"] if targets else None)
    if targets:
        targets = order_targets(targets, start)
    return {"version": 1, "created": time.time(), "floor": reg["floor"],
            "registration": registration_fingerprint(reg), "map_entity": map_entity,
            "dock_mm": list(dock_mm) if dock_mm else None, "targets": targets,
            "skipped": [{"zone": z, "why": w} for z, w in skipped],
            "tour_m": round(tour_length_m(start, targets), 1) if targets else 0.0,
            "earlier_px": earlier}


def robot_entities(vacuum):
    """The Roborock entities a survey watches, named after the vacuum entity."""
    oid = vacuum.split(".", 1)[1]
    return {"status": f"sensor.{oid}_status", "battery": f"sensor.{oid}_battery",
            "error": f"sensor.{oid}_vacuum_error", "dock_error": f"sensor.{oid}_dock_dock_error",
            "cleaning": f"binary_sensor.{oid}_cleaning",
            "mop_drying": f"binary_sensor.{oid}_dock_mop_drying"}


def _classify(status):
    if status in ROBOT_FAULT:
        return "fault"
    if status in ROBOT_TRAVEL:
        return "travel"
    if status in ROBOT_STOPPED:
        return "stopped"
    if status in ROBOT_DOCKED:
        return "docked"
    if status in ROBOT_DOCK_BUSY:
        return "dock_busy"
    # No value (HA's "unknown"), no entity (None), or no answer: an outage,
    # not a verdict on the robot. See ROBOT_FAULT for why "unknown" is here.
    if status in (None, "unknown", "unavailable", "unreachable"):
        return "unknown"
    return "other"


async def _check_robot(link, allowed, unknown_since, what):
    """Poll the status once; raise unless it is one of `allowed` classes.
    'unknown' (unknown, unavailable, unreachable) is tolerated for 120 s."""
    status = await link.state("status")
    kind = _classify(status)
    err = await link.state("error")
    if kind == "fault" or (err not in (None, "none", "unreachable", "unavailable", "unknown")):
        raise SurveyAbort("fault", f"the robot reports {status}" +
                          (f" ({err})" if err not in (None, "none") else "") + f" while {what}",
                          status=status)
    if kind == "unknown":
        unknown_since[0] = unknown_since[0] or link.now()
        if link.now() - unknown_since[0] > 120:
            raise SurveyAbort("stopped", f"lost the robot's status for 2 minutes while {what}")
        return status, kind
    unknown_since[0] = None
    if kind not in allowed:
        raise SurveyAbort("takeover", f"the robot went '{status}' while {what}, on its own or "
                                      "because someone else is using it; the survey stops and "
                                      "sends nothing more", status=status)
    return status, kind


_READ_ALLOWED = frozenset({"docked", "dock_busy", "stopped", "travel"})
DOCK_ONLY = frozenset({"docked", "dock_busy"})   # a read that must find the robot on its dock
_MID_HOUSE = frozenset({"stopped", "travel"})   # out at a spot, as the travel and dwell loops


async def _read_position(link, when, say=None, budget_s=SURVEY_READ_BUDGET_S,
                         allowed=_READ_ALLOWED, unknown_since=None):
    """The robot's position, in its own millimetres.

    Each read is a cloud map fetch, and Roborock's fails now and then
    ("Something went wrong creating the map"), sometimes for minutes. A failed
    read is tried again, SURVEY_READ_RETRY_S apart (the last wait repeats),
    until budget_s has gone by since the first failure. In between, the
    robot's status is still watched: a fault, or a status outside `allowed`
    (someone else taking it over; mid-house that includes the robot turning
    up on its dock), ends the survey as it always does, and a Stop from the
    panel lands in the wait. No status at all (an outage) is waited out here,
    for the whole budget; a status read again clears the caller's
    `unknown_since`, so the outage isn't counted against what comes next.
    Raises PositionUnread when every try failed: the caller decides what that
    costs (one spot, not the survey)."""
    first_fail = None
    tries = 0
    while True:
        try:
            return await link.position()
        except SurveyAbort:
            raise
        except Exception as e:  # noqa: BLE001
            now = link.now()
            if first_fail is None:
                first_fail = now
            tries += 1
            wait = SURVEY_READ_RETRY_S[min(tries, len(SURVEY_READ_RETRY_S)) - 1]
            if now + wait - first_fail > budget_s:
                spent = now - first_fail
                over = f" over {spent / 60.0:.0f} min" if spent >= 60 else ""
                raise PositionUnread(f"couldn't read the robot's position when {when} "
                                     f"({tries} tries{over}): {e}") from e
            if say is not None and tries == 1:
                say(f"  couldn't read the robot's position ({e}); trying again for up to "
                    f"{budget_s / 60.0:.0f} min")
            await link.sleep(wait)
            # A fresh unknown_since each time: no status is no reason to give
            # up on a read (see above); a fault or a takeover still is.
            _status, kind = await _check_robot(link, set(allowed), [None],
                                               f"reading its position when {when}")
            if unknown_since is not None and kind != "unknown":
                unknown_since[0] = None


async def drive_target(link, target, start_mm, opts, emit, say, heard=None):
    """Drive to one target and take a stop there. Returns (outcome, end_mm,
    reason): outcome is "kept", "invalid", "rejected", "unread" (no position
    could be read, so no stop: the spot is lost, not the survey), or
    "timed_out+" in front of kept/invalid/unread. end_mm is where the robot
    was last read, or None when that isn't known (start_mm None then makes
    the next drive's time limit the longest one). Raises SurveyAbort to end
    the whole survey.

    A stop whose end read can't be had is kept on its arrival read alone
    ("single_read" on its row) when every status poll of the stop read
    stopped; otherwise it isn't kept.

    Sets link.goto_pending while a go-to may still be waiting to set off (see
    _send_home): from the moment it is sent - or fails, since a go-to that
    timed out may still have been delivered - until the robot is seen
    travelling, or the departure window is over (not cut short by a dock
    still busy) and its position is known."""
    unknown_since = [None]
    dwell = opts.dwell
    _status, kind = await _check_robot(link, {"docked", "stopped", "dock_busy", "travel"},
                                       unknown_since, "waiting to set off")
    # No status ("unknown": a reconnect, or a mode python-roborock can't name)
    # is waited out, never acted on: the go-to goes out on a status we know.
    # _check_robot ends the survey ("stopped") if it lasts 2 minutes.
    while kind == "unknown":
        await link.sleep(SURVEY_POLL_S)
        _status, kind = await _check_robot(link, {"docked", "stopped", "dock_busy", "travel"},
                                           unknown_since, "waiting to set off")
    if kind == "travel":
        # Still finishing the last go-to (a stop it was spoilt by moving
        # leaves it mid-way). Give it time to stop; still moving after that
        # is somebody else's doing.
        say("  the robot is still moving; waiting for it to stop...")
        deadline = link.now() + 90
        while kind in ("travel", "unknown"):
            if kind == "travel" and link.now() > deadline:
                raise SurveyAbort("takeover", "the robot kept moving on its own for 90 s; "
                                              "the survey stops and sends nothing more")
            await link.sleep(SURVEY_POLL_S)
            _status, kind = await _check_robot(link, {"docked", "stopped", "travel"}, unknown_since,
                                               "waiting for it to stop")
    if kind == "dock_busy":
        say("  the dock is busy; waiting...")
        deadline = link.now() + 300
        while kind in ("dock_busy", "unknown"):
            if kind == "dock_busy" and link.now() > deadline:
                raise SurveyAbort("stopped", "the dock stayed busy for 5 minutes")
            await link.sleep(SURVEY_POLL_S * 2)
            _status, kind = await _check_robot(link, {"docked", "stopped", "dock_busy", "travel"},
                                               unknown_since, "waiting for the dock")
        if kind == "travel":
            # A go-to from before the dock phase, setting off late.
            deadline = link.now() + 90
            while kind in ("travel", "unknown"):
                if kind == "travel" and link.now() > deadline:
                    raise SurveyAbort("takeover", "the robot kept moving on its own for 90 s; "
                                                  "the survey stops and sends nothing more")
                await link.sleep(SURVEY_POLL_S)
                _status, kind = await _check_robot(link, {"docked", "stopped", "travel"},
                                                   unknown_since, "waiting for it to stop")
    # A stop asked for while nothing slept (the last stop's position read,
    # the battery read) is honoured here, before a new go-to goes out - not
    # after. Outside the try: a stop is not "the go-to was refused".
    await link.sleep(0)
    # Where it sets off from: out at a spot, its dock turning up later (while
    # a read is retried) is someone else's doing, as for the other reads.
    from_dock = kind in ("docked", "dock_busy")
    try:
        link.goto_pending = True
        await link.goto(target["mm"])
    except Exception as e:  # noqa: BLE001
        # Still pending: a go-to that timed out may have been delivered.
        raise SurveyAbort("stopped", f"the go-to was refused: {e}") from e
    t_cmd = link.now()

    departed = False
    depart_by = t_cmd + SURVEY_DEPART_S
    hard_limit = t_cmd + 300
    # Set off from a spot, the dock turning up is someone else's doing here
    # too, however it is first seen (a poll here, or a retried read below).
    depart_ok = ({"docked", "stopped", "travel", "dock_busy"} if from_dock
                 else {"stopped", "travel"})
    while link.now() < depart_by:
        _status, kind = await _check_robot(link, depart_ok, unknown_since, "setting off")
        if kind == "travel":
            departed = True
            link.goto_pending = False
            break
        if kind == "dock_busy":
            # Washing or emptying before it leaves: that time isn't the robot
            # ignoring us, so it doesn't count against the departure window.
            depart_by = min(hard_limit, max(depart_by, link.now() + SURVEY_DEPART_S))
        await link.sleep(SURVEY_POLL_S)
    a = None
    if not departed:
        # Never seen travelling: it may have been there already, or ignored us.
        try:
            a = await _read_position(link, "checking whether it moved", say,
                                     allowed=_READ_ALLOWED if from_dock else _MID_HOUSE,
                                     unknown_since=unknown_since)
        except PositionUnread as e:
            unread = e
        # Either way the go-to is over: at the target there is nothing left
        # to do, and one that sat out the whole departure window was refused.
        # Not if the window ran out with the dock still busy (or no status):
        # that go-to may yet set off once the dock is done.
        if kind not in ("dock_busy", "unknown"):
            link.goto_pending = False
        if a is None:
            say(f"  {target['label']}: {unread}; skipped")
            return "unread", None, "couldn't read where the robot is"
        if math.hypot(a[0] - target["mm"][0], a[1] - target["mm"][1]) > 500:
            say(f"  {target['label']}: the robot didn't set off; skipped")
            return "rejected", a, "didn't set off"

    timed_out = False
    if departed:
        if start_mm is None:
            # Where it set off from isn't known (the last spot's reads all
            # failed): the longest time limit, not one guessed too short.
            timeout = 600.0
        else:
            dist_m = math.hypot(target["mm"][0] - start_mm[0],
                                target["mm"][1] - start_mm[1]) / 1000.0
            timeout = min(600.0, 120.0 + dist_m / 0.2)
        stopped_since = None
        while True:
            if link.now() - t_cmd > timeout:
                timed_out = True
                say(f"  {target['label']}: still going after {timeout:.0f} s; stopping it here")
                try:
                    await link.stop()
                except Exception as e:  # noqa: BLE001
                    raise SurveyAbort("stopped", f"could not stop the robot: {e}") from e
                end = link.now() + 20
                while link.now() < end:
                    _status, kind = await _check_robot(link, {"travel", "stopped"}, unknown_since,
                                                       "stopping")
                    if kind == "stopped":
                        break
                    await link.sleep(SURVEY_POLL_S)
                break
            _status, kind = await _check_robot(link, {"travel", "stopped"}, unknown_since,
                                               "travelling")
            if kind == "stopped":
                stopped_since = stopped_since or link.now()
                if link.now() - stopped_since >= SURVEY_ARRIVE_HOLD_S:
                    break
            else:
                stopped_since = None
            await link.sleep(SURVEY_POLL_S)
        await link.sleep(10)
        try:
            # Mid-house: on its dock now would be someone else's doing.
            a = await _read_position(link, "it arrived", say, allowed=_MID_HOUSE,
                                     unknown_since=unknown_since)
        except PositionUnread as e:
            say(f"  {target['label']}: {e}; skipped")
            return ("timed_out+" if timed_out else "") + "unread", None, \
                "couldn't read where it stopped"

    t0 = link.ha_now()
    say(f"  {target['label']}: stopped {math.hypot(a[0] - target['mm'][0], a[1] - target['mm'][1]) / 1000:.2f} m "
        f"from the target; listening {dwell:.0f} s")
    reason = None
    blind = False   # a status poll of the stop that didn't read "stopped"
    end = link.now() + dwell
    while link.now() < end:
        _status, kind = await _check_robot(link, {"stopped", "travel"}, unknown_since, "listening")
        if kind == "travel":
            reason = "the robot moved during the stop"
            break
        if kind != "stopped":
            blind = True
        await link.sleep(min(5.0, max(0.0, end - link.now())))
    t1 = link.ha_now()
    try:
        b = await _read_position(link, "the stop ended", say, allowed=_MID_HOUSE,
                                 unknown_since=unknown_since)
    except PositionUnread as e:
        b = None
        say(f"  {target['label']}: {e}")
    single = False
    if b is None:
        # The arrival read is all there is. It stands for the stop only if
        # every poll of the stop said the robot sat still: no status for a
        # while is not "sat still", and a nudge that never showed as
        # travelling can't be ruled out either way - the second read is
        # what would have caught it.
        truth_mm, moved = a, None
        if reason:
            valid = False
        elif blind:
            valid = False
            reason = ("couldn't read its position at the end, and its status went unread "
                      "during the stop")
        else:
            valid = single = True
    else:
        truth_mm, moved, valid = stop_from_reads(a, b)
        if reason:
            valid = False
        elif not valid:
            reason = f"robot moved {moved:.2f} m during the stop"
    fixes = heard(t0 + opts.settle, t1) if heard else None
    if valid and fixes is not None and fixes < SURVEY_MIN_FIXES:
        valid, reason = False, f"tag not heard ({fixes} fixes from BPS)"
    reg = opts.reg
    row = {"type": "stop", "label": target["label"], "tracker": opts.tracker, "floor": reg["floor"],
           "truth_px": list(apply_registration(reg, truth_mm)), "height_m": opts.height,
           "t0": t0, "t1": t1, "source": "robot-goto", "robot_mm_a": list(a),
           "robot_mm_b": list(b) if b is not None else None,
           "moved_m": round(moved, 3) if moved is not None else None,
           "valid": valid, "reason": reason, "target_mm": list(target["mm"]),
           "miss_m": round(math.hypot(a[0] - target["mm"][0], a[1] - target["mm"][1]) / 1000.0, 2),
           "timed_out": timed_out}
    if single:
        row["single_read"] = True
    emit(row)
    if valid and single:
        say(f"  {target['label']}: kept on its arrival read (it reported stopped all through)")
    else:
        say(f"  {target['label']}: {'kept' if valid else 'NOT kept: ' + reason}")
    outcome = ("timed_out+" if timed_out else "") + ("kept" if valid else "invalid")
    # Where it is now: the end read, or with none the arrival read when it
    # never left "stopped"; otherwise not known.
    return outcome, b if b is not None else (a if single else None), reason


async def _send_home(link, say, attempts=3, wait_s=900):
    """return_to_base, sent again (up to `attempts` times, 30 s apart) while
    the robot still sits stopped: HA drops a command sent while the robot is
    unavailable, and a robot left out sleeps where it is. Waits through
    status outages; gives up after wait_s and says so. No status at all
    ("unknown") gets return_to_base like a stopped robot, and once that is
    sent, SURVEY_HOME_BLIND_S more without a status ends the wait (False). A
    robot already on its dock is left there - unless link.goto_pending says
    a go-to may not have set off yet: then return_to_base goes out to cancel
    it. True means it was seen docked.

    wait_s=0 is the quick way, for a run being cancelled (Home Assistant
    shutting down, Ctrl-C): one look at the status, then return_to_base
    unless it reports a fault. Stopped, still driving, even on the dock (a
    go-to sent moments ago may not have set off yet, or waits out a mop wash)
    - there will be nobody left to send it home later, and a robot on the
    dock simply stays there. Up to `attempts` tries, back to back; nothing
    is waited for."""
    if wait_s <= 0:
        if _classify(await link.state("status")) == "fault":
            say("  the robot reports a fault: check on it.")
            return False
        for _attempt in range(max(1, attempts)):
            try:
                await link.go_home()
            except Exception as e:  # noqa: BLE001
                say(f"  return to base failed ({e})")
                continue
            say("  return to base sent; not waiting to see it dock.")
            return True
        say("  COULD NOT SEND IT HOME: send it home from the app.")
        return False
    sent, last, failed = 0, None, 0
    # A go-to the robot hasn't acted on yet (a stop pressed moments after it,
    # or while the dock washes the mop before it leaves): on the dock now,
    # gone a few seconds later. return_to_base cancels it, and does nothing
    # to a robot that is simply charging.
    pending = bool(getattr(link, "goto_pending", False))
    deadline = link.now() + wait_s
    blind_since = None   # when the status went missing; None while it reads
    while link.now() < deadline:
        kind = _classify(await link.state("status"))
        if kind == "unknown":
            blind_since = blind_since if blind_since is not None else link.now()
        else:
            blind_since = None
        if kind in ("docked", "dock_busy") and sent:
            say("  docked.")
            return True
        if kind == "fault":
            say("  the robot reports a fault on the way home: check on it.")
            return False
        # Counted from whichever is later, the send or the moment the status
        # went missing: one missed poll on a long trip home is no reason to
        # give up on a robot that is driving back fine.
        if kind == "unknown" and sent and \
                link.now() - max(last, blind_since) >= SURVEY_HOME_BLIND_S:
            # Sent, but no status to see it dock by: waiting out the rest of
            # wait_s would only keep the run (and its calibration hold) going.
            say("  return to base sent, but the robot's status can't be read: check that it "
                "docked, or send it home from the app.")
            return False
        # No status ("unknown") is no reason to leave the robot out: sending
        # return_to_base is right whatever it is doing, and the link refuses
        # a command to an unavailable vacuum (retried below).
        if kind in ("stopped", "unknown") and sent < attempts and \
                (last is None or link.now() - last >= 30):
            try:
                await link.go_home()
                sent, last = sent + 1, link.now()
            except Exception as e:  # noqa: BLE001
                say(f"  return to base failed ({e}); trying again")
                last = link.now()
        elif kind in ("docked", "dock_busy") and not sent:
            if not pending:
                say("  already on the dock.")
                return True
            if failed >= attempts:
                say("  COULD NOT SEND IT HOME, and a go-to may still be waiting: check on the "
                    "robot, or send it home from the app.")
                return False
            if last is None or link.now() - last >= 30:
                try:
                    await link.go_home()
                    sent, last = 1, link.now()
                    say("  on the dock, but a go-to may still be waiting: return to base sent "
                        "to cancel it.")
                except Exception as e:  # noqa: BLE001
                    failed, last = failed + 1, link.now()
                    say(f"  return to base failed ({e}); trying again")
        try:
            await link.sleep(SURVEY_POLL_S * 2)
        except SurveyAbort:
            # A stop asked for while the robot is already being sent home:
            # that is what it would do anyway, so carry on seeing it docked.
            pass
    say("  COULD NOT GET IT HOME: send it home from the app.")
    return False


async def _send_home_on_cancel(link, say, opts):
    """A cancelled run's last command: one quick return_to_base. Whatever
    that runs into must not replace the CancelledError on its way up."""
    say("cancelled: sending the robot home once, without waiting for it...")
    try:
        await _send_home(link, say, attempts=getattr(opts, "home_attempts_on_cancel", 1),
                         wait_s=0)
    except asyncio.CancelledError:
        # Cut short while waiting for the reply (Home Assistant stopping):
        # a Roborock command goes out before its reply is waited for.
        say("  return_to_base may have been sent; Home Assistant cut the reply short. "
            "Check that the robot docked, or send it home from the app.")
    except Exception as e:  # noqa: BLE001
        say(f"  could not send it home ({e!r}): send it home from the app.")


async def drive_survey(link, targets, dock_mm, opts, emit, say=print, heard=None, counts=None,
                       result=None):
    """Drive the robot through `targets` (already ordered), one stop each, then
    home. Returns (reason it ended, counts). Sends the robot home on every
    ending except a fault (a person has to look) or a takeover (someone else
    has it). `result`, when given, is a dict that gets "home_ok": True once
    the robot was seen back on its dock, False when it couldn't be got home
    (someone should check on it), None when nothing was sent home the patient
    way (a fault, a takeover, a cancel).

    Two ways to end it from outside. A person's stop is link.sleep raising
    SurveyAbort("stopped", ...) once: an ordinary ending, so the robot goes
    home with all the usual patience. A cancelled task (Home Assistant
    unloading or shutting down, Ctrl-C under asyncio.run) has no time to
    wait for anything: the robot is sent home once, quickly, and the
    CancelledError goes on up - it is never swallowed. `counts`, when given,
    is the dict the tally is kept in, so the caller still has it then.

    The link is async: entities (role -> entity id), now() (monotonic s) and
    ha_now() (HA epoch s, the clock of BPS's fixes) are plain; sleep(s),
    state(role) (None = no such entity, "unreachable" = the read failed),
    battery(), position() (robot mm; raises on failure; the link keeps
    SURVEY_READ_GAP_S between reads), goto(mm), stop() and go_home() are
    awaited. heard(t0, t1), emit(row) and say(msg) are plain callables.
    """
    if counts is None:
        counts = {}
    counts.update({"kept": 0, "invalid": 0, "rejected": 0})
    if result is None:
        result = {}
    result["home_ok"] = None
    streak = {"rejected": 0, "timed_out": 0, "unread": 0, "deaf": 0}
    started = link.now()
    here = dock_mm
    send_home = True
    ended = "all spots done"
    unread_battery = 0
    cancelled = False
    try:
        for i, target in enumerate(targets, 1):
            # A stop asked for while nothing slept (the last stop's position
            # read) ends the run here, before anything more is read or sent.
            await link.sleep(0)
            if (link.now() - started) / 60.0 > opts.max_minutes:
                ended = f"the {opts.max_minutes:g}-minute limit"
                break
            battery = await link.battery()
            unread_battery = unread_battery + 1 if battery is None else 0
            if unread_battery >= 3:
                ended = "the battery level has been unreadable three times in a row"
                break
            if battery is not None and battery < opts.home_battery:
                ended = f"battery at {battery:.0f}%"
                break
            say(f"[{i}/{len(targets)}] {target['label']} ({target['zone']})")
            outcome, here, reason = await drive_target(link, target, here, opts, emit, say, heard)
            kept = outcome.endswith("kept")
            if outcome == "rejected":
                counts["rejected"] += 1
                streak["rejected"] += 1
            else:
                counts["kept" if kept else "invalid"] += 1
                streak["rejected"] = 0
            streak["timed_out"] = streak["timed_out"] + 1 if outcome.startswith("timed_out") else 0
            # A spot lost to a position read that failed for minutes: the
            # next spot is tried (a map fetch outage comes and goes), but two
            # in a row means it isn't coming back soon.
            streak["unread"] = streak["unread"] + 1 if outcome.endswith("unread") else 0
            deaf = bool(reason) and reason.startswith("tag not heard")
            streak["deaf"] = streak["deaf"] + 1 if deaf else 0
            for key, why in (("rejected", "the robot refused two spots in a row"),
                             ("timed_out", "two spots in a row timed out"),
                             ("unread", "couldn't read the robot's position at two spots in a row"),
                             ("deaf", "two stops in a row weren't kept: is the tag still on?")):
                if streak[key] >= 2:
                    raise SurveyAbort("stopped", why)
    except SurveyAbort as e:
        ended = str(e)
        send_home = e.kind == "stopped"
    except KeyboardInterrupt:
        # Raised by a plain callable (emit, heard), not at an await: nothing
        # is cancelled, so the run ends here and the robot goes home as usual.
        ended = "interrupted"
    except asyncio.CancelledError:
        # The caller records the run as interrupted; this only gets the robot
        # home, in the finally below, and lets the cancel through.
        cancelled = True
        raise
    finally:
        if cancelled:
            await _send_home_on_cancel(link, say, opts)
        elif send_home:
            say("sending the robot home...")
            try:
                result["home_ok"] = await _send_home(link, say)
            except asyncio.CancelledError:
                # Cancelled while waiting for it to dock: it may not have been
                # sent yet, so one quick go before the cancel goes on up.
                await _send_home_on_cancel(link, say, opts)
                raise
        else:
            say("Not sending anything to the robot. Check on it.")
    return ended, counts


async def survey_preflight(link, opts, layout, reg, rooms, plan, now_local):
    """Everything that has to hold before the robot moves. Returns
    (problems, notes): any problem refuses the run."""
    problems, notes = [], []
    problem = robot_dock_problem(await link.state("status"), link.entities["status"])
    if problem:
        problems.append(problem)
    err = await link.state("error")
    if err is None:
        problems.append(f"{link.entities['error']} doesn't exist; can't tell if the robot is in error")
    elif err != "none":
        problems.append(f"the robot reports an error: {err}")
    dock_err = await link.state("dock_error")
    if dock_err not in (None, "ok"):
        (notes if opts.ignore_dock_error else problems).append(
            f"the dock reports {dock_err}" + ("" if opts.ignore_dock_error else
                                              " (sort it out, or --ignore-dock-error)"))
    cleaning = await link.state("cleaning")
    if cleaning is None:
        notes.append(f"{link.entities['cleaning']} doesn't exist; can't check for an open cleaning job")
    if cleaning == "on":
        problems.append("a cleaning job is still open; finish or cancel it in the app first")
    if await link.state("mop_drying") == "on":
        problems.append("the dock is drying the mops; wait for it to finish")
    battery = await link.battery()
    if battery is None:
        problems.append(f"can't read the battery ({link.entities['battery']})")
    elif battery < opts.min_battery:
        problems.append(f"battery at {battery:.0f}%, need {opts.min_battery}%")
    if layout.get("auto_calibration") and not opts.allow_autocal:
        problems.append("BPS auto calibration is on: it changes corrections mid-survey. "
                        "Pause it in the panel (or --allow-autocal)")
    drift = frame_drift_m(reg, rooms)
    if drift is None:
        problems.append("none of the registered rooms are on the robot's map now; register again")
    elif drift > SURVEY_FRAME_TOL_M:
        problems.append(f"the robot's rooms moved {drift:.2f} m since registering (re-mapped?); "
                        "register and plan again")
    if plan.get("registration") != registration_fingerprint(reg):
        problems.append("the plan was made with another registration; plan again")
    hour = now_local.hour
    if (hour >= NIGHT_START_H or hour < NIGHT_END_H) and not opts.allow_night:
        problems.append(f"it's night ({NIGHT_START_H:02d}:00-{NIGHT_END_H:02d}:00); --allow-night to "
                        "run anyway")
    elif not opts.allow_night and getattr(opts, "max_minutes", None) is not None:
        # The night rule holds for the whole run, not just its start: the time
        # limit can be hours, and it is only checked before each spot.
        left = NIGHT_START_H * 60 - (hour * 60 + now_local.minute)
        if left * 60 < float(opts.dwell) + SURVEY_STOP_ALLOW_S:
            problems.append(f"it's nearly {NIGHT_START_H:02d}:00, too late for a spot to finish "
                            "before the night; --allow-night to run anyway")
        elif opts.max_minutes > left:
            opts.max_minutes = float(left)
            notes.append(f"no new spot is started after {NIGHT_START_H:02d}:00, {left} minutes from now "
                         "(--allow-night to go on)")
    return problems, notes
