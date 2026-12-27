"""Receiver placement advice: where BPS tracks worst, and where one more
receiver would help most.

Adapted from the placement advisor in Hogster/BPS
(custom_components/bps/placement.py, upstream 0.3.0b1, MIT licence,
Copyright (c) 2025 Hogster). The model is upstream's:

- Ranging noise. A receiver's distance estimate is off by a roughly constant
  FRACTION of the distance (RSSI noise is in dB, so it is multiplicative):
  sigma(r) = r * (a + b*r) * k_rx. a and b are fitted on the
  receiver-to-receiver calibration pairs (|log bias| and log jitter of the
  measured against the true distance); k_rx is how much worse or better a
  receiver's own pairs are than the fit (walls, mounting, metal). Without
  calibration data a generic a applies.
- Geometry. The error at a point is the Cramer-Rao bound of ranging,
  sqrt(trace(J^-1)) with J = sum(g g^T / sigma^2) over the floor's receivers in
  range. That captures distance, the number of receivers AND their spread:
  three receivers in a row on one side give a poor fix even when they are close.
- Candidates. Greedy: the best single extra receiver, then the best second one
  given the first, scored by how much they lower the time-weighted error.

What this fork changes:

- Heights. Bermuda measures the slant range from the receiver's mount height
  to the tracker's, and BPS removes the vertical leg before it solves. A
  receiver therefore carries (horizontal / slant)^2 of the horizontal
  information a level one would: a probe right above the tracker says almost
  nothing about where it is on the map. Receiver heights come from the layout
  (no height = at tracker height, the solver's own assumption) and tracker
  heights from tracker_heights / tracker_height, so an ankle tag and a phone
  each get their own map.
- Time spent. Upstream weighs whole zones by how long the zone sensors sat in
  them. The fork's position history (.storage/bps_history) keeps positions in
  metres, so each grid cell is weighted by the time trackers spent in it, with
  each tracker's own height (at most three height groups, merged by
  closeness). Every zone still gets a small floor weight, so a room nobody
  used this week still counts. Zone visits, short visits and A -> B -> A
  bounces come from the same record.
- Identity. Calibration pairs are keyed by the receiver names placed when they
  were sampled. A receiver renamed since is matched by its Bermuda hardware
  identity (the stored scanner_uid, else the name's MAC tail), and only when
  exactly one key shares it. One scanner placed twice on a floor counts once.

Absolute metres are a model figure, on the pessimistic side; the ranking and
the relative improvement are what to act on. Pure numpy/shapely with no Home
Assistant imports, so it is unit-testable. Nothing here writes anything.
"""
from __future__ import annotations

import math
import re
from array import array
from collections import defaultdict

import numpy as np
import shapely
from scipy.ndimage import gaussian_filter
from shapely.geometry import Polygon

try:  # shapely >= 1.8
    from shapely.validation import make_valid as _make_valid
except ImportError:  # pragma: no cover - very old shapely
    _make_valid = None

from .history import DROPOUT_GAP_FACTOR, DROPOUT_GAP_MIN, GAP_DROPOUT
from .zone_adjust import _ring

MAX_RANGE_M = 15.0          # slant range beyond which a receiver adds nothing
MIN_RANGE_M = 0.5           # closer than this, the fraction-of-distance model is meaningless
GRID_M = 0.5                # heat-map cell (m)
MAX_CELLS = 8000            # coarser cells on a huge floor, so a request stays cheap
MAX_CANDIDATES = 1500       # tried spots per pick, thinned evenly beyond this
CANDIDATE_STRIDE = 2        # every 2nd in-zone cell is a candidate
ERR_CAP_M = 8.0
DEFAULT_A, DEFAULT_B = 0.6, 0.0   # used when there is no calibration to fit on
MIN_PAIRS_FOR_FIT = 8
MAX_MEASURED_M = 31.0       # Bermuda clips its distance here: no ranging information
MARGIN_M = 1.0              # grid margin around zones and receivers
ZONE_FLOOR_S = 600.0        # every zone weighs at least as much as 10 minutes in it
FLAP_S = 60.0               # a visit shorter than this is a "short visit"
NEAR_M = 6.0                # "receivers near the zone" radius in the zone table
DWELL_BLUR_M = 1.0          # a recorded position is itself about this far off
DWELL_REACH_MIN = 0.01      # time recorded this far from every zone (~2.3 m) is left out
MAX_HEIGHT_GROUPS = 3       # tracker heights evaluated apart (each costs a full search)
MIN_SPACING_M = 1.5         # a suggestion stays this far from every receiver
PICKS = 2
HEIGHT_MAX_M = 10.0
TRACKER_HEIGHT_M = 1.0      # BPS's default carried height (TRACKER_HEIGHT_M in __init__)

