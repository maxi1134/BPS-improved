#!/usr/bin/env python3
"""BPS positioning evaluation harness.

Record what BPS actually publishes, then score it, so a change to the
positioning pipeline can be judged on numbers instead of vibes. The v1.4.0
Kalman filter and the v1.7.0 slant correction both shipped unmeasured; this
tool is the guardrail for the precision/jumpiness work that follows.

Pure standard library on purpose: copy it onto the HA host (or any machine
that can reach it) and run with `python3` — no pip install.

Three subcommands
-----------------
  record   Poll /api/bps/cords at ~1 Hz into a JSONL file, de-duplicating on
           each entry's `updated` stamp (a 1 Hz poll of a 1 Hz publisher
           otherwise aliases the same fix many times). Snapshots each floor's
           pixel-per-metre scale from /api/bps/read_text once, so scoring can
           report metres.

  score    Read a recording and print metrics per tracker: stationary scatter
           (CEP50/CEP95 and, with --truth, systematic bias), jumpiness
           (per-tick step length median/p95 — the headline number), floor and
           zone flap counts, and the mean fit residual. Everything is computed
           for BOTH the published (filtered + zone-snapped) `cords` and the
           raw pre-Kalman `raw` fix, so an improvement can be attributed to the
           solver vs. the filter. --baseline scores a second file alongside and
           prints the delta for A/B before/after runs.

  selftest Ground-truthed accuracy with NO parked beacon: hits /api/bps/selftest,
           which solves each receiver's position from the OTHERS' measured
           distances (leave-one-out, through the real solver + calibration) and
           compares to its known placed position. Reports CEP50/CEP95 error in
           metres over all receivers. Measures the solver + calibration, not
           jumpiness, and is an optimistic bound on real tracker accuracy.
           --out saves the raw result; --baseline diffs a saved run.

Ground truth from a robot vacuum
--------------------------------
A BLE tag riding on a robot vacuum is a tracker whose true position the robot
already knows. Parked at a spot, it gives BPS what it has never had: a real
tracker at a known place. These subcommands use that, all read-only except
`survey drive`:

  register Line the robot's own map up with a BPS floor, by matching its rooms
           (roborock_custom_map's `rooms` attribute) to the BPS zones of the
           same name. Writes reg.json, and refuses a fit that doesn't hold up.

  where    Print where the robot says it is, and where that lands in BPS.

  mark     Mark ground-truth stops while you park the robot by hand (Roborock
           app or Developer tools): Enter when it has stopped, Enter when you
           are done. The robot's position is read at both ends, and a stop
           where it moved is thrown out. Can also mark a phone held over the
           parked robot, or a tracker held under a receiver - the 1 m truth.

  score --stops
           Score a `record` file against those stops: error per stop, whether
           the right room was reported, and each receiver's distance reading
           against the true distance (pass `record --sensors` for that).

  survey plan / survey drive
           The same, with the robot driving itself. `plan` picks spots inside
           each matched room and writes plan.json (and a picture); it moves
           nothing. `drive` sends the robot to each spot with go-to, takes a
           stop there, records BPS meanwhile, and sends it home at the end.

  python3 bps_eval.py register --url ... --map-entity image.<vacuum>_map --out reg.json
  python3 bps_eval.py record --url ... --out run.jsonl --sensors <tag>
  python3 bps_eval.py mark --url ... --robot vacuum.<vacuum> --reg reg.json \\
      --tracker <tag> --out stops.jsonl                      # in a 2nd terminal
  python3 bps_eval.py score run.jsonl --stops stops.jsonl

The robot's position comes from the `roborock.get_vacuum_current_position`
action (a read: it fetches the robot's map). Only `survey drive` commands the
vacuum (go-to, stop, return to base - never start, which would clean), and
nothing is ever written to Home Assistant or BPS.

Typical use
-----------
  # Park a beacon somewhere for 10+ minutes, then:
  python3 bps_eval.py record --url http://homeassistant.local:8123 \
      --token "$BPS_TOKEN" --out before.jsonl --duration 600

  # ...make ONE pipeline change, re-record after.jsonl the same way, then:
  python3 bps_eval.py score after.jsonl --baseline before.jsonl

A long-lived access token (Profile -> Security -> Long-lived access tokens)
is read from --token or the BPS_TOKEN environment variable. Apart from
`survey drive` moving the vacuum, the tool only reads (/api/bps/cords,
/api/bps/read_text, entity states, and the robot position action above); it
never writes to HA.
"""
import argparse
import datetime
import email.utils
import hashlib
import json
import math
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request


# --------------------------------------------------------------------------- #
# HTTP (record)
# --------------------------------------------------------------------------- #
def _get(url, token, timeout=10):
    """GET a BPS endpoint, returning parsed JSON or None on 404/no-data."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None  # /cords 404s until a tracker has a fix
        raise
    body = body.strip()
    if not body:
        return None
    return json.loads(body)


def _fetch_scales(base, token):
    """Map floor name -> pixel-per-metre scale, from the saved layout.

    read_text returns the layout as a JSON *string* (or "" on a fresh install).
    A missing/zero scale is dropped so scoring falls back to pixel units rather
    than dividing by a bogus number.
    """
    scales = {}
    try:
        raw = _get(base + "/api/bps/read_text", token)
    except Exception as e:  # noqa: BLE001 - scale is best-effort context
        print(f"warning: could not read layout for scales: {e}", file=sys.stderr)
        return scales
    coords = raw.get("coordinates") if isinstance(raw, dict) else raw
    if isinstance(coords, str):
        coords = json.loads(coords) if coords.strip() else {}
    if not isinstance(coords, dict):
        return scales
    for floor in coords.get("floor", []) or []:
        name, scale = floor.get("name"), floor.get("scale")
        if name and isinstance(scale, (int, float)) and scale > 0:
            scales[name] = float(scale)
    return scales


def _request(method, url, token, body=None, timeout=10):
    """One HA REST call: (parsed JSON or None, response headers)."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8").strip()
            headers = dict(resp.headers.items())
    except urllib.error.HTTPError as e:
        # HA explains a refused call in the body ("Service does not support
        # responses", "Entity ... not found"); the status line alone doesn't.
        try:
            detail = json.loads(e.read().decode("utf-8") or "{}").get("message")
        except Exception:  # noqa: BLE001
            detail = None
        raise RuntimeError(f"Home Assistant answered {e.code}: {detail or e.reason}") from e
    return (json.loads(text) if text else None), headers


def clock_offset_from_date(date_header, sent, received):
    """Home Assistant's clock minus this machine's, from one response.

    BPS stamps every fix with HA's own time.time(), and a stop is marked here,
    so the two clocks have to be put on one scale. The Date header has whole
    seconds and is the floor of the server's time, hence +0.5 s; against the
    midpoint of the request that pins the offset to about a second - plenty
    next to a 30 s settle.
    """
    when = email.utils.parsedate_to_datetime(date_header).timestamp() + 0.5
    return when - (sent + received) / 2.0


def _ha_clock_offset(base, token, samples=5):
    offsets = []
    for _ in range(samples):
        sent = time.time()
        try:
            _body, headers = _request("GET", base + "/api/", token)
        except Exception:  # noqa: BLE001 - best effort; 0 is the fallback
            continue
        received = time.time()
        date = headers.get("Date") or headers.get("date")
        if not date:
            continue
        try:
            offsets.append(clock_offset_from_date(date, sent, received))
        except (TypeError, ValueError):
            continue
    return percentile(offsets, 50) if offsets else 0.0


def parse_layout(raw):
    """The layout dict, from a read_text response, a read_text dump, or a copy
    of config/.storage/bps. {} when there is none."""
    if isinstance(raw, dict) and isinstance(raw.get("data"), dict) and "floor" in raw["data"]:
        return raw["data"]
    coords = raw.get("coordinates") if isinstance(raw, dict) and "coordinates" in raw else raw
    if isinstance(coords, str):
        coords = json.loads(coords) if coords.strip() else {}
    return coords if isinstance(coords, dict) else {}


def _fetch_layout(base, token):
    try:
        return parse_layout(_get(base + "/api/bps/read_text", token))
    except Exception as e:  # noqa: BLE001 - layout is context; callers check
        print(f"warning: could not read the BPS layout: {e}", file=sys.stderr)
        return {}


def _load_layout_file(path):
    with open(path, encoding="utf-8") as fh:
        return parse_layout(json.load(fh))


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


def _distance_sensor_ids(states, prefixes):
    """{entity_id: (tracker, receiver)} for the trackers' Bermuda distance
    sensors, from a /api/states listing."""
    out = {}
    for st in states or []:
        eid = st.get("entity_id") if isinstance(st, dict) else None
        if not eid or not eid.startswith("sensor.") or "_distance_to_" not in eid:
            continue
        tracker, receiver = eid[len("sensor."):].split("_distance_to_", 1)
        if tracker in prefixes and receiver:
            out[eid] = (tracker, receiver)
    return out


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


