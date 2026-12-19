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
tracker at a known place. Four more subcommands use that, all read-only:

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

  python3 bps_eval.py register --url ... --map-entity image.<vacuum>_map --out reg.json
  python3 bps_eval.py record --url ... --out run.jsonl --sensors <tag>
  python3 bps_eval.py mark --url ... --robot vacuum.<vacuum> --reg reg.json \\
      --tracker <tag> --out stops.jsonl                      # in a 2nd terminal
  python3 bps_eval.py score run.jsonl --stops stops.jsonl

The robot's position comes from the `roborock.get_vacuum_current_position`
action (a read: it fetches the robot's map). Nothing here commands the
vacuum, and nothing is written to Home Assistant or BPS.

Typical use
-----------
  # Park a beacon somewhere for 10+ minutes, then:
  python3 bps_eval.py record --url http://homeassistant.local:8123 \
      --token "$BPS_TOKEN" --out before.jsonl --duration 600

  # ...make ONE pipeline change, re-record after.jsonl the same way, then:
  python3 bps_eval.py score after.jsonl --baseline before.jsonl

A long-lived access token (Profile -> Security -> Long-lived access tokens)
is read from --token or the BPS_TOKEN environment variable. The tool only
reads (/api/bps/cords, /api/bps/read_text, entity states, and the robot
position action above); it never writes to HA.
"""
import argparse
import email.utils
import hashlib
import json
import math
import os
import random
import sys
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


def cmd_record(args):
    token = args.token or os.environ.get("BPS_TOKEN")
    if not token:
        print("error: pass --token or set BPS_TOKEN", file=sys.stderr)
        return 2
    base = args.url.rstrip("/")
    scales = _fetch_scales(base, token)
    layout = layout_snapshot(_fetch_layout(base, token))
    offset = _ha_clock_offset(base, token)
    started = time.time()

    sensors = {}
    if args.sensors:
        try:
            sensors = _distance_sensor_ids(_get(base + "/api/states", token), set(args.sensors))
        except Exception as e:  # noqa: BLE001
            print(f"warning: could not list entity states: {e}", file=sys.stderr)
        missing = set(args.sensors) - {t for t, _r in sensors.values()}
        if missing:
            print(f"warning: no Bermuda distance sensors found for {sorted(missing)} "
                  "(enabled sensor.<tracker>_distance_to_<receiver> entities are needed)",
                  file=sys.stderr)
    if not layout["floors"]:
        print("warning: could not read the BPS layout. Fixes are still recorded, but stops "
              "can't be scored against this recording.", file=sys.stderr)
    if layout["auto_calibration"]:
        print("note: auto-calibration is ON, so corrections can change mid-recording. "
              "Pause it for a survey you want to compare against another.")

    last_updated = {}          # ent -> last `updated` written (dedup key)
    n_samples = 0
    deadline = started + args.duration if args.duration else None
    next_sensor_poll = 0.0

    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "header", "started": started, "url": base, "scales": scales,
            "layout": layout, "corrections_hash": corrections_hash(layout),
            "clock_offset": offset, "sensors": sorted(sensors),
        }) + "\n")
        fh.flush()
        print(f"recording -> {args.out}  (scales: {scales or 'none - pixel units'})")
        if sensors:
            print(f"  and {len(sensors)} distance sensors every {args.sensor_interval:g}s")
        print("Ctrl-C to stop." if not deadline else f"stops after {args.duration}s.")
        try:
            while deadline is None or time.time() < deadline:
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
                    fh.write(json.dumps({
                        "ent": ent, "updated": upd,
                        "cords": row.get("cords"), "raw": row.get("raw"),
                        "floor": row.get("floor"), "zone": row.get("zone"),
                        "rms_m": row.get("rms_m"), "conf": row.get("conf"),
                    }) + "\n")
                    n_samples += 1
                if sensors and t >= next_sensor_poll:
                    next_sensor_poll = t + args.sensor_interval
                    for eid, (tracker, receiver) in sensors.items():
                        try:
                            st = _get(base + "/api/states/" + eid, token)
                        except Exception:  # noqa: BLE001 - one missed poll is fine
                            continue
                        # The value in force when polled, stamped on HA's clock
                        # (a Bermuda distance often holds for many seconds, so
                        # its own last_updated says little about "now").
                        fh.write(json.dumps({
                            "type": "sensor", "ent": tracker, "receiver": receiver,
                            "t": time.time() + offset,
                            "value": sensor_metres(st),
                        }) + "\n")
                fh.flush()
                if n_samples and n_samples % 30 == 0:
                    print(f"  {n_samples} samples...", end="\r", flush=True)
                slept = args.interval - (time.time() - t)
                if slept > 0:
                    time.sleep(slept)
        except KeyboardInterrupt:
            print("\nstopped.")
        end_layout = layout_snapshot(_fetch_layout(base, token))
        end_hash = corrections_hash(end_layout) if end_layout["floors"] else None
        fh.write(json.dumps({"type": "footer", "ended": time.time(),
                             "corrections_hash": end_hash}) + "\n")
    if end_hash is not None and layout["floors"] and end_hash != corrections_hash(layout):
        print("warning: receiver corrections changed during this recording "
              "(auto-calibration?). Stops before and after the change were not "
              "scored under the same calibration.", file=sys.stderr)
    print(f"done: {n_samples} deduped samples over "
          f"{time.time() - started:.0f}s -> {args.out}")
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