_SCANNER_TOKEN_RE = re.compile(r"^[0-9a-f]{5,12}$")


def _num(value, lo=None, hi=None):
    """A finite float within [lo, hi], or None. Bools are not numbers here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value):
        return None
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        return None
    return value


def scanner_token(slug):
    """Bermuda's MAC-derived hex tail of a scanner name ('..._f17464'), or None."""
    if not isinstance(slug, str) or not slug:
        return None
    last = slug.rsplit("_", 1)[-1].lower()
    return last if _SCANNER_TOKEN_RE.match(last) else None


def tracker_height(layout, entity=None):
    """Tracker height (m) BPS assumes for its slant correction.

    The same precedence as BPS's solver (_tracker_height in __init__): the
    tracker's own entry in tracker_heights, then the top-level tracker_height,
    then 1.0 m. Kept here so this module stays importable without Home
    Assistant; a test pins the two together.
    """
    if isinstance(layout, dict):
        per = layout.get("tracker_heights")
        if entity is not None and isinstance(per, dict):
            h = _num(per.get(entity), 0.0, 5.0)
            if h is not None:
                return h
        h = _num(layout.get("tracker_height"), 0.0, 5.0)
        if h is not None:
            return h
    return TRACKER_HEIGHT_M


# --------------------------------------------------------------- noise model
def fit_noise_model(matrix, samples):
    """(a, b, per-receiver factor, pairs used) from the calibration pairs.

    The pair's error is the hypotenuse of its corrected bias and its jitter,
    both in natural-log units, i.e. a fraction of the distance.
    """
    pairs = []
    for m in matrix if isinstance(matrix, list) else []:
        if not isinstance(m, dict):
            continue
        tx, rx = m.get("tx"), m.get("rx")
        if not isinstance(tx, str) or not isinstance(rx, str):
            continue
        true_m = _num(m.get("true_m"), 1e-6)
        measured = _num(m.get("measured_m"), 1e-6)
        corr = _num(m.get("corrected_m"), 1e-6) or measured
        if true_m is None or corr is None:
            continue
        if measured is not None and measured >= MAX_MEASURED_M:
            continue   # clipped at Bermuda's maximum range
        raw = samples.get(f"{tx}|{rx}") if isinstance(samples, dict) else None
        vals = [v for v in (raw or []) if _num(v, 1e-6) is not None]
        jit = float(np.std(np.log(vals))) if len(vals) > 5 else 0.3
        bias = abs(math.log(corr / true_m))
        pairs.append((tx, rx, true_m, math.hypot(bias, jit)))
    if len(pairs) < MIN_PAIRS_FOR_FIT:
        return DEFAULT_A, DEFAULT_B, {}, len(pairs)
    A = np.array([[1.0, p[2]] for p in pairs])
    y = np.array([p[3] for p in pairs])
    (a, b), *_ = np.linalg.lstsq(A, y, rcond=None)
    a, b = max(float(a), 0.1), max(float(b), 0.0)
    ratios = defaultdict(list)
    for tx, rx, d, err in pairs:
        r = err / (a + b * d)
        ratios[tx].append(r)
        ratios[rx].append(r)
    factor = {k: float(np.clip(np.median(v), 0.6, 2.0)) for k, v in ratios.items()}
    return a, b, factor, len(pairs)


def resolve_factors(receivers, factor):
    """Placed receiver name -> its noise factor, matched by identity.

    An exact name wins. Otherwise a calibration key whose hardware token
    equals the receiver's (its stored scanner_uid, else its own name's tail)
    is taken, but only when exactly one key has that token and that key is
    not itself a placed receiver's name: a guess that hands one probe's walls
    to another is worse than the median factor a new receiver would get.
    """
    placed = {r["entity_id"] for r in receivers}
    by_token = defaultdict(list)
    for key in factor:
        tok = scanner_token(key)
        if tok and key not in placed:
            by_token[tok].append(key)
    out = {}
    for r in receivers:
        slug = r["entity_id"]
        if slug in factor:
            out[slug] = factor[slug]
            continue
        uid = r.get("scanner_uid")
        tok = uid.lower() if isinstance(uid, str) and uid else scanner_token(slug)
        keys = by_token.get(tok) if tok else None
        if keys and len(keys) == 1:
            out[slug] = factor[keys[0]]
    return out