class Recorder:
    """Polls BPS's published fixes (and optionally trackers' Bermuda distance
    sensors) into a recording file.

    `record` runs it in the foreground. `survey drive` runs it on a thread
    beside the robot, so a survey can't be run with the recording forgotten,
    and the two share one clock offset.
    """

    def __init__(self, base, token, out, interval=1.0, sensor_prefixes=None,
                 sensor_interval=5.0, say=print, offset=None):
        self.base, self.token, self.out = base, token, out
        self.interval, self.sensor_interval = interval, sensor_interval
        self.sensor_prefixes = list(sensor_prefixes or [])
        self.say = say
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.n_samples = 0
        self.fix_times = {}       # ent -> [HA epoch of each new fix]
        self.fh = None
        self.offset = offset

    def open(self):
        base, token = self.base, self.token
        self.scales = _fetch_scales(base, token)
        self.layout = layout_snapshot(_fetch_layout(base, token))
        if self.offset is None:
            self.offset = _ha_clock_offset(base, token)
        self.started = time.time()
        self.sensors = {}
        if self.sensor_prefixes:
            try:
                self.sensors = _distance_sensor_ids(_get(base + "/api/states", token),
                                                    set(self.sensor_prefixes))
            except Exception as e:  # noqa: BLE001
                print(f"warning: could not list entity states: {e}", file=sys.stderr)
            missing = set(self.sensor_prefixes) - {t for t, _r in self.sensors.values()}
            if missing:
                print(f"warning: no Bermuda distance sensors found for {sorted(missing)} "
                      "(enabled sensor.<tracker>_distance_to_<receiver> entities are needed)",
                      file=sys.stderr)
        if not self.layout["floors"]:
            print("warning: could not read the BPS layout. Fixes are still recorded, but stops "
                  "can't be scored against this recording.", file=sys.stderr)
        self.fh = open(self.out, "w", encoding="utf-8")
        self._write({
            "type": "header", "started": self.started, "url": base, "scales": self.scales,
            "layout": self.layout, "corrections_hash": corrections_hash(self.layout),
            "clock_offset": self.offset, "sensors": sorted(self.sensors),
        })
        return self

    def _write(self, rec):
        with self.lock:
            self.fh.write(json.dumps(rec) + "\n")

    def poll_once(self, last_updated, state):
        base, token = self.base, self.token
        t = time.time()
        try:
            rows = _get(base + "/api/bps/cords", token)
        except Exception as e:  # noqa: BLE001 - keep recording through blips
            print(f"  poll error: {e}", file=sys.stderr)
            rows = None
        for row in rows or []:
            ent = row.get("ent")
            upd = row.get("updated")
            if ent is None or upd is None or last_updated.get(ent) == upd:
                continue  # not a new fix for this tracker
            last_updated[ent] = upd
            self._write({
                "ent": ent, "updated": upd,
                "cords": row.get("cords"), "raw": row.get("raw"),
                "floor": row.get("floor"), "zone": row.get("zone"),
                "rms_m": row.get("rms_m"), "conf": row.get("conf"),
            })
            with self.lock:
                self.n_samples += 1
                if isinstance(upd, (int, float)):
                    self.fix_times.setdefault(ent, []).append(float(upd))
        if self.sensors and t >= state["next_sensor_poll"]:
            state["next_sensor_poll"] = t + self.sensor_interval
            for eid, (tracker, receiver) in self.sensors.items():
                try:
                    st = _get(base + "/api/states/" + eid, token)
                except Exception:  # noqa: BLE001 - one missed poll is fine
                    continue
                # The value in force when polled, stamped on HA's clock (a
                # Bermuda distance often holds for many seconds, so its own
                # last_updated says little about "now").
                self._write({"type": "sensor", "ent": tracker, "receiver": receiver,
                             "t": time.time() + self.offset, "value": sensor_metres(st)})
        with self.lock:
            self.fh.flush()
        return t

    def run(self, deadline=None, progress=False):
        """Poll until stop() or the deadline. KeyboardInterrupt propagates."""
        last_updated, state = {}, {"next_sensor_poll": 0.0}
        while not self.stop_event.is_set() and (deadline is None or time.time() < deadline):
            t = self.poll_once(last_updated, state)
            if progress and self.n_samples and self.n_samples % 30 == 0:
                print(f"  {self.n_samples} samples...", end="\r", flush=True)
            # Short slices: on Windows an Event.wait doesn't let Ctrl-C in.
            end = t + self.interval
            while not self.stop_event.is_set() and time.time() < end:
                self.stop_event.wait(min(0.25, max(0.0, end - time.time())))

    def stop(self):
        self.stop_event.set()

    def fixes_between(self, ent, t0, t1):
        """How many new fixes BPS published for `ent` between two HA times."""
        with self.lock:
            return sum(1 for t in self.fix_times.get(ent, []) if t0 <= t <= t1)

    def close(self):
        end_layout = layout_snapshot(_fetch_layout(self.base, self.token))
        end_hash = corrections_hash(end_layout) if end_layout["floors"] else None
        self._write({"type": "footer", "ended": time.time(), "corrections_hash": end_hash})
        self.fh.close()
        if end_hash is not None and self.layout["floors"] and \
                end_hash != corrections_hash(self.layout):
            print("warning: receiver corrections changed during this recording "
                  "(auto-calibration?). Stops before and after the change were not "
                  "scored under the same calibration.", file=sys.stderr)


def cmd_record(args):
    token = args.token or os.environ.get("BPS_TOKEN")
    if not token:
        print("error: pass --token or set BPS_TOKEN", file=sys.stderr)
        return 2
    rec = Recorder(args.url.rstrip("/"), token, args.out, args.interval,
                   args.sensors, args.sensor_interval).open()
    if rec.layout["auto_calibration"]:
        print("note: auto-calibration is ON, so corrections can change mid-recording. "
              "Pause it for a survey you want to compare against another.")
    deadline = rec.started + args.duration if args.duration else None
    print(f"recording -> {args.out}  (scales: {rec.scales or 'none - pixel units'})")
    if rec.sensors:
        print(f"  and {len(rec.sensors)} distance sensors every {args.sensor_interval:g}s")
    print("Ctrl-C to stop." if not deadline else f"stops after {args.duration}s.")
    try:
        rec.run(deadline, progress=True)
    except KeyboardInterrupt:
        print("\nstopped.")
    rec.close()
    print(f"done: {rec.n_samples} deduped samples over "
          f"{time.time() - rec.started:.0f}s -> {args.out}")
    return 0


# --------------------------------------------------------------------------- #
# Scoring (pure functions - unit tested)
# --------------------------------------------------------------------------- #
def load_recording(path):
    """Return (header, {ent: [sample, ...]}) from a JSONL recording.

    Tolerant of a partial final line and rows missing `ent`: a recording ended
    by anything other than a clean Ctrl-C (terminal closed, SIGKILL, disk full
    mid-flush) leaves a truncated last line, and one bad line must not throw
    away an otherwise-usable long recording. Malformed lines are skipped with a
    warning rather than aborting the score.
    """
    header, by_ent, _sensors, _footer = load_recording_full(path)
    return header, by_ent


def load_recording_full(path):
    """(header, {ent: [fix]}, {ent: [sensor row]}, footer) from a recording."""
    header, by_ent, sensors, footer = {}, {}, {}, {}
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                print(f"warning: skipping malformed line {lineno} in {path}", file=sys.stderr)
                continue
            if not isinstance(rec, dict):
                continue
            kind = rec.get("type")
            if kind == "header":
                header = rec
                continue
            if kind == "footer":
                footer = rec
                continue
            if rec.get("ent") is None:
                continue  # not a scorable sample
            if kind == "sensor":
                sensors.setdefault(rec["ent"], []).append(rec)
                continue
            by_ent.setdefault(rec["ent"], []).append(rec)
    return header, by_ent, sensors, footer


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


def _polyline_dist(p, waypoints):
    """Min distance from p to a polyline given as [(x, y), ...]."""
    if len(waypoints) == 1:
        return math.hypot(p[0] - waypoints[0][0], p[1] - waypoints[0][1])
    return min(_point_seg_dist(p, waypoints[i], waypoints[i + 1])
               for i in range(len(waypoints) - 1))


def _series_metrics(points, floors, scale, truth=None, waypoints=None):
    """Metrics for one coordinate series (either published `cords` or `raw`).

    points  : [(x, y), ...] in pixels (samples with no coord are pre-filtered)
    floors  : parallel list of floor names, to skip cross-floor step pairs
    scale   : px per metre for unit conversion (1.0 => report in pixels)
    """
    out = {"n": len(points), "units": "m" if scale != 1.0 else "px"}
    if not points:
        return out

    # Jumpiness: consecutive step lengths, skipping cross-floor jumps (a floor
    # change is not a planar step and would swamp the distribution).
    steps = [math.hypot(points[i][0] - points[i - 1][0],
                        points[i][1] - points[i - 1][1]) / scale
             for i in range(1, len(points)) if floors[i] == floors[i - 1]]
    if steps:
        out["step_median"] = percentile(steps, 50)
        out["step_p95"] = percentile(steps, 95)
        out["step_max"] = max(steps)

    # Stationary scatter: spread about the centroid (needs no ground truth).
    cx = sum(p[0] for p in points) / len(points)
    cy = sum(p[1] for p in points) / len(points)
    radial = [math.hypot(p[0] - cx, p[1] - cy) / scale for p in points]
    out["cep50"] = percentile(radial, 50)
    out["cep95"] = percentile(radial, 95)
    out["centroid_px"] = [round(cx, 2), round(cy, 2)]
    if truth is not None:
        out["bias"] = math.hypot(cx - truth[0], cy - truth[1]) / scale

    # Walk: cross-track error vs. an intended path polyline (pixels in).
    if waypoints:
        ct = [_polyline_dist(p, waypoints) / scale for p in points]
        out["crosstrack_rms"] = math.sqrt(sum(d * d for d in ct) / len(ct))
        out["crosstrack_p95"] = percentile(ct, 95)
    return out


def score_entity(samples, scales, truth=None, waypoints=None):
    """Full metric set for one tracker's samples (both cords and raw)."""
    samples = sorted(samples, key=_ts)
    floors = [s.get("floor") for s in samples]

    # Representative scale = the most-sampled floor's scale; pixel units if
    # unknown so we never divide by a made-up number.
    counts = {}
    for f in floors:
        counts[f] = counts.get(f, 0) + 1
    main_floor = max(counts, key=counts.get) if counts else None
    scale = scales.get(main_floor, 1.0) if scales else 1.0

    def _series(key):
        pts, fls = [], []
        for s in samples:
            c = s.get(key)
            if isinstance(c, (list, tuple)) and len(c) >= 2 \
                    and c[0] is not None and c[1] is not None:
                pts.append((float(c[0]), float(c[1])))
                fls.append(s.get("floor"))
        return _series_metrics(pts, fls, scale, truth, waypoints)

    rms = [s["rms_m"] for s in samples if isinstance(s.get("rms_m"), (int, float))]
    conf = [s["conf"] for s in samples if isinstance(s.get("conf"), (int, float))]
    floor_flaps = sum(1 for i in range(1, len(floors)) if floors[i] != floors[i - 1])
    zones = [s.get("zone") for s in samples]
    zone_flaps = sum(1 for i in range(1, len(zones)) if zones[i] != zones[i - 1])

    return {
        "n": len(samples),
        "main_floor": main_floor,
        "scale_px_per_m": scale,
        "duration_s": round(_ts(samples[-1]) - _ts(samples[0]), 1) if samples else 0,
        "floor_flaps": floor_flaps,
        "zone_flaps": zone_flaps,
        "rms_m_mean": round(sum(rms) / len(rms), 3) if rms else None,
        "conf_mean": round(sum(conf) / len(conf), 3) if conf else None,
        "published": _series("cords"),
        "raw": _series("raw"),
    }


def score_recording(path, truth=None, waypoints=None):
    header, by_ent = load_recording(path)
    scales = header.get("scales", {})
    return {ent: score_entity(s, scales, truth, waypoints)
            for ent, s in by_ent.items()}


def selftest_stats(data):
    """Aggregate a /api/bps/selftest response into headline accuracy numbers.

    Errors are already in metres (the backend divides by each floor's scale).
    """
    recv = data.get("receivers", []) if isinstance(data, dict) else []
    counts = data.get("counts", {}) if isinstance(data, dict) else {}
    errors = [r["error_m"] for r in recv if isinstance(r.get("error_m"), (int, float))]
    out = {
        "placed": counts.get("placed"),
        "solved": len(errors),
        "unsolved": counts.get("unsolved", len(data.get("unsolved", []) or []) if isinstance(data, dict) else 0),
    }
    if errors:
        out["cep50"] = percentile(errors, 50)
        out["cep95"] = percentile(errors, 95)
        out["mean"] = sum(errors) / len(errors)
        out["max"] = max(errors)
        worst = max((r for r in recv if isinstance(r.get("error_m"), (int, float))),
                    key=lambda r: r["error_m"])
        out["worst"] = {"entity": worst.get("entity"), "error_m": worst.get("error_m"),
                       "floor": worst.get("floor")}
    floors = {}
    for r in recv:
        if isinstance(r.get("error_m"), (int, float)):
            floors.setdefault(r.get("floor"), []).append(r["error_m"])
    out["per_floor"] = {
        f: {"solved": len(es), "cep50": percentile(es, 50), "cep95": percentile(es, 95)}
        for f, es in floors.items()
    }
    return out


# --------------------------------------------------------------------------- #
# Robot ground truth: registration (pure - unit tested)
# --------------------------------------------------------------------------- #
# Registration gates. Room-box centres and drawn zones never agree exactly
# (the robot's rooms stop at furniture, a drawn zone often runs to the wall),
# so these are about catching a WRONG match, not demanding a perfect one.
REG_MAX_RMS_M = 0.75
REG_MAX_LOO_M = 1.5
REG_SCALE_TOL = 0.10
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


def robot_rooms(rooms):
    """[{name, box: (x0, y0, x1, y1)}] from roborock_custom_map's `rooms`
    attribute - a dict keyed by segment (or a list) of x0/y0/x1/y1 boxes in
    the robot's own millimetres. Unnamed or malformed rooms are dropped."""
    values = rooms.values() if isinstance(rooms, dict) else (rooms or [])
    out = []
    for r in values:
        if not isinstance(r, dict) or not r.get("name"):
            continue
        try:
            box = tuple(float(r[k]) for k in ("x0", "y0", "x1", "y1"))
        except (KeyError, TypeError, ValueError):
            continue
        if all(math.isfinite(v) for v in box):
            out.append({"name": r["name"], "box": box})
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


def fit_similarity(pairs, flip=True, scale=None):
    """Weighted least-squares px = a*z + b, z the robot point as a complex number.

    a carries rotation and scale (px per mm), b the shift. With `scale` given
    (px per mm), |a| is held there and only the rotation is fitted - one
    unknown fewer when the floor's own scale is trusted. Needs two distinct
    points; returns None otherwise.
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
    if den <= 0 or abs(num) == 0:
        return None
    a = num / den
    if scale is not None:
        a = scale * num / abs(num)
    b = pm - a * zm
    return {"a": [a.real, a.imag], "b": [b.real, b.imag], "flip": bool(flip)}


def apply_registration(reg, mm):
    """Robot millimetres -> floor-plan pixels."""
    a = complex(reg["a"][0], reg["a"][1])
    b = complex(reg["b"][0], reg["b"][1])
    p = a * _robot_complex(mm, reg["flip"]) + b
    return (p.real, p.imag)


def registration_report(pairs, floor_scale, flip=True, scale=None):
    """Fit, then judge the fit: residual per pair (m), RMS, leave-one-out
    error per pair (refit without it, predict it), fitted scale against the
    floor's, and rotation. Leave-one-out is what catches a mismatched room:
    with it left out, the others put it somewhere else entirely."""
    reg = fit_similarity(pairs, flip, scale)
    if reg is None:
        return None
    s = floor_scale or 1.0
    rows = []
    for i, p in enumerate(pairs):
        pred = apply_registration(reg, p["mm"])
        resid = math.hypot(pred[0] - p["px"][0], pred[1] - p["px"][1]) / s
        loo = None
        if len(pairs) >= 4:
            sub = fit_similarity(pairs[:i] + pairs[i + 1:], flip, scale)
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
                          fixed_scale=False):
    """Plain-language reasons not to trust a registration; [] when it holds."""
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
    if mirrored is not None and mirrored["rms_m"] < 0.5 * report["rms_m"]:
        problems.append("a MIRRORED fit matches far better: is the floor plan image flipped?")
    return problems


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

    def errors(key):
        out = []
        for f in on_floor:
            c = f.get(key)
            if isinstance(c, (list, tuple)) and len(c) >= 2 \
                    and isinstance(c[0], (int, float)) and isinstance(c[1], (int, float)):
                out.append(math.hypot(c[0] - truth[0], c[1] - truth[1]) / scale)
        return out

    pub, raw = errors("cords"), errors("raw")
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
        "receivers": {},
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


def stop_from_reads(read_a, read_b, max_move_m=STOP_MAX_MOVE_M):
    """(truth_mm, moved_m, valid) from the robot's position at both ends of a
    stop, in its own millimetres. A robot that moved more than max_move_m in
    between was not parked, and its stop says nothing about one place."""
    moved = math.hypot(read_b[0] - read_a[0], read_b[1] - read_a[1]) / 1000.0
    truth = ((read_a[0] + read_b[0]) / 2.0, (read_a[1] + read_b[1]) / 2.0)
    return truth, moved, moved <= max_move_m


# --------------------------------------------------------------------------- #
# Scoring (CLI / reporting)
# --------------------------------------------------------------------------- #
_SERIES_KEYS = [
    ("step_median", "step median"), ("step_p95", "step p95"),
    ("step_max", "step max"), ("cep50", "CEP50"), ("cep95", "CEP95"),
    ("bias", "bias"), ("crosstrack_rms", "crosstrack rms"),
    ("crosstrack_p95", "crosstrack p95"),
]


def _fmt(v):
    return f"{v:.3f}" if isinstance(v, (int, float)) and not math.isnan(v) else "-"


def _print_series(title, series, base_series=None):
    unit = series.get("units", "")
    print(f"    {title} ({series.get('n', 0)} pts, {unit}):")
    for key, label in _SERIES_KEYS:
        if key not in series:
            continue
        cur = series[key]
        line = f"      {label:<16} {_fmt(cur)}"
        if base_series and key in base_series:
            delta = cur - base_series[key]
            arrow = "improved" if delta < 0 else "worse" if delta > 0 else "same"
            line += f"   (baseline {_fmt(base_series[key])}, {delta:+.3f} {arrow})"
        print(line)


def cmd_score(args):
    if getattr(args, "stops", None):
        return _cmd_score_stops(args)
    truth = None
    if args.truth:
        try:
            parts = [float(v) for v in args.truth.split(",")]
        except ValueError:
            print("error: --truth must be 'x,y' numbers in pixels", file=sys.stderr)
            return 2
        if len(parts) != 2:
            print("error: --truth must be exactly two values, 'x,y'", file=sys.stderr)
            return 2
        truth = (parts[0], parts[1])
    waypoints = None
    if args.waypoints:
        with open(args.waypoints, encoding="utf-8") as fh:
            wp = json.load(fh)
        try:
            waypoints = [(float(p["x"]), float(p["y"])) for p in wp]
        except (KeyError, TypeError, ValueError):
            print('error: --waypoints must be a JSON list of {"x":num,"y":num}', file=sys.stderr)
            return 2
        if not waypoints:
            print("error: --waypoints file has no points", file=sys.stderr)
            return 2

    result = score_recording(args.file, truth, waypoints)
    baseline = score_recording(args.baseline, truth, waypoints) if args.baseline else {}

    if args.json:
        print(json.dumps({"file": result, "baseline": baseline}, indent=2))
        return 0

    if not result:
        print("no tracker samples in recording.")
        return 0

    for ent, m in result.items():
        b = baseline.get(ent, {})
        print(f"\n=== {ent} ===")
        print(f"  samples={m['n']}  duration={m['duration_s']}s  "
              f"floor={m['main_floor']}  scale={m['scale_px_per_m']} px/m")
        print(f"  floor flaps={m['floor_flaps']}  zone flaps={m['zone_flaps']}  "
              f"rms_m(mean)={m['rms_m_mean']}  conf(mean)={m['conf_mean']}")
        if truth:
            print(f"  truth=({truth[0]}, {truth[1]}) px")
        _print_series("published (filtered+snapped)", m["published"], b.get("published"))
        _print_series("raw (pre-Kalman)", m["raw"], b.get("raw"))
    print("\nLower is better for every metric. Watch step p95 (jumpiness) and "
          "CEP95 (precision); guard walk-lag by re-recording a walk, not only a park.")
    return 0


def _print_selftest(s, base=None):
    print("\nReceiver self-localization (leave-one-out, ground-truthed):")
    print(f"  solved {s['solved']}/{s.get('placed')} placed   unsolved={s['unsolved']}")
    if not s["solved"]:
        print("  no receivers solvable (each needs >=3 others hearing it, with samples).")
        return
    for key, label in [("cep50", "CEP50"), ("cep95", "CEP95"), ("mean", "mean"), ("max", "max")]:
        line = f"  {label:<8} {s[key]:.3f} m"
        if base and key in base:
            d = s[key] - base[key]
            arrow = "improved" if d < 0 else "worse" if d > 0 else "same"
            line += f"   (baseline {base[key]:.3f}, {d:+.3f} {arrow})"
        print(line)
    w = s.get("worst") or {}
    print(f"  worst: {w.get('entity')} @ {w.get('error_m')} m ({w.get('floor')})")
    if len(s.get("per_floor", {})) > 1:
        for f, fs in s["per_floor"].items():
            print(f"    floor {f}: solved {fs['solved']}  CEP50 {fs['cep50']:.3f}  CEP95 {fs['cep95']:.3f} m")
    print("  (Measures the solver + calibration, not jumpiness; optimistic vs a real tracker.)")


def cmd_selftest(args):
    token = args.token or os.environ.get("BPS_TOKEN")
    if not token:
        print("error: pass --token or set BPS_TOKEN", file=sys.stderr)
        return 2
    data = _get(args.url.rstrip("/") + "/api/bps/selftest", token)
    if data is None:
        print("no self-test data (empty layout, or the endpoint returned nothing).", file=sys.stderr)
        return 1
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        print(f"raw self-test written to {args.out}")
    stats = selftest_stats(data)
    baseline = None
    if args.baseline:
        with open(args.baseline, encoding="utf-8") as fh:
            baseline = selftest_stats(json.load(fh))
    if args.json:
        print(json.dumps({"stats": stats, "baseline": baseline}, indent=2))
        return 0
    _print_selftest(stats, baseline)
    return 0


# --------------------------------------------------------------------------- #
# Robot ground truth (CLI)
# --------------------------------------------------------------------------- #
DEFAULT_POSITION_SERVICE = "roborock.get_vacuum_current_position"


def _token(args):
    token = getattr(args, "token", None) or os.environ.get("BPS_TOKEN")
    if not token:
        print("error: pass --token or set BPS_TOKEN", file=sys.stderr)
    return token


def _robot_position(base, token, vacuum, service=DEFAULT_POSITION_SERVICE, timeout=45):
    """(x, y) in the robot's millimetres, from the position action.

    The action is a read: it fetches the robot's map over the cloud (several
    seconds) and returns where the robot stands. It returns no time and no
    heading, which is why stops are bracketed by two reads.
    """
    domain, _, name = service.partition(".")
    body, _headers = _request(
        "POST", f"{base}/api/services/{domain}/{name}?return_response", token,
        {"entity_id": vacuum}, timeout)
    resp = (body or {}).get("service_response") if isinstance(body, dict) else None
    resp = resp or {}
    pos = resp.get(vacuum)
    if pos is None and len(resp) == 1:
        pos = next(iter(resp.values()))
    if not isinstance(pos, dict) or not isinstance(pos.get("x"), (int, float)) \
            or not isinstance(pos.get("y"), (int, float)):
        raise RuntimeError(f"{service} returned no position for {vacuum}: {resp!r}")
    return (float(pos["x"]), float(pos["y"]))


def _pick_floor(snapshot, wanted):
    floors = snapshot.get("floors") or {}
    if wanted:
        return wanted if wanted in floors else None
    return next(iter(floors)) if len(floors) == 1 else None


def _rooms_from_file(path):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and isinstance(data.get("attributes"), dict):
        data = data["attributes"]
    if isinstance(data, dict) and "rooms" in data:
        data = data["rooms"]
    return data


def _parse_pin(text):
    """'robot_x,robot_y=px_x,px_y' -> {"mm": ..., "px": ...}."""
    left, _, right = text.partition("=")
    mm = [float(v) for v in left.split(",")]
    px = [float(v) for v in right.split(",")]
    if len(mm) != 2 or len(px) != 2:
        raise ValueError(text)
    return {"name": f"pin {text}", "mm": tuple(mm), "px": tuple(px), "weight": 4.0}


def cmd_register(args):
    token = None
    if args.layout_file:
        layout = _load_layout_file(args.layout_file)
    else:
        token = _token(args)
        if not token or not args.url:
            print("error: pass --url (and a token), or --layout-file", file=sys.stderr)
            return 2
        layout = _fetch_layout(args.url.rstrip("/"), token)
    snap = layout_snapshot(layout)
    floor = _pick_floor(snap, args.floor)
    if floor is None:
        print(f"error: pick a floor with --floor (floors: {sorted(snap['floors'])})", file=sys.stderr)
        return 2
    info = snap["floors"][floor]
    if not info["scale"]:
        print(f"error: floor '{floor}' has no scale set; set it in the BPS panel first.", file=sys.stderr)
        return 2

    if args.rooms_file:
        rooms = _rooms_from_file(args.rooms_file)
    else:
        if not args.map_entity:
            print("error: pass --map-entity (the roborock_custom_map image) or --rooms-file", file=sys.stderr)
            return 2
        token = token or _token(args)
        if not token or not args.url:
            return 2
        state = _get(args.url.rstrip("/") + "/api/states/" + args.map_entity, token) or {}
        rooms = (state.get("attributes") or {}).get("rooms")
        if not rooms:
            print(f"error: {args.map_entity} has no `rooms` attribute (is it the roborock_custom_map "
                  "image entity, and does the robot have named rooms?)", file=sys.stderr)
            return 1

    aliases = {}
    for a in args.alias or []:
        robot_name, _, zone_name = a.partition("=")
        if robot_name and zone_name:
            aliases[robot_name] = zone_name
    try:
        pins = [_parse_pin(p) for p in args.pin or []]
    except ValueError as e:
        print(f"error: --pin must be 'robot_x,robot_y=px_x,px_y', got {e}", file=sys.stderr)
        return 2
    fixed = info["scale"] / 1000.0 if args.fix_scale else None

    best = None
    for zone_point in ("bbox", "centroid"):
        pairs, unmatched, unmatched_zones = match_rooms(rooms, info["zones"], aliases, zone_point)
        report = registration_report(pairs + pins, info["scale"], True, fixed)
        if report is not None and (best is None or report["rms_m"] < best[0]["rms_m"]):
            best = (report, zone_point, pairs, unmatched, unmatched_zones)
    if best is None:
        pairs, unmatched, unmatched_zones = match_rooms(rooms, info["zones"], aliases)
        print(f"matched {len(pairs)} rooms; robot rooms without a zone: {unmatched}; "
              f"zones without a robot room: {unmatched_zones}", file=sys.stderr)
        print("error: need at least 2 matched rooms (use --alias 'Robot name=Zone name')", file=sys.stderr)
        return 1
    report, zone_point, pairs, unmatched, unmatched_zones = best
    mirrored = registration_report(pairs + pins, info["scale"], False, fixed)
    problems = registration_problems(report, mirrored, args.max_rms, args.max_loo,
                                     args.scale_tol, fixed_scale=bool(fixed))

    print(f"floor '{floor}': {len(pairs)} rooms matched (zone {zone_point} centres), {len(pins)} pins")
    print(f"  {'room':<20} {'fit error':>10} {'left out':>10}")
    for p in report["pairs"]:
        loo = f"{p['loo_m']:.2f} m" if p["loo_m"] is not None else "-"
        print(f"  {p['name']:<20} {p['residual_m']:>8.2f} m {loo:>10}")
    print(f"  RMS {report['rms_m']:.2f} m, rotation {report['rotation_deg']:.1f} deg, "
          f"scale {report['px_per_m']:.1f} px/m (floor says {info['scale']:.1f})")
    if unmatched:
        print(f"  robot rooms with no zone of that name: {', '.join(unmatched)}")
    if unmatched_zones:
        print(f"  zones with no robot room of that name: {', '.join(unmatched_zones)}")
    if problems:
        print("\nThis registration doesn't hold up:")
        for p in problems:
            print(f"  - {p}")
        if not args.force:
            print("Nothing written. Fix the match (--alias, --pin), or --force to keep it anyway.")
            return 1
    out = {"version": 1, "created": time.time(), "floor": floor, "floor_scale": info["scale"],
           "map_entity": args.map_entity, "zone_point": zone_point,
           "fixed_scale": bool(fixed), "problems": problems, **report}
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2)
    print(f"\nregistration written to {args.out}")
    print("Re-run this if the robot ever re-maps the house: its millimetres move with the map.")
    return 0


def cmd_where(args):
    token = _token(args)
    if not token:
        return 2
    base = args.url.rstrip("/")
    try:
        mm = _robot_position(base, token, args.robot, args.position_service)
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"robot at x={mm[0]:.0f} y={mm[1]:.0f} mm (its own map)")
    if args.reg:
        with open(args.reg, encoding="utf-8") as fh:
            reg = json.load(fh)
        px = apply_registration(reg, mm)
        info = layout_snapshot(_fetch_layout(base, token))["floors"].get(reg["floor"]) or {}
        zone = zone_for_point(info.get("zones") or [], px)
        print(f"  -> BPS floor '{reg['floor']}' at ({px[0]:.0f}, {px[1]:.0f}) px, zone {zone}")
    return 0


def _parse_place(text, receivers):
    """A manual stop's place: 'x,y' pixels, or a receiver id (stand under it)."""
    text = text.strip()
    if text in receivers:
        return (receivers[text]["x"], receivers[text]["y"]), "receiver"
    parts = [p for p in text.replace(" ", "").split(",") if p]
    if len(parts) == 2:
        try:
            return (float(parts[0]), float(parts[1])), "manual"
        except ValueError:
            pass
    return None, None