# ------------------------------------------------------------------ geometry
def _info(gx, gy, receivers, a, b, tracker_h):
    """Fisher-information terms (j00, j01, j11) at points gx, gy (metres).

    receivers: [(x, y, k, height)] where x, y may be arrays broadcastable
    against gx (used to try many candidates at once) and height may be None
    (= at tracker height). The measurement is the SLANT range r; its gradient
    with respect to the map position is (dx, dy) / r, so a receiver high above
    the tracker contributes (horizontal / r)^2 of a level one's information.
    """
    shape = np.broadcast(gx, gy).shape
    j00 = np.zeros(shape)
    j01 = np.zeros(shape)
    j11 = np.zeros(shape)
    for rx, ry, k, rh in receivers:
        dx, dy = rx - gx, ry - gy
        dz = 0.0 if rh is None else float(rh) - tracker_h
        r = np.maximum(np.sqrt(dx * dx + dy * dy + dz * dz), MIN_RANGE_M)
        sig = r * (a + b * r) * k
        w = np.where(r <= MAX_RANGE_M, 1.0 / (sig * sig), 0.0)
        ux, uy = dx / r, dy / r
        j00 = j00 + w * ux * ux
        j01 = j01 + w * ux * uy
        j11 = j11 + w * uy * uy
    return j00, j01, j11


def _err(j00, j01, j11):
    det = j00 * j11 - j01 * j01
    with np.errstate(divide="ignore", invalid="ignore"):
        e = np.sqrt((j00 + j11) / det)
    e = np.where(np.isfinite(e), e, ERR_CAP_M)   # det <= 0: inf or nan
    return np.minimum(e, ERR_CAP_M)


def error_field(gx, gy, receivers, a, b, tracker_h=TRACKER_HEIGHT_M):
    """Position error (m) at points gx, gy (metres); receivers [(x, y, k, h)]."""
    return _err(*_info(gx, gy, receivers, a, b, tracker_h))


def best_candidate(gx, gy, groups, cand_x, cand_y, k_new, h_new, a, b, chunk=64):
    """Index into cand_x/cand_y of the extra receiver that lowers the weighted
    error most, summed over the height groups.

    groups: [{"h", "info", "err", "w"}] per tracker height. Vectorised over
    candidates in chunks: a few hundred numpy calls in all, not one small call
    per candidate (slow under GIL pressure inside Home Assistant).
    Returns (index, gain, [new error field per group]) or (None, -1, None).
    """
    best_gain, best_i, best_e = -1.0, None, None
    for s in range(0, len(cand_x), chunk):
        cx = cand_x[s:s + chunk, None]
        cy = cand_y[s:s + chunk, None]
        gains = np.zeros(len(cx))
        fields = []
        for g in groups:
            n00, n01, n11 = _info(gx[None, :], gy[None, :], [(cx, cy, k_new, h_new)],
                                  a, b, g["h"])
            j00, j01, j11 = g["info"]
            e = _err(j00[None, :] + n00, j01[None, :] + n01, j11[None, :] + n11)
            gains += ((g["err"][None, :] - e) * g["w"][None, :]).sum(axis=1)
            fields.append(e)
        i = int(np.argmax(gains))
        if gains[i] > best_gain:
            best_gain, best_i = float(gains[i]), s + i
            best_e = [f[i] for f in fields]
    return best_i, best_gain, best_e


# --------------------------------------------------------------------- usage
def snapshot_tracks(hist):
    """A private copy of what the analysis reads from a PositionHistory.

    Taken ON the event loop: record() appends to these arrays there, and the
    analysis runs in an executor. Copying a few arrays is cheap next to it.
    """
    out = {}
    for ent, tr in list(getattr(hist, "tracks", {}).items()):
        if not len(tr.t):
            continue
        out[ent] = {
            "t": array("d", tr.t), "x": array("f", tr.x), "y": array("f", tr.y),
            "f": array("B", tr.f), "gap": array("B", tr.gap), "z": array("B", tr.z),
            "floors": list(tr.floors), "zones": list(tr.zones),
        }
    return out


def point_dwell(t, gap, now_ts, heartbeat):
    """Seconds each kept point stands for: the time until the next one.

    Capped, because a long wait for the next point means the device was not
    heard: at the heartbeat when the next point starts a dropout (or there is
    none yet), otherwise at the dropout threshold BPS's own history uses.
    """
    t = np.asarray(t, dtype=float)
    n = len(t)
    if not n:
        return np.zeros(0)
    gap = np.asarray(gap)
    dropout_s = max(heartbeat * DROPOUT_GAP_FACTOR, DROPOUT_GAP_MIN)
    dt = np.empty(n)
    dt[:-1] = np.diff(t)
    dt[-1] = now_ts - t[-1]
    cap = np.full(n, dropout_s)
    cap[:-1][gap[1:] == GAP_DROPOUT] = heartbeat
    cap[-1] = heartbeat
    return np.clip(dt, 0.0, cap)


def zone_visits(tracks, floor_name, now_ts, heartbeat, entities=None):
    """Per zone of one floor: seconds, visits, short visits; plus bounces.

    A visit is a run of points with the same zone. A short visit lasts under
    FLAP_S; one that goes straight back to the zone it came from is a bounce
    (A -> B -> A), what position jitter looks like in daily use. A dropout or
    a floor change ends the sequence, so a silence is never read as a jump.
    Vectorised: a week of history is hundreds of thousands of points, and a
    Python loop over them holds the GIL for seconds on a small box.
    """
    dwell, visits, flaps = defaultdict(float), defaultdict(int), defaultdict(int)
    bounces = defaultdict(int)
    for ent, tr in tracks.items():
        if entities is not None and ent not in entities:
            continue
        if floor_name not in tr["floors"] or not len(tr["t"]):
            continue
        fi_on = tr["floors"].index(floor_name)
        names = tr["zones"]
        sec = point_dwell(tr["t"], tr["gap"], now_ts, heartbeat)
        f = np.asarray(tr["f"], dtype=int)
        z = np.asarray(tr["z"], dtype=int)
        gap = np.asarray(tr["gap"], dtype=int)
        # Zone per point: -1 off this floor or unknown (index 0 / out of range).
        # Points on another floor are zone -1 too, so a floor change already
        # ends the run on both sides; only a dropout needs marking.
        zid = np.where((f == fi_on) & (z > 0) & (z < len(names)), z, -1)
        brk = gap == GAP_DROPOUT
        start = brk.copy()
        start[0] = True
        start[1:] |= zid[1:] != zid[:-1]
        run_of = np.cumsum(start) - 1
        first = np.flatnonzero(start)
        r_zone = zid[first]
        r_brk = brk[first]
        r_sec = np.bincount(run_of, weights=sec, minlength=len(first))
        n = len(first)
        prev_ok = np.zeros(n, dtype=bool)
        next_ok = np.zeros(n, dtype=bool)
        prev_ok[1:] = ~r_brk[1:] & (r_zone[:-1] >= 0)
        next_ok[:-1] = ~r_brk[1:] & (r_zone[1:] >= 0)
        valid = r_zone >= 0
        flap = valid & prev_ok & next_ok & (r_sec < FLAP_S)
        back = np.zeros(n, dtype=bool)
        back[1:-1] = flap[1:-1] & (r_zone[:-2] == r_zone[2:])
        for zi in np.unique(r_zone[valid]):
            on = r_zone == zi
            name = names[zi]
            dwell[name] += float(r_sec[on].sum())
            visits[name] += int(on.sum())
            k = int((flap & on).sum())
            if k:
                flaps[name] += k
        for j in np.flatnonzero(back):
            bounces[(names[r_zone[j - 1]], names[r_zone[j]])] += 1
    return dwell, visits, flaps, bounces


# ------------------------------------------------------------------ analysis
def _zone_polygon(ring):
    poly = Polygon(ring)
    if poly.is_valid:
        return poly
    fixed = _make_valid(poly) if _make_valid else poly.buffer(0)
    if fixed.geom_type == "GeometryCollection":
        parts = [g for g in fixed.geoms if g.geom_type in ("Polygon", "MultiPolygon")]
        fixed = shapely.union_all(parts) if parts else None
    if fixed is None or fixed.is_empty or fixed.area <= 0:
        return None
    return fixed