def _height_note(tracker, height, tracker_heights):
    """A warning when BPS projects this tracker's readings for a different
    carry height than the one it is being marked at, else None."""
    bps = (tracker_heights or {}).get(tracker)
    bps = bps if isinstance(bps, (int, float)) else DEFAULT_TRACKER_HEIGHT_M
    if abs(bps - height) <= 0.2:
        return None
    return (f"note: BPS assumes {tracker} is carried at {bps:g} m, but it is being marked at "
            f"{height:g} m. Set its Tracker height in the panel (and Save) first, or BPS "
            "projects its readings for the wrong height and the scores show that.")


def next_stop_number(stops):
    """1 + the highest numeric label already in a stops file, so a second
    session appending to the same file doesn't reuse "1", "2", ..."""
    numbers = [int(s["label"]) for s in stops
               if isinstance(s.get("label"), str) and s["label"].isdigit()]
    return max(numbers) + 1 if numbers else 1


def mark_session(opts, floor, floor_info, reg, read_robot, ha_now, ask, emit, say=print,
                 start=1, tracker_heights=None):
    """Mark stops interactively. Pure apart from the callables, so it can be
    driven by a test: read_robot() -> (x, y) mm, ha_now() -> HA epoch,
    ask(prompt) -> str, emit(record).

    The default label only moves on when a stop is kept, so a stop thrown
    out (the robot moved, a read failed) is simply redone under the same
    label - which is what pairs it with the same spot in another run.
    """
    settle = getattr(opts, "settle", STOP_SETTLE_S)
    robot_height = opts.height if opts.height is not None else 0.1
    manual_height = opts.height if opts.height is not None else DEFAULT_TRACKER_HEIGHT_M
    for tracker, height in ((opts.tracker, robot_height if read_robot else manual_height),
                            (opts.then, opts.then_height)):
        note = _height_note(tracker, height, tracker_heights) if tracker else None
        if note:
            say(note)

    def short(seconds):
        if seconds < settle + 15:
            say(f"  note: only {max(0.0, seconds - settle):.0f} s of that counts after the "
                f"{settle:.0f} s settle; longer stops score better.")

    number = start
    while True:
        prompt = ("\nPark the robot, wait until it has stopped. " if read_robot else "\n")
        label = ask(f"{prompt}Stop label (Enter = {number}, q = quit): ").strip()
        if label.lower() in ("q", "quit", "exit"):
            break
        default = not label
        label = label or str(number)
        if read_robot:
            try:
                a = read_robot()
            except Exception as e:  # noqa: BLE001
                say(f"  could not read the robot: {e}")
                continue
            t0 = ha_now()
            px_a = apply_registration(reg, a)
            say(f"  robot at {a[0]:.0f},{a[1]:.0f} mm -> ({px_a[0]:.0f}, {px_a[1]:.0f}) px, "
                f"{zone_for_point(floor_info.get('zones') or [], px_a)}. Listening; give it "
                f"at least {settle + 30:.0f} s.")
            ask("  Press Enter to end this stop... ")
            t1 = ha_now()
            try:
                b = read_robot()
            except Exception as e:  # noqa: BLE001
                say(f"  could not read the robot at the end ({e}): not kept, redo it.")
                emit({"type": "stop", "label": label, "tracker": opts.tracker, "floor": floor,
                      "t0": t0, "t1": t1, "source": "robot", "valid": False,
                      "reason": "no position at the end", "robot_mm_a": list(a)})
                continue
            truth_mm, moved, valid = stop_from_reads(a, b)
            truth_px = apply_registration(reg, truth_mm)
            stop = {"type": "stop", "label": label, "tracker": opts.tracker, "floor": floor,
                    "truth_px": list(truth_px), "height_m": robot_height, "t0": t0, "t1": t1,
                    "source": "robot", "robot_mm_a": list(a), "robot_mm_b": list(b),
                    "moved_m": round(moved, 3), "valid": valid,
                    "reason": None if valid else f"robot moved {moved:.2f} m during the stop"}
            emit(stop)
            say(f"  {'kept' if valid else 'NOT kept: ' + stop['reason'] + ', redo it'}  ({t1 - t0:.0f} s)")
            if not valid:
                continue
            short(t1 - t0)
            if opts.then:
                ask(f"  Now hold {opts.then} about {opts.then_height:g} m above the robot. "
                    "Enter to start... ")
                t0b = ha_now()
                ask("  Enter to end... ")
                t1b = ha_now()
                still = None
                try:
                    c = read_robot()
                    still = math.hypot(c[0] - truth_mm[0], c[1] - truth_mm[1]) / 1000.0
                except Exception:  # noqa: BLE001 - the robot read is a check only
                    pass
                ok = still is None or still <= STOP_MAX_MOVE_M
                emit({"type": "stop", "label": label, "tracker": opts.then, "floor": floor,
                      "truth_px": list(truth_px), "height_m": opts.then_height,
                      "t0": t0b, "t1": t1b, "source": "over-robot", "valid": ok,
                      "reason": None if ok else f"robot moved {still:.2f} m meanwhile"})
                say(f"  {opts.then}: {'kept' if ok else 'NOT kept, the robot moved'}  ({t1b - t0b:.0f} s)")
                if ok:
                    short(t1b - t0b)
        else:
            truth_px, source = _parse_place(
                ask("  Where? 'x,y' in floor-plan px, or a receiver id to stand under: "),
                floor_info.get("receivers") or {})
            if truth_px is None:
                say("  not understood; give 'x,y' or a receiver id.")
                continue
            ask(f"  Hold {opts.tracker} there at about {manual_height:g} m. Enter to start... ")
            t0 = ha_now()
            ask("  Enter to end... ")
            t1 = ha_now()
            emit({"type": "stop", "label": label, "tracker": opts.tracker, "floor": floor,
                  "truth_px": list(truth_px), "height_m": manual_height, "t0": t0, "t1": t1,
                  "source": source, "valid": True, "reason": None})
            say(f"  kept ({t1 - t0:.0f} s)")
            short(t1 - t0)
        if default:
            number += 1
        elif label.isdigit():
            number = max(number, int(label) + 1)
    return 0