def _floor_receivers(floor):
    """The floor's usable receivers, one per scanner name, in metres later."""
    out, seen = [], set()
    raw = floor.get("receivers")
    for r in raw if isinstance(raw, list) else []:
        if not isinstance(r, dict):
            continue
        slug = r.get("entity_id")
        cords = r.get("cords") if isinstance(r.get("cords"), dict) else {}
        x, y = _num(cords.get("x")), _num(cords.get("y"))
        if not isinstance(slug, str) or not slug or x is None or y is None or slug in seen:
            continue
        seen.add(slug)
        uid = r.get("scanner_uid")
        out.append({"entity_id": slug, "x": x, "y": y,
                    "height": _num(r.get("height"), 0.0, HEIGHT_MAX_M),
                    "scanner_uid": uid if isinstance(uid, str) and uid else None})
    return out


def _floor_zones(floor):
    zones, no_go = [], []
    raw = floor.get("zones")
    for z in raw if isinstance(raw, list) else []:
        if not isinstance(z, dict):
            continue
        cords = z.get("cords")
        ring = _ring(cords if isinstance(cords, list) else [], z.get("poly"))
        if len(ring) < 3:
            continue
        poly = _zone_polygon(ring)
        if poly is None:
            continue
        if z.get("no_go"):
            no_go.append(poly)
            continue
        name = z.get("entity_id")
        zones.append({"name": name if isinstance(name, str) else str(name),
                      "ring": ring, "poly": poly})
    return zones, no_go


def _grid(zones, receivers, scale):
    """Cell centres (metres) covering the zones and receivers, plus margin."""
    xs_px = [p[0] for z in zones for p in z["ring"]] + [r["x"] for r in receivers]
    ys_px = [p[1] for z in zones for p in z["ring"]] + [r["y"] for r in receivers]
    x0 = max(min(xs_px) / scale - MARGIN_M, 0.0)
    y0 = max(min(ys_px) / scale - MARGIN_M, 0.0)
    x1, y1 = max(xs_px) / scale + MARGIN_M, max(ys_px) / scale + MARGIN_M
    step = GRID_M
    area = max(x1 - x0, step) * max(y1 - y0, step)
    if area / (step * step) > MAX_CELLS:
        step = math.sqrt(area / MAX_CELLS)
    xs = np.arange(x0, x1, step) + step / 2
    ys = np.arange(y0, y1, step) + step / 2
    return x0, y0, step, xs, ys


def _cell_dwell(tracks, floor_name, ents, x0, y0, step, nx, ny, now_ts, heartbeat,
                usable=None):
    """Seconds spent per grid cell on this floor, for the given trackers.

    usable: the cells time may land in (inside a zone, not no-go); None for
    every cell. Time recorded farther than about 2 m from every usable cell
    (a garden without a zone) is left out.
    """
    w = np.zeros(nx * ny)
    for ent in ents:
        tr = tracks.get(ent)
        if not tr or floor_name not in tr["floors"]:
            continue
        fi_on = tr["floors"].index(floor_name)
        sec = point_dwell(tr["t"], tr["gap"], now_ts, heartbeat)
        f = np.asarray(tr["f"])
        x = np.asarray(tr["x"], dtype=float)
        y = np.asarray(tr["y"], dtype=float)
        ok = (f == fi_on) & np.isfinite(x) & np.isfinite(y)
        ix = np.floor((x - x0) / step)
        iy = np.floor((y - y0) / step)
        ok &= (ix >= 0) & (ix < nx) & (iy >= 0) & (iy < ny)
        if ok.any():
            np.add.at(w, iy[ok].astype(int) * nx + ix[ok].astype(int), sec[ok])
    if not w.any():
        return w
    # A recorded position is BPS's own estimate, about a metre off, and people
    # move about where they sit: spread each cell's time over its usable
    # neighbourhood. Without this the weight piles onto a few cells (a desk, a
    # bed) and both suggestions land at the same chair. Each cell's time is
    # shared out only among the usable cells it reaches (`reach`; the kernel is
    # symmetric, so dividing by it keeps every cell's total), so a bed against
    # the wall at the map's edge or beside a no-go area keeps all of its time
    # instead of handing part of it to the rest of the house.
    sigma = max(DWELL_BLUR_M / step, 0.6)
    m = (np.ones((ny, nx)) if usable is None
         else np.asarray(usable, dtype=float).reshape(ny, nx))
    reach = gaussian_filter(m, sigma, mode="constant")
    ok = reach >= DWELL_REACH_MIN
    share = np.where(ok, w.reshape(ny, nx) / np.where(ok, reach, 1.0), 0.0)
    return (gaussian_filter(share, sigma, mode="constant") * m).ravel()


def analyze_floor(floor, noise, layout, tracks, now_ts, heartbeat, use, offline=()):
    """Heat grid, zone table and the best extra receivers for one floor."""
    a, b, factor = noise
    name = floor.get("name")
    scale = _num(floor.get("scale"), 1e-9) or 0.0
    receivers = _floor_receivers(floor)
    zones, no_go = _floor_zones(floor)
    if scale <= 0 or not receivers or not zones:
        return {"name": name, "ok": False,
                "reason": "needs a scale, receivers and zones"}

    x0, y0, step, xs, ys = _grid(zones, receivers, scale)
    nx, ny = len(xs), len(ys)
    GX, GY = np.meshgrid(xs, ys)
    gx, gy = GX.ravel(), GY.ravel()

    zone_of = np.full(gx.shape, -1)
    for zi, z in enumerate(zones):
        inside = shapely.contains_xy(z["poly"], gx * scale, gy * scale)
        zone_of[(zone_of < 0) & inside] = zi
    for poly in no_go:
        zone_of[shapely.contains_xy(poly, gx * scale, gy * scale)] = -1
    if not (zone_of >= 0).any():
        return {"name": name, "ok": False, "reason": "its zones are smaller than one grid cell"}

    k_of = resolve_factors(receivers, factor)
    rx_m = [(r["x"] / scale, r["y"] / scale, k_of.get(r["entity_id"], 1.0), r["height"])
            for r in receivers]

    # Weight per tracker height: the time each tracker spent in each cell,
    # evaluated with that tracker's own vertical leg.
    usable = zone_of >= 0
    by_h = defaultdict(list)
    for ent in use:
        by_h[round(tracker_height(layout, ent), 2)].append(ent)
    groups = []
    for h, ents in sorted(by_h.items()):
        w = _cell_dwell(tracks, name, ents, x0, y0, step, nx, ny, now_ts, heartbeat, usable)
        if w.sum() > 0:
            groups.append({"h": h, "w": w, "trackers": sorted(ents)})
    # Every height costs a full candidate search, so a house with a tag at
    # every height would multiply the work: merge the two closest heights
    # (at their time-weighted mean) until a few are left.
    while len(groups) > MAX_HEIGHT_GROUPS:
        i = min(range(len(groups) - 1), key=lambda j: groups[j + 1]["h"] - groups[j]["h"])
        lo, hi = groups[i], groups[i + 1]
        w_lo, w_hi = lo["w"].sum(), hi["w"].sum()
        groups[i:i + 2] = [{"h": round((lo["h"] * w_lo + hi["h"] * w_hi) / (w_lo + w_hi), 2),
                            "w": lo["w"] + hi["w"],
                            "trackers": sorted(lo["trackers"] + hi["trackers"])}]
    tracked_s = float(sum(g["w"].sum() for g in groups))
    if not groups:
        groups = [{"h": round(tracker_height(layout), 2), "w": np.zeros(gx.shape),
                   "trackers": []}]
    total = sum(g["w"].sum() for g in groups)
    # Every zone keeps a floor weight, spread over its cells and shared out by
    # each height's part of the tracked time (evenly when there is none).
    floor_w = np.zeros(gx.shape)
    for zi in range(len(zones)):
        cells = zone_of == zi
        if cells.any():
            floor_w[cells] = ZONE_FLOOR_S / cells.sum()
    for g in groups:
        share = g["w"].sum() / total if total > 0 else 1.0 / len(groups)
        g["w"] = g["w"] + floor_w * share
    norm = sum(g["w"].sum() for g in groups)
    for g in groups:
        g["w"] = g["w"] / norm
        g["share"] = float(g["w"].sum())
        g["info"] = _info(gx, gy, rx_m, a, b, g["h"])
        g["err"] = _err(*g["info"])
    shown = sum(g["share"] * g["err"] for g in groups)

    def weighted(fields):
        return float(sum((g["w"] * f).sum() for g, f in zip(groups, fields)))

    dwell, visits, flaps, bounces = zone_visits(tracks, name, now_ts, heartbeat, set(use))
    stats = []
    for zi, z in enumerate(zones):
        c = zone_of == zi
        if not c.any():
            continue
        cx, cy = gx[c].mean(), gy[c].mean()
        dists = [math.hypot(rx - cx, ry - cy) for rx, ry, _, _ in rx_m]
        stats.append({
            "zone": z["name"],
            "err_m": round(float(shown[c].mean()), 2),
            "err_p90_m": round(float(np.percentile(shown[c], 90)), 2),
            "area_m2": round(float(c.sum() * step * step), 1),
            "dwell_h": round(float(dwell.get(z["name"], 0.0)) / 3600, 2),
            "visits": int(visits.get(z["name"], 0)),
            "flaps": int(flaps.get(z["name"], 0)),
            "near_receivers": sum(1 for d in dists if d <= NEAR_M),
            "avg_dist_m": round(float(np.mean(dists)), 1),
        })
    stats.sort(key=lambda s: -s["err_m"])

    # Candidate spots: in-zone cells, thinned evenly to a bounded count. A new
    # receiver gets the floor's typical mount height and noise factor.
    cand = np.where(zone_of >= 0)[0][::CANDIDATE_STRIDE]
    if len(cand) > MAX_CANDIDATES:
        cand = cand[np.linspace(0, len(cand) - 1, MAX_CANDIDATES).astype(int)]

    def spaced(cand, x, y):
        # The bound treats every receiver's error as independent. Two side by
        # side hear the same reflections, so the model would overrate a new
        # receiver next to one that is already there (or next to pick #1).
        return cand[np.hypot(gx[cand] - x, gy[cand] - y) >= MIN_SPACING_M]

    for rx, ry, _, _ in rx_m:
        cand = spaced(cand, rx, ry)
    heights = [r["height"] for r in receivers if r["height"] is not None]
    h_new = float(np.median(heights)) if heights else None
    k_vals = list(k_of.values())
    k_new = float(np.median(k_vals)) if k_vals else 1.0
    weighted_now = weighted([g["err"] for g in groups])
    picks = []
    for _ in range(PICKS):
        if not len(cand):
            break
        before = weighted([g["err"] for g in groups])
        ci, gain, fields = best_candidate(gx, gy, groups, gx[cand], gy[cand],
                                          k_new, h_new, a, b)
        if ci is None or gain <= 0 or before <= 0:
            break
        k = cand[ci]
        zc = zone_of == zone_of[k]
        shown_after = sum(g["share"] * f for g, f in zip(groups, fields))
        cur_shown = sum(g["share"] * g["err"] for g in groups)
        picks.append({
            "x": round(float(gx[k] * scale), 1), "y": round(float(gy[k] * scale), 1),
            "zone": zones[zone_of[k]]["name"],
            "height_m": None if h_new is None else round(h_new, 2),
            "gain_pct": round(100 * gain / before, 1),
            "weighted_err_before_m": round(before, 2),
            "weighted_err_after_m": round(weighted(fields), 2),
            "zone_err_before_m": round(float(cur_shown[zc].mean()), 2),
            "zone_err_after_m": round(float(shown_after[zc].mean()), 2),
        })
        for g, f in zip(groups, fields):
            n = _info(gx, gy, [(gx[k], gy[k], k_new, h_new)], a, b, g["h"])
            g["info"] = (g["info"][0] + n[0], g["info"][1] + n[1], g["info"][2] + n[2])
            g["err"] = f
        cand = spaced(cand, gx[k], gy[k])

    offline = set(offline or ())
    return {
        "name": name, "ok": True,
        "grid": {"x0": round(float(x0 * scale), 2), "y0": round(float(y0 * scale), 2),
                 "step": round(float(step * scale), 3), "nx": nx, "ny": ny,
                 "err": [round(float(v), 1) for v in shown],
                 "in_zone": [int(v >= 0) for v in zone_of]},
        "weighted_err_m": round(weighted_now, 2),
        "tracked_h": round(tracked_s / 3600, 1),
        "tracked_s": int(round(tracked_s)),
        "heights": [{"h": g["h"], "share": round(g["share"], 3), "trackers": g["trackers"]}
                    for g in groups],
        "zones": stats, "picks": picks,
        "receivers": [{"name": r["entity_id"], "x": r["x"], "y": r["y"],
                       "height": r["height"],
                       "factor": round(k_of.get(r["entity_id"], 1.0), 2),
                       "calibrated": r["entity_id"] in k_of,
                       "offline": r["entity_id"] in offline} for r in receivers],
        "zone_rings": [{"name": z["name"],
                        "ring": [[round(p[0], 1), round(p[1], 1)] for p in z["ring"]]}
                       for z in zones],
        "bounces": sorted([{"from": f, "to": t, "n": n} for (f, t), n in bounces.items()],
                          key=lambda r: -r["n"])[:8],
    }