def cmd_mark(args):
    token = _token(args)
    if not token:
        return 2
    base = args.url.rstrip("/")
    reg = None
    if args.robot:
        if not args.reg:
            print("error: --robot needs --reg (from `register`)", file=sys.stderr)
            return 2
        with open(args.reg, encoding="utf-8") as fh:
            reg = json.load(fh)
    layout = _fetch_layout(base, token)
    snap = layout_snapshot(layout)
    floor = reg["floor"] if reg else _pick_floor(snap, args.floor)
    info = snap["floors"].get(floor) if floor else None
    if info is None:
        print(f"error: floor not found (floors: {sorted(snap['floors'])}); pass --floor", file=sys.stderr)
        return 2
    try:
        live = {row.get("ent") for row in (_get(base + "/api/bps/cords", token) or [])}
    except Exception:  # noqa: BLE001 - a check only
        live = set()
    for tracker in (args.tracker, args.then):
        if tracker and live and tracker not in live:
            print(f"warning: BPS has no position for '{tracker}' right now (it has: "
                  f"{', '.join(sorted(t for t in live if t))}). The tracker id is the part "
                  "before _distance_to_ in its Bermuda sensors.", file=sys.stderr)
    start = next_stop_number(load_stops(args.out)) if os.path.exists(args.out) else 1
    offset = _ha_clock_offset(base, token)
    read_robot = None
    if args.robot:
        def read_robot():
            return _robot_position(base, token, args.robot, args.position_service)
    with open(args.out, "a", encoding="utf-8") as fh:
        def emit(rec):
            fh.write(json.dumps(rec) + "\n")
            fh.flush()
        emit({"type": "stops-header", "started": time.time(), "url": base, "floor": floor,
              "robot": args.robot, "clock_offset": offset, "registration": reg})
        print(f"marking stops -> {args.out}  (floor '{floor}', HA clock {offset:+.1f} s from here)")
        print("Keep `record` running in another terminal for the whole session.")
        try:
            return mark_session(args, floor, info, reg, read_robot,
                                lambda: time.time() + offset, input, emit,
                                start=start, tracker_heights=snap["tracker_heights"])
        except (KeyboardInterrupt, EOFError):
            print("\nstopped.")
            return 0


# --------------------------------------------------------------------------- #
# Robot survey: the robot drives itself to planned spots (go-to)
# --------------------------------------------------------------------------- #
# Everything else in this tool only reads. `survey drive` is the exception: it
# commands the vacuum (go-to, stop, return to base), and nothing else. It never
# sends vacuum.start, which with no job running starts a full clean.
SURVEY_SPACING_M = 1.5
SURVEY_EDGE_MARGIN_M = 0.75    # from a zone's edges: walls, doorways, the next room
SURVEY_BOX_MARGIN_MM = 300     # inside the robot's own box for the room
SURVEY_PER_ROOM = 2
SURVEY_DWELL_S = 90.0          # STOP_SETTLE_S of it settles, the rest counts
SURVEY_MIN_BATTERY = 60
SURVEY_HOME_BATTERY = 35
SURVEY_MAX_MINUTES = 90
SURVEY_READ_GAP_S = 20.0       # each position read is a cloud map fetch
SURVEY_POLL_S = 3.0
SURVEY_DEPART_S = 75.0
SURVEY_ARRIVE_HOLD_S = 10.0    # mid-job the robot can show idle for ~6 s
SURVEY_MIN_FIXES = 3           # fixes BPS must publish during a stop: is the tag heard?
SURVEY_FRAME_TOL_M = 0.3       # the robot's map moved: register again

# Values of the Roborock status sensor (python-roborock RoborockStateCode).
# The vacuum entity can't be used: it reads "cleaning" during a go-to.
ROBOT_DOCKED = {"charging", "charging_complete"}
ROBOT_DOCK_BUSY = {"emptying_the_bin", "washing_the_mop", "going_to_wash_the_mop",
                   "air_drying_stopping", "attaching_the_mop", "detaching_the_mop",
                   "updating", "back_to_dock_washing_duster"}
ROBOT_TRAVEL = {"going_to_target", "starting"}
ROBOT_STOPPED = {"idle", "charger_disconnected"}
# "paused" is deliberately in no set: the survey never pauses the robot, so a
# pause is a person (button, app) or the robot after a short error. Either
# way it's not ours to drive on from - _classify makes it a takeover.
ROBOT_FAULT = {"error", "charging_problem", "device_offline", "locked", "shutting_down",
               "unknown"}


class SurveyAbort(Exception):
    """Ends a survey. kind "fault" (the robot reports a problem: a person has
    to look) and "takeover" (someone else is driving it) send nothing more;
    "stopped" sends the robot home."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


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
                 step_m=0.25):
    """Pick go-to targets, room by room.

    For each room the registration matched, a candidate is a point inside the
    BPS zone, at least edge_margin_m from its edges (walls, doorways, the room
    next door), that also falls inside the robot's own box for that room. The
    deepest one comes first, then the one farthest from those already chosen,
    while it is at least spacing_m away. Room boxes and zones know nothing
    about furniture: the plan is a proposal for a person to look at, and a
    stop's truth is always where the robot actually stopped.

    Returns (targets, skipped): targets carry a stable label (zone-1, zone-2)
    so a second run pairs with the first.
    """
    scale = floor_info["scale"]
    zones = {z["name"]: z for z in floor_info.get("zones") or [] if not z.get("no_go")}
    boxes = {r["name"]: r["box"] for r in robot_rooms(rooms)}
    targets, skipped = [], []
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
        chosen = [cands[0]]
        while len(chosen) < per_room:
            best = max(cands, key=lambda c: min(math.hypot(c[1][0] - k[1][0], c[1][1] - k[1][1])
                                                for k in chosen))
            far = min(math.hypot(best[1][0] - k[1][0], best[1][1] - k[1][1]) for k in chosen) / scale
            if far < spacing_m:
                break
            chosen.append(best)
        for i, (edge, pt, mm) in enumerate(chosen, 1):
            targets.append({"label": f"{_slug(name)}-{i}", "zone": name, "room": pair["room"],
                            "px": [round(pt[0], 1), round(pt[1], 1)],
                            "mm": [int(round(mm[0])), int(round(mm[1]))],
                            "edge_m": round(edge, 2)})
    return targets, skipped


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


def plan_svg(floor_info, targets, dock_px=None):
    """A picture of the plan in floor-plan pixels, to look at before driving:
    zones, receivers, the dock, and the numbered spots in driving order."""
    pts = [p for z in floor_info.get("zones") or [] for p in z.get("cords") or []]
    pts += [(r["x"], r["y"]) for r in (floor_info.get("receivers") or {}).values()]
    pts += [tuple(t["px"]) for t in targets] + ([tuple(dock_px)] if dock_px else [])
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


def robot_entities(vacuum):
    """The Roborock entities a survey watches, named after the vacuum entity."""
    oid = vacuum.split(".", 1)[1]
    return {"status": f"sensor.{oid}_status", "battery": f"sensor.{oid}_battery",
            "error": f"sensor.{oid}_vacuum_error", "dock_error": f"sensor.{oid}_dock_dock_error",
            "cleaning": f"binary_sensor.{oid}_cleaning",
            "mop_drying": f"binary_sensor.{oid}_dock_mop_drying"}


class RobotLink:
    """The survey's only line to the robot, over HA's REST API."""

    def __init__(self, base, token, vacuum, offset=0.0, service=DEFAULT_POSITION_SERVICE):
        self.base, self.token, self.vacuum = base, token, vacuum
        self.offset, self.service = offset, service
        self.entities = robot_entities(vacuum)
        self._last_read = None

    def now(self):
        return time.time()

    def ha_now(self):
        return time.time() + self.offset

    def sleep(self, seconds):
        time.sleep(seconds)

    def state(self, key):
        """An entity's state string, or None when it doesn't exist."""
        try:
            st = _get(self.base + "/api/states/" + self.entities[key], self.token)
        except Exception:  # noqa: BLE001 - one missed poll is not a verdict
            return "unreachable"
        return (st or {}).get("state")

    def battery(self):
        return _state_number(self.state("battery"))

    def position(self):
        if self._last_read is not None:
            wait = SURVEY_READ_GAP_S - (self.now() - self._last_read)
            if wait > 0:
                self.sleep(wait)
        try:
            return _robot_position(self.base, self.token, self.vacuum, self.service)
        finally:
            self._last_read = self.now()

    def _call(self, domain, service, data, timeout=60):
        _request("POST", f"{self.base}/api/services/{domain}/{service}", self.token,
                 {"entity_id": self.vacuum, **data}, timeout)

    def goto(self, mm):
        # Waits for the integration's own refresh after the command: give it time.
        self._call("roborock", "set_vacuum_goto_position", {"x": int(mm[0]), "y": int(mm[1])})

    def stop(self):
        self._call("vacuum", "stop", {})

    def go_home(self):
        self._call("vacuum", "return_to_base", {})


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
    if status in (None, "unavailable", "unreachable"):
        return "unknown"
    return "other"


def _check_robot(link, allowed, unknown_since, what):
    """Poll the status once; raise unless it is one of `allowed` classes.
    'unknown' (unavailable, unreachable) is tolerated for 120 s."""
    status = link.state("status")
    kind = _classify(status)
    err = link.state("error")
    if kind == "fault" or (err not in (None, "none", "unreachable", "unavailable", "unknown")):
        raise SurveyAbort("fault", f"the robot reports {status}" +
                          (f" ({err})" if err not in (None, "none") else "") + f" while {what}")
    if kind == "unknown":
        unknown_since[0] = unknown_since[0] or link.now()
        if link.now() - unknown_since[0] > 120:
            raise SurveyAbort("stopped", f"lost the robot's status for 2 minutes while {what}")
        return status, kind
    unknown_since[0] = None
    if kind not in allowed:
        raise SurveyAbort("takeover", f"the robot went '{status}' while {what}, on its own or "
                                      "because someone else is using it; the survey stops and "
                                      "sends nothing more")
    return status, kind


def _read_position(link, when):
    """A position read, tried twice (each is a cloud map fetch that can fail).
    Not knowing where the robot is ends the survey: it is sent home."""
    for attempt in (1, 2):
        try:
            return link.position()
        except SurveyAbort:
            raise
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                raise SurveyAbort("stopped", f"couldn't read the robot's position when {when}: {e}") from e
    return None


def drive_target(link, target, start_mm, opts, emit, say, heard=None):
    """Drive to one target and take a stop there. Returns (outcome, end_mm,
    reason): outcome is "kept", "invalid", "rejected", or "timed_out+" in front
    of kept/invalid. Raises SurveyAbort to end the whole survey."""
    unknown_since = [None]
    dwell = opts.dwell
    _status, kind = _check_robot(link, {"docked", "stopped", "dock_busy", "travel"}, unknown_since,
                                 "waiting to set off")
    if kind == "travel":
        # Still finishing the last go-to (a stop it was spoilt by moving
        # leaves it mid-way). Give it time to stop; still moving after that
        # is somebody else's doing.
        say("  the robot is still moving; waiting for it to stop...")
        deadline = link.now() + 90
        while kind == "travel":
            if link.now() > deadline:
                raise SurveyAbort("takeover", "the robot kept moving on its own for 90 s; "
                                              "the survey stops and sends nothing more")
            link.sleep(SURVEY_POLL_S)
            _status, kind = _check_robot(link, {"docked", "stopped", "travel"}, unknown_since,
                                         "waiting for it to stop")
    if kind == "dock_busy":
        say("  the dock is busy; waiting...")
        deadline = link.now() + 300
        while kind == "dock_busy":
            if link.now() > deadline:
                raise SurveyAbort("stopped", "the dock stayed busy for 5 minutes")
            link.sleep(SURVEY_POLL_S * 2)
            _status, kind = _check_robot(link, {"docked", "stopped", "dock_busy", "travel"},
                                         unknown_since, "waiting for the dock")
        if kind == "travel":
            # A go-to from before the dock phase, setting off late.
            deadline = link.now() + 90
            while kind == "travel":
                if link.now() > deadline:
                    raise SurveyAbort("takeover", "the robot kept moving on its own for 90 s; "
                                                  "the survey stops and sends nothing more")
                link.sleep(SURVEY_POLL_S)
                _status, kind = _check_robot(link, {"docked", "stopped", "travel"}, unknown_since,
                                             "waiting for it to stop")
    try:
        link.goto(target["mm"])
    except Exception as e:  # noqa: BLE001
        raise SurveyAbort("stopped", f"the go-to was refused: {e}") from e
    t_cmd = link.now()

    departed = False
    depart_by = t_cmd + SURVEY_DEPART_S
    hard_limit = t_cmd + 300
    while link.now() < depart_by:
        _status, kind = _check_robot(link, {"docked", "stopped", "travel", "dock_busy"},
                                     unknown_since, "setting off")
        if kind == "travel":
            departed = True
            break
        if kind == "dock_busy":
            # Washing or emptying before it leaves: that time isn't the robot
            # ignoring us, so it doesn't count against the departure window.
            depart_by = min(hard_limit, max(depart_by, link.now() + SURVEY_DEPART_S))
        link.sleep(SURVEY_POLL_S)
    a = None
    if not departed:
        # Never seen travelling: it may have been there already, or ignored us.
        a = _read_position(link, "checking whether it moved")
        if math.hypot(a[0] - target["mm"][0], a[1] - target["mm"][1]) > 500:
            say(f"  {target['label']}: the robot didn't set off; skipped")
            return "rejected", a, "didn't set off"

    timed_out = False
    if departed:
        dist_m = math.hypot(target["mm"][0] - start_mm[0], target["mm"][1] - start_mm[1]) / 1000.0
        timeout = min(600.0, 120.0 + dist_m / 0.2)
        stopped_since = None
        while True:
            if link.now() - t_cmd > timeout:
                timed_out = True
                say(f"  {target['label']}: still going after {timeout:.0f} s; stopping it here")
                try:
                    link.stop()
                except Exception as e:  # noqa: BLE001
                    raise SurveyAbort("stopped", f"could not stop the robot: {e}") from e
                end = link.now() + 20
                while link.now() < end:
                    _status, kind = _check_robot(link, {"travel", "stopped"}, unknown_since,
                                                 "stopping")
                    if kind == "stopped":
                        break
                    link.sleep(SURVEY_POLL_S)
                break
            _status, kind = _check_robot(link, {"travel", "stopped"}, unknown_since, "travelling")
            if kind == "stopped":
                stopped_since = stopped_since or link.now()
                if link.now() - stopped_since >= SURVEY_ARRIVE_HOLD_S:
                    break
            else:
                stopped_since = None
            link.sleep(SURVEY_POLL_S)
        link.sleep(10)
        a = _read_position(link, "it arrived")

    t0 = link.ha_now()
    say(f"  {target['label']}: stopped {math.hypot(a[0] - target['mm'][0], a[1] - target['mm'][1]) / 1000:.2f} m "
        f"from the target; listening {dwell:.0f} s")
    reason = None
    end = link.now() + dwell
    while link.now() < end:
        _status, kind = _check_robot(link, {"stopped", "travel"}, unknown_since, "listening")
        if kind == "travel":
            reason = "the robot moved during the stop"
            break
        link.sleep(min(5.0, max(0.0, end - link.now())))
    t1 = link.ha_now()
    b = _read_position(link, "the stop ended")
    truth_mm, moved, valid = stop_from_reads(a, b)
    if reason:
        valid = False
    elif not valid:
        reason = f"robot moved {moved:.2f} m during the stop"
    fixes = heard(t0 + opts.settle, t1) if heard else None
    if valid and fixes is not None and fixes < SURVEY_MIN_FIXES:
        valid, reason = False, f"tag not heard ({fixes} fixes from BPS)"
    reg = opts.reg
    emit({"type": "stop", "label": target["label"], "tracker": opts.tracker, "floor": reg["floor"],
          "truth_px": list(apply_registration(reg, truth_mm)), "height_m": opts.height,
          "t0": t0, "t1": t1, "source": "robot-goto", "robot_mm_a": list(a), "robot_mm_b": list(b),
          "moved_m": round(moved, 3), "valid": valid, "reason": reason,
          "target_mm": list(target["mm"]),
          "miss_m": round(math.hypot(a[0] - target["mm"][0], a[1] - target["mm"][1]) / 1000.0, 2),
          "timed_out": timed_out})
    say(f"  {target['label']}: {'kept' if valid else 'NOT kept: ' + reason}")
    outcome = ("timed_out+" if timed_out else "") + ("kept" if valid else "invalid")
    return outcome, b, reason


def _send_home(link, say, attempts=3, wait_s=900):
    """return_to_base, sent again (up to `attempts` times, 30 s apart) while
    the robot still sits stopped: HA drops a command sent while the robot is
    unavailable, and a robot left out sleeps where it is. Waits through
    status outages; gives up after wait_s and says so."""
    sent, last = 0, None
    deadline = link.now() + wait_s
    while link.now() < deadline:
        kind = _classify(link.state("status"))
        if kind in ("docked", "dock_busy") and sent:
            say("  docked.")
            return True
        if kind == "fault":
            say("  the robot reports a fault on the way home: check on it.")
            return False
        if kind == "stopped" and sent < attempts and (last is None or link.now() - last >= 30):
            try:
                link.go_home()
                sent, last = sent + 1, link.now()
            except Exception as e:  # noqa: BLE001
                say(f"  return to base failed ({e}); trying again")
                last = link.now()
        elif kind in ("docked", "dock_busy") and not sent:
            say("  already on the dock.")
            return True
        link.sleep(SURVEY_POLL_S * 2)
    say("  COULD NOT GET IT HOME: send it home from the app.")
    return False


def drive_survey(link, targets, dock_mm, opts, emit, say=print, heard=None):
    """Drive the robot through `targets` (already ordered), one stop each, then
    home. Returns (reason it ended, counts). Sends the robot home on every
    ending except a fault (a person has to look) or a takeover (someone else
    has it)."""
    counts = {"kept": 0, "invalid": 0, "rejected": 0}
    streak = {"rejected": 0, "timed_out": 0, "deaf": 0}
    started = link.now()
    here = dock_mm
    send_home = True
    ended = "all spots done"
    unread_battery = 0
    try:
        for i, target in enumerate(targets, 1):
            if (link.now() - started) / 60.0 > opts.max_minutes:
                ended = f"the {opts.max_minutes:g}-minute limit"
                break
            battery = link.battery()
            unread_battery = unread_battery + 1 if battery is None else 0
            if unread_battery >= 3:
                ended = "the battery level has been unreadable three times in a row"
                break
            if battery is not None and battery < opts.home_battery:
                ended = f"battery at {battery:.0f}%"
                break
            say(f"[{i}/{len(targets)}] {target['label']} ({target['zone']})")
            outcome, here, reason = drive_target(link, target, here, opts, emit, say, heard)
            kept = outcome.endswith("kept")
            if outcome == "rejected":
                counts["rejected"] += 1
                streak["rejected"] += 1
            else:
                counts["kept" if kept else "invalid"] += 1
                streak["rejected"] = 0
            streak["timed_out"] = streak["timed_out"] + 1 if outcome.startswith("timed_out") else 0
            deaf = bool(reason) and reason.startswith("tag not heard")
            streak["deaf"] = streak["deaf"] + 1 if deaf else 0
            for key, why in (("rejected", "the robot refused two spots in a row"),
                             ("timed_out", "two spots in a row timed out"),
                             ("deaf", "two stops in a row weren't kept: is the tag still on?")):
                if streak[key] >= 2:
                    raise SurveyAbort("stopped", why)
    except SurveyAbort as e:
        ended = str(e)
        send_home = e.kind == "stopped"
    except KeyboardInterrupt:
        ended = "interrupted"
    finally:
        if send_home:
            say("sending the robot home...")
            _send_home(link, say)
        else:
            say("Not sending anything to the robot. Check on it.")
    return ended, counts


def survey_preflight(link, opts, layout, reg, rooms, plan, now_local):
    """Everything that has to hold before the robot moves. Returns
    (problems, notes): any problem refuses the run."""
    problems, notes = [], []
    status = link.state("status")
    if status is None:
        problems.append(f"{link.entities['status']} doesn't exist: is this a Roborock on "
                        "Home Assistant's own Roborock integration?")
    elif status not in ROBOT_DOCKED:
        problems.append(f"the robot must start on its dock, charging (it's '{status}')")
    err = link.state("error")
    if err is None:
        problems.append(f"{link.entities['error']} doesn't exist; can't tell if the robot is in error")
    elif err != "none":
        problems.append(f"the robot reports an error: {err}")
    dock_err = link.state("dock_error")
    if dock_err not in (None, "ok"):
        (notes if opts.ignore_dock_error else problems).append(
            f"the dock reports {dock_err}" + ("" if opts.ignore_dock_error else
                                              " (sort it out, or --ignore-dock-error)"))
    cleaning = link.state("cleaning")
    if cleaning is None:
        notes.append(f"{link.entities['cleaning']} doesn't exist; can't check for an open cleaning job")
    if cleaning == "on":
        problems.append("a cleaning job is still open; finish or cancel it in the app first")
    if link.state("mop_drying") == "on":
        problems.append("the dock is drying the mops; wait for it to finish")
    battery = link.battery()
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
    if (hour >= 22 or hour < 7) and not opts.allow_night:
        problems.append("it's night (22:00-07:00); --allow-night to run anyway")
    return problems, notes


def _map_rooms(base, token, map_entity):
    state = _get(base + "/api/states/" + map_entity, token) or {}
    return (state.get("attributes") or {}).get("rooms")


def cmd_survey_plan(args):
    token = _token(args)
    if not token:
        return 2
    base = args.url.rstrip("/")
    with open(args.reg, encoding="utf-8") as fh:
        reg = json.load(fh)
    snap = layout_snapshot(_fetch_layout(base, token))
    info = snap["floors"].get(reg["floor"])
    if not info or not info.get("scale"):
        print(f"error: floor '{reg['floor']}' (from {args.reg}) isn't in the BPS layout, or has no "
              "scale", file=sys.stderr)
        return 2
    rooms = _map_rooms(base, token, args.map_entity)
    if not rooms:
        print(f"error: {args.map_entity} has no `rooms` attribute", file=sys.stderr)
        return 1
    drift = frame_drift_m(reg, rooms)
    if drift is None or drift > SURVEY_FRAME_TOL_M:
        print("error: the robot's map doesn't match the registration any more "
              f"({'no rooms in common' if drift is None else f'rooms moved {drift:.2f} m'}); "
              "run `register` again", file=sys.stderr)
        return 1
    dock_mm = None
    if args.robot:
        try:
            dock_mm = _robot_position(base, token, args.robot, args.position_service)
        except Exception as e:  # noqa: BLE001
            print(f"warning: couldn't read the docked robot ({e}); ordering from the first room",
                  file=sys.stderr)
    targets, skipped = plan_targets(reg, info, rooms, args.spacing, args.per_room, args.edge_margin)
    if not targets:
        print("no spot in any room qualifies; try a smaller --edge-margin", file=sys.stderr)
        return 1
    start = dock_mm or targets[0]["mm"]
    targets = order_targets(targets, start)
    plan = {"version": 1, "created": time.time(), "floor": reg["floor"],
            "registration": registration_fingerprint(reg), "map_entity": args.map_entity,
            "dock_mm": list(dock_mm) if dock_mm else None, "targets": targets,
            "skipped": [{"zone": z, "why": w} for z, w in skipped]}
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, indent=2)
    dock_px = apply_registration(reg, dock_mm) if dock_mm else None
    if args.svg:
        with open(args.svg, "w", encoding="utf-8") as fh:
            fh.write(plan_svg(info, targets, dock_px))
    print(f"{len(targets)} spots on '{reg['floor']}', in driving order:")
    for i, t in enumerate(targets, 1):
        print(f"  {i:>2}. {t['label']:<20} {t['zone']:<16} {t['edge_m']:.2f} m from the zone's edges")
    for z, w in skipped:
        print(f"  skipped {z}: {w}")
    print(f"\nplan written to {args.out}" + (f", picture in {args.svg}" if args.svg else ""))
    print("Look at it before driving: room boxes and zones know nothing about furniture. "
          "Delete any spot under a bed, table or sofa from the plan file.")
    return 0


def cmd_survey_drive(args):
    token = _token(args)
    if not token:
        return 2
    base = args.url.rstrip("/")
    with open(args.reg, encoding="utf-8") as fh:
        reg = json.load(fh)
    with open(args.plan, encoding="utf-8") as fh:
        plan = json.load(fh)
    layout = _fetch_layout(base, token)
    snap = layout_snapshot(layout)
    info = snap["floors"].get(reg["floor"])
    if not info:
        print(f"error: floor '{reg['floor']}' isn't in the BPS layout", file=sys.stderr)
        return 2
    if args.max_targets is not None and args.max_targets < 1:
        print("error: --max-targets must be 1 or more", file=sys.stderr)
        return 2
    rooms = _map_rooms(base, token, args.map_entity or plan.get("map_entity")) or {}
    targets = list(plan["targets"])
    if args.max_targets is not None:
        targets = targets[:args.max_targets]
    if args.revisit and targets:
        targets.append({**targets[0], "label": targets[0]["label"] + "-again"})
    offset = _ha_clock_offset(base, token)
    link = RobotLink(base, token, args.robot, offset, args.position_service)
    problems, notes = survey_preflight(link, args, snap, reg, rooms, plan, datetime.datetime.now())
    note = _height_note(args.tracker, args.height, snap["tracker_heights"])
    if note:
        notes.append(note)
    try:
        live = {row.get("ent") for row in (_get(base + "/api/bps/cords", token) or [])}
    except Exception:  # noqa: BLE001
        live = set()
    if args.tracker not in live:
        problems.append(f"BPS has no position for '{args.tracker}' (it has: "
                        f"{', '.join(sorted(t for t in live if t)) or 'none'}); the tracker id is "
                        "the part before _distance_to_ in its Bermuda sensors")
    for n in notes:
        print(f"note: {n}")
    if problems:
        print("Not driving:")
        for p in problems:
            print(f"  - {p}")
        return 1
    try:
        dock_mm = link.position()
    except Exception as e:  # noqa: BLE001
        print(f"error: couldn't read the robot's position: {e}", file=sys.stderr)
        return 1
    if plan.get("dock_mm") and math.hypot(dock_mm[0] - plan["dock_mm"][0],
                                          dock_mm[1] - plan["dock_mm"][1]) / 1000 > SURVEY_FRAME_TOL_M:
        print("Not driving: the dock isn't where the plan has it (re-mapped, or the dock moved). "
              "Register and plan again.")
        return 1
    minutes = len(targets) * (args.dwell + 90) / 60.0
    print(f"\nAbout to drive {args.robot} to {len(targets)} spot(s), about {minutes:.0f} minutes, "
          "then back to the dock.")
    print("  - the tag sits flat on top, off the lidar turret")
    print("  - doors are open, nothing on the floor it can catch on, someone is home")
    print("  - no Roborock app schedule starts in the meantime")
    if not args.yes and input("Type yes to start: ").strip().lower() != "yes":
        print("Not driving.")
        return 1
    rec = Recorder(base, token, args.out, 1.0, args.sensors, 5.0, offset=offset).open()
    thread = threading.Thread(target=rec.run, daemon=True)
    thread.start()

    def heard(t0, t1):
        if not thread.is_alive():
            raise SurveyAbort("stopped", "the BPS recording stopped")
        return rec.fixes_between(args.tracker, t0, t1)
    opts = argparse.Namespace(**vars(args))
    opts.reg = reg
    try:
        with open(args.stops_out, "a", encoding="utf-8") as fh:
            def emit(r):
                fh.write(json.dumps(r) + "\n")
                fh.flush()
            emit({"type": "stops-header", "started": time.time(), "url": base, "floor": reg["floor"],
                  "robot": args.robot, "clock_offset": offset, "registration": reg,
                  "plan": args.plan, "auto": True})
            ended, counts = drive_survey(link, targets, dock_mm, opts, emit, print, heard=heard)
            emit({"type": "survey-end", "ended": ended, **counts})
    finally:
        rec.stop()
        thread.join(timeout=10)
        rec.close()
    print(f"\nSurvey ended: {ended}. {counts['kept']} stops kept, {counts['invalid']} not kept, "
          f"{counts['rejected']} spots refused.")
    print(f"Score it: python3 bps_eval.py score {args.out} --stops {args.stops_out}")
    return 0


def load_stops(path):
    stops = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("type") == "stop":
                stops.append(rec)
    return stops


def _score_stop_file(rec_path, stops_path, settle):
    header, fixes, sensors, footer = load_recording_full(rec_path)
    stops, repeated = dedupe_stops(load_stops(stops_path))
    for label, tracker in repeated:
        print(f"note: stop '{label}' for {tracker} was marked more than once in {stops_path}; "
              "the last one is used.", file=sys.stderr)
    result = score_stops(stops, header, fixes, sensors, settle)
    result["layout"] = header.get("layout") or {}
    end_hash = footer.get("corrections_hash")
    result["changed_mid_run"] = bool(end_hash) and end_hash != header.get("corrections_hash")
    return result


def _print_stops(result):
    for s in result["stops"]:
        if not s["floor_ok"]:
            print(f"  stop {s['label']:<6} {s['tracker']:<28} WRONG FLOOR: {s['wrong_floor']} of "
                  f"{s['n_window']} fixes on another floor")
            continue
        err = f"{s['error']:.2f}" if s["error"] is not None else "-"
        raw = f"{s['raw_error']:.2f}" if s["raw_error"] is not None else "-"
        if s["zone_ok"] is None:
            room = f"not scored ({s['zone_note']})"
        else:
            room = "ok" if s["zone_ok"] else f"said {s['zone_reported']}"
        extra = f", {s['wrong_floor']} fixes on another floor" if s["wrong_floor"] else ""
        print(f"  stop {s['label']:<6} {s['tracker']:<28} error {err} {s['units']} "
              f"(raw {raw}), {s['zone_truth']}: {room}, {s['n']} fixes{extra}")
    for label, why in result["skipped"]:
        print(f"  stop {label}: skipped, {why}")
    for tracker, s in result["summary"].items():
        print(f"\n=== {tracker}: {s['stops']} stops ===")
        if s["wrong_floor_stops"]:
            print(f"  WRONG FLOOR on {s['wrong_floor_stops']} of {s['stops']} stops "
                  "(those count as wrong room, and stay out of the error numbers)")
        if s["error_median"] is not None:
            print(f"  error median {s['error_median']:.2f} {s['units']}, p90 {s['error_p90']:.2f} "
                  f"(raw median {_fmt(s['raw_median'])})")
        if s["zone_accuracy"] is not None:
            print(f"  right room {s['zone_ok']}/{s['zone_n']} ({s['zone_accuracy'] * 100:.0f}%)"
                  + (f", {s['zone_unscored']} stops too close to a room edge to judge"
                     if s["zone_unscored"] else ""))
        if s["ratios"]:
            print(f"  receivers, distance against the truth (stops >= {RATIO_MIN_TRUTH_M:g} m away):")
            print(f"    {'receiver':<36} {'Bermuda':>16} {'after BPS correction':>24}")
            ordered = sorted(s["ratios"].items(), key=lambda kv: -abs(kv[1]["applied_db"]))
            for receiver, r in ordered:
                flag = "" if r["height_known"] else "  no mount height: horizontal truth"
                print(f"    {receiver:<36} x{r['ratio']:.2f} ({r['db']:+5.1f} dB)"
                      f"   x{r['applied_ratio']:.2f} ({r['applied_db']:+5.1f} dB, corr {r['correction']:.2f})"
                      f"  {r['stops']} stops{flag}")
            print("    x1.00 is right. Above reads long, below short. The Bermuda column is the "
                  "correction a receiver needs; the other column is what's left after the one it has.")


def _cmd_score_stops(args):
    result = _score_stop_file(args.file, args.stops, args.settle)
    baseline = None
    if args.baseline:
        if not args.baseline_stops:
            print("error: --baseline with --stops needs --baseline-stops (that run's stops file)",
                  file=sys.stderr)
            return 2
        baseline = _score_stop_file(args.baseline, args.baseline_stops, args.settle)
        trackers = {s["tracker"] for s in result["stops"]} | {s["tracker"] for s in baseline["stops"]}
        diffs = calibration_differences(result["layout"], baseline["layout"], trackers)
        if diffs and not args.ab:
            print("error: the two runs used different calibration: " + "; ".join(diffs) + ". If that "
                  "difference IS the comparison (corrections on vs reset), pass --ab; otherwise pause "
                  "auto calibration and re-run.", file=sys.stderr)
            return 2
        if not diffs and args.ab:
            print("note: --ab given, but both runs used the same calibration.")
    for r, name in ((result, args.file), (baseline, args.baseline)):
        if r and r["changed_mid_run"]:
            print(f"warning: corrections changed during {name} (auto calibration?)", file=sys.stderr)
    cmp = paired_compare(result, baseline) if baseline else None
    if args.json:
        print(json.dumps({"file": result, "baseline": baseline, "compare": cmp}, indent=2, default=list))
        return 0
    _print_stops(result)
    if baseline:
        print(f"\n=== against {args.baseline} ({cmp['pairs']} stops compared) ===")
        if cmp["mismatched"]:
            print(f"  not compared, a different spot under the same label: {', '.join(cmp['mismatched'])}")
        if "median_change" in cmp:
            if cmp["ci95"] is None:
                verdict = (f"too few stops for a verdict ({cmp['pairs']}; "
                           f"{SIGN_TEST_MIN_PAIRS} needed)")
                print(f"  median error change {cmp['median_change']:+.2f}: {verdict}")
            else:
                lo, hi = cmp["ci95"]
                verdict = "better" if hi < 0 else "worse" if lo > 0 else "no clear difference"
                print(f"  median error change {cmp['median_change']:+.2f} "
                      f"(95% {lo:+.2f} .. {hi:+.2f}): {verdict}")
        print(f"  floor now right where it was wrong: {cmp['floor_better']}, now wrong where it was "
              f"right: {cmp['floor_worse']}")
        print(f"  room now right where it was wrong: {cmp['zone_better']}, now wrong where it was "
              f"right: {cmp['zone_worse']}")
    return 0


# --------------------------------------------------------------------------- #
def build_parser():
    p = argparse.ArgumentParser(
        description="BPS positioning evaluation harness (record + score).")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("record", help="poll /api/bps/cords into a JSONL file")
    r.add_argument("--url", required=True, help="HA base URL, e.g. http://homeassistant.local:8123")
    r.add_argument("--token", help="long-lived access token (or set BPS_TOKEN)")
    r.add_argument("--out", required=True, help="output JSONL path")
    r.add_argument("--interval", type=float, default=1.0, help="poll interval s (default 1)")
    r.add_argument("--duration", type=float, default=0, help="stop after N s (default: until Ctrl-C)")
    r.add_argument("--sensors", nargs="+", metavar="TRACKER",
                   help="also log these trackers' Bermuda distance sensors, for "
                        "per-receiver scoring")
    r.add_argument("--sensor-interval", type=float, default=5.0,
                   help="distance-sensor poll interval s (default 5)")
    r.set_defaults(func=cmd_record)

    s = sub.add_parser("score", help="score a recording")
    s.add_argument("file", help="JSONL recording to score")
    s.add_argument("--baseline", help="second recording to diff against (before/after)")
    s.add_argument("--truth", help="true position 'x,y' in PIXELS, for a stationary bias number")
    s.add_argument("--waypoints", help="JSON file [{\"x\":px,\"y\":py},...] for a walk crosstrack score")
    s.add_argument("--stops", help="score against ground-truth stops from `mark`")
    s.add_argument("--baseline-stops", help="the baseline run's stops file (with --stops --baseline)")
    s.add_argument("--settle", type=float, default=STOP_SETTLE_S,
                   help=f"seconds ignored at the start of each stop (default {STOP_SETTLE_S:g})")
    s.add_argument("--ab", action="store_true",
                   help="allow comparing runs made under different corrections (that IS the A/B)")
    s.add_argument("--json", action="store_true", help="emit metrics as JSON")
    s.set_defaults(func=cmd_score)

    g = sub.add_parser("register", help="line the robot's map up with a BPS floor (writes reg.json)")
    g.add_argument("--url", help="HA base URL")
    g.add_argument("--token", help="long-lived access token (or set BPS_TOKEN)")
    g.add_argument("--layout-file", help="read the BPS layout from a file instead of --url")
    g.add_argument("--map-entity",
                   help="the Roborock Custom Map image entity, e.g. image.<vacuum>_map_0_custom")
    g.add_argument("--rooms-file", help="read the rooms from a JSON file instead of --map-entity")
    g.add_argument("--floor", help="BPS floor name (default: the only floor)")
    g.add_argument("--alias", action="append", metavar="ROBOT=ZONE",
                   help="robot room name = BPS zone name, for rooms named differently")
    g.add_argument("--pin", action="append", metavar="RX,RY=PX,PY",
                   help="an exact robot-mm = floor-px point pair (weighs 4 rooms)")
    g.add_argument("--fix-scale", action="store_true",
                   help="hold the floor's own px/m instead of fitting the scale")
    g.add_argument("--max-rms", type=float, default=REG_MAX_RMS_M)
    g.add_argument("--max-loo", type=float, default=REG_MAX_LOO_M)
    g.add_argument("--scale-tol", type=float, default=REG_SCALE_TOL)
    g.add_argument("--force", action="store_true", help="write the registration despite problems")
    g.add_argument("--out", required=True, help="registration JSON to write")
    g.set_defaults(func=cmd_register)

    w = sub.add_parser("where", help="where the robot says it is, and where that lands in BPS")
    w.add_argument("--url", required=True)
    w.add_argument("--token", help="long-lived access token (or set BPS_TOKEN)")
    w.add_argument("--robot", required=True, help="vacuum entity, e.g. vacuum.qrevo")
    w.add_argument("--reg", help="registration from `register`")
    w.add_argument("--position-service", default=DEFAULT_POSITION_SERVICE)
    w.set_defaults(func=cmd_where)

    m = sub.add_parser("mark", help="mark ground-truth stops (robot parked, or a tracker held in place)")
    m.add_argument("--url", required=True)
    m.add_argument("--token", help="long-lived access token (or set BPS_TOKEN)")
    m.add_argument("--out", required=True, help="stops JSONL (appended to)")
    m.add_argument("--tracker", required=True, help="the BPS tracker being measured, e.g. the robot's tag")
    m.add_argument("--robot", help="vacuum entity: take each stop's truth from the parked robot")
    m.add_argument("--reg", help="registration from `register` (needed with --robot)")
    m.add_argument("--height", type=float,
                   help="tracker height above the floor, m (default 0.1 on the robot, 1.0 by hand)")
    m.add_argument("--then", metavar="TRACKER",
                   help="after each robot stop, mark this tracker held above the robot")
    m.add_argument("--then-height", type=float, default=DEFAULT_TRACKER_HEIGHT_M)
    m.add_argument("--floor", help="BPS floor (without --robot; default: the only floor)")
    m.add_argument("--settle", type=float, default=STOP_SETTLE_S, help=argparse.SUPPRESS)
    m.add_argument("--position-service", default=DEFAULT_POSITION_SERVICE)
    m.set_defaults(func=cmd_mark)

    sv = sub.add_parser("survey", help="the robot drives itself to planned spots (plan, then drive)")
    svs = sv.add_subparsers(dest="survey_cmd", required=True)
    sp = svs.add_parser("plan", help="pick spots and write plan.json (moves nothing)")
    sp.add_argument("--url", required=True)
    sp.add_argument("--token", help="long-lived access token (or set BPS_TOKEN)")
    sp.add_argument("--reg", required=True, help="registration from `register`")
    sp.add_argument("--map-entity", required=True,
                    help="the Roborock Custom Map image entity, e.g. image.<vacuum>_map_0_custom")
    sp.add_argument("--robot", help="vacuum entity: read the docked robot to order the tour from the dock")
    sp.add_argument("--out", required=True, help="plan JSON to write")
    sp.add_argument("--svg", help="also draw the plan into this SVG file")
    sp.add_argument("--spacing", type=float, default=SURVEY_SPACING_M, help="m between spots in a room")
    sp.add_argument("--per-room", type=int, default=SURVEY_PER_ROOM)
    sp.add_argument("--edge-margin", type=float, default=SURVEY_EDGE_MARGIN_M,
                    help="m from a zone's edges (walls, doorways)")
    sp.add_argument("--position-service", default=DEFAULT_POSITION_SERVICE)
    sp.set_defaults(func=cmd_survey_plan)

    sd = svs.add_parser("drive", help="drive the robot through a plan (COMMANDS THE VACUUM)")
    sd.add_argument("--url", required=True)
    sd.add_argument("--token", help="long-lived access token (or set BPS_TOKEN)")
    sd.add_argument("--plan", required=True)
    sd.add_argument("--reg", required=True, help="the registration the plan was made with")
    sd.add_argument("--robot", required=True, help="vacuum entity, e.g. vacuum.<vacuum>")
    sd.add_argument("--map-entity", help="map entity (default: the plan's)")
    sd.add_argument("--tracker", required=True, help="the BPS tracker of the tag on the robot")
    sd.add_argument("--height", type=float, default=0.1, help="the tag's height above the floor, m")
    sd.add_argument("--out", required=True, help="recording to write (fixes, and --sensors)")
    sd.add_argument("--stops-out", required=True, help="stops JSONL (appended to)")
    sd.add_argument("--sensors", nargs="+", metavar="TRACKER",
                    help="also log these trackers' Bermuda distance sensors")
    sd.add_argument("--max-targets", type=int, help="drive only the first N spots (try 1 first)")
    sd.add_argument("--revisit", action="store_true", help="end with the first spot again")
    sd.add_argument("--dwell", type=float, default=SURVEY_DWELL_S, help="s at each spot")
    sd.add_argument("--settle", type=float, default=STOP_SETTLE_S, help=argparse.SUPPRESS)
    sd.add_argument("--min-battery", type=float, default=SURVEY_MIN_BATTERY)
    sd.add_argument("--home-battery", type=float, default=SURVEY_HOME_BATTERY)
    sd.add_argument("--max-minutes", type=float, default=SURVEY_MAX_MINUTES)
    sd.add_argument("--allow-autocal", action="store_true", help="drive with BPS auto calibration on")
    sd.add_argument("--allow-night", action="store_true", help="drive between 22:00 and 07:00")
    sd.add_argument("--ignore-dock-error", action="store_true", help="drive despite a dock error")
    sd.add_argument("--yes", action="store_true", help="don't ask before driving")
    sd.add_argument("--position-service", default=DEFAULT_POSITION_SERVICE)
    sd.set_defaults(func=cmd_survey_drive)

    t = sub.add_parser("selftest", help="ground-truthed receiver self-localization accuracy (no beacon needed)")
    t.add_argument("--url", required=True, help="HA base URL, e.g. http://homeassistant.local:8123")
    t.add_argument("--token", help="long-lived access token (or set BPS_TOKEN)")
    t.add_argument("--out", help="save the raw endpoint JSON, to diff a later run against")
    t.add_argument("--baseline", help="a previously saved --out JSON to diff against")
    t.add_argument("--json", action="store_true", help="emit stats as JSON")
    t.set_defaults(func=cmd_selftest)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