UNFILTERED_SUFFIX = "_unfiltered"


def twin_of(entity, entities):
    """The tracker an `_unfiltered` twin shadows, when that one is listed too.

    Bermuda's unfiltered twin is the same tag read without smoothing, so
    counting both would count the tag's time twice.
    """
    if isinstance(entity, str) and entity.endswith(UNFILTERED_SUFFIX):
        base = entity[: -len(UNFILTERED_SUFFIX)]
        if base and base in entities:
            return base
    return None


def analyze(layout, calibration, tracks, now_ts, exclude=None, offline=(), heartbeat=None,
            include=None, robots=None):
    """Whole-house report.

    layout: the BPS layout (floors, receivers, zones, tracker heights).
    calibration: {"results": {floor: solve result}, "samples": {"tx|rx": [m]}}.
    tracks: snapshot_tracks() of the position history ({} when it is off).
    exclude: trackers whose time should not count (a robot's tag).
    include: `_unfiltered` twins whose time should count after all. Every
    other twin of a listed tracker is left out, also one that first shows up
    after the user made their choice, so a tag is never counted twice.
    robots: trackers that ride a robot (the robot survey's tag). Left out like
    the twins unless `include` lists them: a tag on its dock all week is not
    someone living next to it. The same name with `_unfiltered` added or
    dropped is the same tag, so it counts as the robot's too, whichever of
    the two is in the history.
    offline: receiver names Bermuda reports offline right now (marked only;
    the map is about the layout, so they still count).
    """
    layout = layout if isinstance(layout, dict) else {}
    calibration = calibration if isinstance(calibration, dict) else {}
    if heartbeat is None:
        heartbeat = 30.0
    matrix = []
    results = calibration.get("results")
    for res in (results.values() if isinstance(results, dict) else []):
        if isinstance(res, dict) and isinstance(res.get("matrix"), list):
            matrix.extend(res["matrix"])
    samples = calibration.get("samples")
    a, b, factor, n_pairs = fit_noise_model(matrix, samples if isinstance(samples, dict) else {})

    tracks = tracks if isinstance(tracks, dict) else {}
    twins = {e for e in tracks if twin_of(e, tracks)}
    named = [e for e in (robots or ()) if isinstance(e, str) and e]
    robots = set()
    for name in named:
        base = name[: -len(UNFILTERED_SUFFIX)] if name.endswith(UNFILTERED_SUFFIX) else name
        robots |= {name, base, base + UNFILTERED_SUFFIX}
    exclude = set(exclude or ()) | ((twins | robots) - set(include or ()))
    use = sorted(e for e in tracks if e not in exclude)
    trackers = []
    for ent in sorted(tracks):
        tr = tracks[ent]
        secs = float(point_dwell(tr["t"], tr["gap"], now_ts, heartbeat).sum())
        trackers.append({"entity": ent, "hours": round(secs / 3600, 1),
                         "height": round(tracker_height(layout, ent), 2),
                         "used": ent not in exclude,
                         "twin_of": twin_of(ent, tracks),
                         "robot": ent in robots,
                         "since": round(float(tr["t"][0]), 0) if len(tr["t"]) else None})

    floors = []
    for floor in layout.get("floor") if isinstance(layout.get("floor"), list) else []:
        if isinstance(floor, dict):
            floors.append(analyze_floor(floor, (a, b, factor), layout, tracks, now_ts,
                                        heartbeat, use, offline))
    return {
        "model": {"a": round(a, 3), "b": round(b, 4), "pairs": n_pairs,
                  "calibrated": n_pairs >= MIN_PAIRS_FOR_FIT},
        "trackers": trackers,
        "floors": floors,
    }
