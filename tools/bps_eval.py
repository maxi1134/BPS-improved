#!/usr/bin/env python3
"""BPS positioning evaluation harness.

Record what BPS actually publishes, then score it, so a change to the
positioning pipeline can be judged on numbers instead of vibes. The v1.4.0
Kalman filter and the v1.7.0 slant correction both shipped unmeasured; this
tool is the guardrail for the precision/jumpiness work that follows.

Pure standard library on purpose: copy it onto the HA host (or any machine
that can reach it) and run with `python3` — no pip install. The scoring,
registration, planning and drive code it shares with the integration's Robot
survey tab lives in custom_components/bps/survey_core.py (standard library
too), which this file loads by path: from the repo checkout it sits in, from
/config/custom_components/bps/ on the HA host, or from wherever the
BPS_SURVEY_CORE environment variable points (copy both files elsewhere).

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
import asyncio
import datetime
import email.utils
import importlib.util
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request


# --------------------------------------------------------------------------- #
# The shared core: custom_components/bps/survey_core.py
# --------------------------------------------------------------------------- #
_CORE_NAME = "bps_survey_core"


def _core_candidates():
    """Where survey_core.py may be, in the order tried: the repo this file
    sits in, BPS as installed on the HA host, then BPS_SURVEY_CORE (the file,
    or the folder it is in)."""
    here = os.path.dirname(os.path.abspath(__file__))
    paths = [os.path.normpath(os.path.join(here, os.pardir, "custom_components", "bps",
                                           "survey_core.py")),
             "/config/custom_components/bps/survey_core.py"]
    env = os.environ.get("BPS_SURVEY_CORE")
    if env:
        paths.append(os.path.join(env, "survey_core.py") if os.path.isdir(env) else env)
    return paths


def _load_core():
    """survey_core.py, loaded by file path. Importing it as bps.survey_core
    would run the integration's __init__, which needs Home Assistant; by path
    it needs nothing but the standard library."""
    if _CORE_NAME in sys.modules:
        return sys.modules[_CORE_NAME]   # one copy, so one SurveyAbort class
    tried = _core_candidates()
    for path in tried:
        if not os.path.isfile(path):
            continue
        spec = importlib.util.spec_from_file_location(_CORE_NAME, path)
        mod = importlib.util.module_from_spec(spec)
        # Registered before it runs, as a normal import would be: code that
        # looks its own module up by name (dataclasses, pickle) needs that.
        sys.modules[_CORE_NAME] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            del sys.modules[_CORE_NAME]
            raise
        return mod
    raise ImportError(
        "bps_eval.py needs survey_core.py from the BPS integration, and it isn't at any of: "
        + ", ".join(tried) + ". Run it from a checkout of the BPS repository, or on the Home "
        "Assistant host with BPS installed, or set BPS_SURVEY_CORE to the file's path.")


_load_core()
# Every name the core has, re-exported one by one (a * import would skip the
# underscore ones), so callers and tests keep using bps_eval.<name>.
from bps_survey_core import (  # noqa: E402 - loaded by path just above
    DEFAULT_TRACKER_HEIGHT_M, PIN_WEIGHT, RATIO_MIN_TRUTH_M, REG_MAX_LOO_M, REG_MAX_RMS_M,
    REG_SCALE_TOL, ROBOT_DOCKED, ROBOT_DOCK_BUSY, ROBOT_FAULT, ROBOT_STOPPED, ROBOT_TRAVEL,
    SCALE_RATIO_MAX, SCALE_RATIO_MIN, SIGN_TEST_MIN_PAIRS, STOP_MAX_MOVE_M, STOP_SETTLE_S,
    SURVEY_ARRIVE_HOLD_S, SURVEY_BOX_MARGIN_MM, SURVEY_DEPART_S, SURVEY_DWELL_S,
    SURVEY_EDGE_MARGIN_M, SURVEY_FRAME_TOL_M, SURVEY_HOME_BATTERY, SURVEY_LIMIT_CAP_MIN,
    SURVEY_LIMIT_SLACK_MIN, SURVEY_STOP_ALLOW_S, SURVEY_STOP_OVERHEAD_S,
    SURVEY_MIN_BATTERY, SURVEY_MIN_FIXES, SURVEY_NEW_SPOT_M, SURVEY_PER_ROOM, SURVEY_POLL_S,
    SURVEY_READ_BUDGET_S,
    SURVEY_READ_GAP_S, SURVEY_READ_RETRY_S,
    SURVEY_SPACING_M, ZONE_EDGE_MARGIN_M, _LENGTH_TO_M, HeldRotationError, RegistrationError,
    PositionUnread, SurveyAbort, _bbox_centre, _check_robot, _classify, _mode, _norm_name, _pin_pairs,
    _point_in_polygon, _point_seg_dist, _poly_edge_distance, _read_position, _real, _robot_complex,
    _scanner_label, bermuda_device_key, bermuda_scanner_key, receiver_links,
    _room_field, _send_home, _send_home_on_cancel, _slug, _state_number, _ts, _xml, _xy_list,
    _zone_edge_distance, apply_registration, build_plan, calibration_differences, corrections_hash,
    dedupe_stops, drive_survey, drive_target, fit_similarity, frame_drift_m, held_rotation_deg,
    held_scale_ratio, layout_snapshot, match_rooms, median_interval, order_targets, paired_compare,
    parse_layout, percentile, plan_svg, plan_targets, polygon_centroid, register_floor,
    registration_fingerprint, registration_problems, registration_report, robot_entities,
    robot_mm_for_px, robot_rooms, score_stop, score_stops, sensor_metres, stop_from_reads,
    survey_estimate_minutes, survey_preflight, survey_time_limit, tour_length_m,
    tracker_trim_factor, zone_for_point, zone_points,
)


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


def _fetch_layout(base, token):
    try:
        return parse_layout(_get(base + "/api/bps/read_text", token))
    except Exception as e:  # noqa: BLE001 - layout is context; callers check
        print(f"warning: could not read the BPS layout: {e}", file=sys.stderr)
        return {}


def _load_layout_file(path):
    with open(path, encoding="utf-8") as fh:
        return parse_layout(json.load(fh))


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


def _identity_links(base, token):
    """{tracker: {receiver: sensor entity id}}: the receivers BPS (2.6.0 on)
    reads through their probe's identity instead of the sensor named after
    them, from its Debugging tab's view. {} when it can't tell (an older BPS,
    trouble): the names are what it reads then."""
    try:
        view = _get(base + "/api/bps/scanner_linking", token) or {}
    except Exception:  # noqa: BLE001 - only ever a refinement
        return {}
    out = {}
    for row in (view.get("placed") if isinstance(view, dict) else None) or ():
        rx = row.get("entity_id") if isinstance(row, dict) else None
        for s in (row.get("sensors") if isinstance(row, dict) else None) or ():
            if isinstance(s, dict) and s.get("via") == "identity" and isinstance(rx, str) \
                    and isinstance(s.get("device"), str) and isinstance(s.get("entity_id"), str):
                out.setdefault(s["device"], {})[rx] = s["entity_id"]
    return out


def _apply_identity_links(sensors, links):
    """_distance_sensor_ids' map with the receivers BPS reads through their
    probe's identity: the linked sensor's samples are the receiver's, and the
    one named after the receiver (another probe's, if it exists) isn't read."""
    out = dict(sensors)
    trackers = {t for t, _r in out.values()}
    for tracker, found in (links or {}).items():
        if tracker not in trackers:
            continue
        for rx, eid in found.items():
            out.pop(f"sensor.{tracker}_distance_to_{rx}", None)
            out[eid] = (tracker, rx)
    return out


def _states_distance_entries(states):
    """Distance sensors from a /api/states listing, as receiver_links takes
    them. Enabled ones only (a disabled sensor has no state) and with no
    scanner key (the REST API has no unique_id): a missing one may be
    disabled, and a renamed one is found by its friendly name."""
    out = []
    for st in states or []:
        eid = st.get("entity_id") if isinstance(st, dict) else None
        if not isinstance(eid, str) or not eid.startswith("sensor.") or "_distance_to_" not in eid:
            continue
        attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
        name = attrs.get("friendly_name")
        out.append({"entity_id": eid, "name": name if isinstance(name, str) else None,
                    "scanner": None, "device": None, "disabled_by": None,
                    "live": not attrs.get("restored")})
    return out


def _link_warning(link):
    """One receiver_links finding, as the command line says it."""
    rx, expected = link["receiver"], link["expected"]
    if link["kind"] == "renamed":
        return (f"{rx}: BPS reads {expected}, but the tag's sensor for that receiver is "
                f"{link['sensor']} (the receiver's old name): rename its entity ID to {expected}")
    if link["kind"] == "wrong_scanner":
        fix = (f" (the tag's sensor for that probe is {link['sensor']}: rename it to {expected} "
               "once that one is out of the way)" if link.get("sensor") else "")
        if link.get("live"):
            return (f"{rx}: {expected} is another probe's sensor{fix}: its distances are placed "
                    f"at {rx}")
        return f"{rx}: {expected} is another probe's leftover{fix}: this receiver never counts"
    if link["kind"] == "dead":
        swap = (f" (if this probe's board was replaced, the tag's sensor for the new one is "
                f"likely {link['sensor']}: rename it to {expected} once that one is out of the way)"
                if link.get("sensor") and link["sensor"] != expected else "")
        return (f"{rx}: {expected} is unavailable (no integration provides it)"
                + (", and no other tracker's sensor for this receiver works: is the probe online?"
                   if link.get("offline") else ": this receiver never counts for the tag") + swap)
    if link.get("unmatched"):
        return f"{rx}: no tracker has a distance sensor named after this receiver: check its name"
    return (f"{rx}: Home Assistant has no state for {expected} (no such sensor, or it is "
            "disabled): this receiver never counts for the tag"
            + ("; no other tracker's sensor for it works either: is the probe online?"
               if link.get("offline") else ""))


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
            # The sensors BPS itself reads for renamed or replaced probes.
            self.sensors = _apply_identity_links(self.sensors, _identity_links(base, token))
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
    try:
        report = register_floor(info, rooms, aliases=aliases, pins=pins, fix_scale=args.fix_scale,
                                scale_ratio=args.scale, rotation_deg=args.rotation,
                                floor_name=floor, map_entity=args.map_entity, max_rms=args.max_rms,
                                max_loo=args.max_loo, scale_tol=args.scale_tol)
    except RegistrationError as e:
        print(f"matched {e.matched} rooms; robot rooms without a zone: {e.unmatched}; "
              f"zones without a robot room: {e.unmatched_zones}", file=sys.stderr)
        print("error: need at least 2 matched rooms (use --alias 'Robot name=Zone name')", file=sys.stderr)
        return 1
    except ValueError as e:   # a --rotation or --scale that can't be held
        print(f"error: {e}", file=sys.stderr)
        return 2
    zone_point, problems = report["zone_point"], report["problems"]
    pairs, unmatched, unmatched_zones = match_rooms(rooms, info["zones"], aliases, zone_point)

    print(f"floor '{floor}': {len(pairs)} rooms matched (zone {zone_point} centres), {len(pins)} pins")
    print(f"  {'room':<20} {'fit error':>10} {'left out':>10}")
    for p in report["pairs"]:
        loo = f"{p['loo_m']:.2f} m" if p["loo_m"] is not None else "-"
        print(f"  {p['name']:<20} {p['residual_m']:>8.2f} m {loo:>10}")
    rot_held = " (held)" if report["rotation_set"] else ""
    scale_held = " (held)" if report["scale_set"] else ""
    print(f"  RMS {report['rms_m']:.2f} m, rotation {report['rotation_deg']:.2f} deg{rot_held}, "
          f"scale {report['px_per_m']:.1f} px/m = x{report['scale_ratio']:.3f}{scale_held} "
          f"(floor says {info['scale']:.1f})")
    free = report["fit_free"]
    if (rot_held or scale_held) and free is not None:
        print(f"  the rooms alone (nothing held): rotation {free['rotation_deg']:.2f} deg, "
              f"scale x{free['scale_ratio']:.3f}, RMS {free['rms_m']:.2f} m")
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
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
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


class RobotLink:
    """The survey's only line to the robot, over HA's REST API.

    Async, because the drive loop (survey_core.drive_survey) is shared with
    the integration, which runs it on Home Assistant's event loop. Each REST
    call runs in a worker thread (asyncio.to_thread), so the loop stays free
    to deliver a Ctrl-C as a cancellation."""

    def __init__(self, base, token, vacuum, offset=0.0, service=DEFAULT_POSITION_SERVICE):
        self.base, self.token, self.vacuum = base, token, vacuum
        self.offset, self.service = offset, service
        self.entities = robot_entities(vacuum)
        self._last_read = None

    def now(self):
        # Deadlines and elapsed times only, never set against ha_now(): a
        # clock an NTP step can't move is the right one for those.
        return time.monotonic()

    def ha_now(self):
        return time.time() + self.offset

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)

    async def state(self, key):
        """An entity's state string, or None when it doesn't exist."""
        try:
            st = await asyncio.to_thread(_get, self.base + "/api/states/" + self.entities[key],
                                         self.token)
        except Exception:  # noqa: BLE001 - one missed poll is not a verdict
            return "unreachable"
        return (st or {}).get("state")

    async def battery(self):
        return _state_number(await self.state("battery"))

    async def position(self):
        if self._last_read is not None:
            wait = SURVEY_READ_GAP_S - (self.now() - self._last_read)
            if wait > 0:
                await self.sleep(wait)
        try:
            return await asyncio.to_thread(_robot_position, self.base, self.token, self.vacuum,
                                           self.service)
        finally:
            self._last_read = self.now()

    async def _call(self, domain, service, data, timeout=60):
        await asyncio.to_thread(_request, "POST", f"{self.base}/api/services/{domain}/{service}",
                                self.token, {"entity_id": self.vacuum, **data}, timeout)

    async def goto(self, mm):
        # Waits for the integration's own refresh after the command: give it time.
        await self._call("roborock", "set_vacuum_goto_position", {"x": int(mm[0]), "y": int(mm[1])})

    async def stop(self):
        await self._call("vacuum", "stop", {})

    async def go_home(self):
        await self._call("vacuum", "return_to_base", {})


def _map_rooms(base, token, map_entity):
    state = _get(base + "/api/states/" + map_entity, token) or {}
    return (state.get("attributes") or {}).get("rooms")


def _earlier_stops(path, floor):
    """Kept stops' truth (floor-plan px) on this floor, from a stops file
    (`mark` / `survey drive` JSONL) or a run file the panel's Download gives."""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        doc = None
    if isinstance(doc, dict) and isinstance(doc.get("stops"), list):
        stops = doc["stops"]
    else:
        stops = load_stops(path)
    out = []
    for s in stops:
        if not isinstance(s, dict):
            continue
        xy = s.get("truth_px")
        if (s.get("valid", True) is True and s.get("floor", floor) == floor
                and isinstance(xy, (list, tuple)) and len(xy) >= 2
                and all(isinstance(v, (int, float)) and math.isfinite(v) for v in xy[:2])):
            out.append([float(xy[0]), float(xy[1])])
    return out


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
    visited = []
    for path in args.avoid or []:
        try:
            got = _earlier_stops(path, reg["floor"])
        except (OSError, ValueError) as e:
            print(f"error: can't read the stops in {path}: {e}", file=sys.stderr)
            return 2
        if not got:
            # A recording instead of its stops file, another floor, a cut-off
            # download: say so, or the plan quietly avoids nothing.
            print(f"warning: no kept stop on floor {reg['floor']} in {path}: nothing to keep away from",
                  file=sys.stderr)
        visited += got
    plan = build_plan(reg, info, rooms, dock_mm=dock_mm, spacing=args.spacing,
                      per_room=args.per_room, edge_margin=args.edge_margin,
                      map_entity=args.map_entity, visited_px=visited)
    targets = plan["targets"]
    skipped = [(s["zone"], s["why"]) for s in plan["skipped"]]
    if not targets:
        print("no spot in any room qualifies; try a smaller --edge-margin", file=sys.stderr)
        return 1
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, indent=2)
    dock_px = apply_registration(reg, dock_mm) if dock_mm else None
    if args.svg:
        with open(args.svg, "w", encoding="utf-8") as fh:
            fh.write(plan_svg(info, targets, dock_px, plan["earlier_px"]))
    print(f"{len(targets)} spots on '{reg['floor']}', in driving order:")
    for i, t in enumerate(targets, 1):
        near = (f", {t['near_m']:.2f} m from an earlier stop" + ("" if t["new"] else " (not new)")
                if t.get("near_m") is not None else "")
        print(f"  {i:>2}. {t['label']:<20} {t['zone']:<16} {t['edge_m']:.2f} m from the zone's edges"
              + near)
    if visited:
        fresh = sum(1 for t in targets if t["new"])
        print(f"  {fresh} of {len(targets)} spots are new: at least {SURVEY_NEW_SPOT_M:g} m from "
              f"the {len(visited)} earlier stops")
        cut = sorted({t["zone"] for t in targets if t.get("cut")})
        if cut:
            print(f"  the search ran out of time in {', '.join(cut)}: more new spots may fit there "
                  "(a smaller --per-room or bigger --spacing searches deeper)")
    for z, w in skipped:
        print(f"  skipped {z}: {w}")
    print(f"\nplan written to {args.out}" + (f", picture in {args.svg}" if args.svg else ""))
    print("Look at it before driving: room boxes and zones know nothing about furniture. "
          "Delete any spot under a bed, table or sofa from the plan file.")
    return 0


# The longest update_interval BPS accepts (custom_components/bps/const.py).
_MAX_UPDATE_INTERVAL_S = 10


def _publish_spacing(base, token, tracker, budget_s=35.0, poll_s=0.5,
                     clock=time.monotonic, pause=time.sleep):
    """Seconds between BPS's positions for `tracker`, measured, or None.

    BPS runs its tracking passes every update_interval seconds (1 to 10). The
    panel's robot survey makes them run every second while it records; a
    command-line survey can't ask for that, so it measures what it will get:
    the 'updated' stamps of three consecutive new positions, and the shorter
    of the two gaps (one pass that missed the tag doesn't count against it).
    When budget_s runs out after only two, their gap is the answer. None when
    it can't be told: fewer than two new positions in budget_s, an older BPS
    without stamps, or BPS out of reach.
    """
    seen = []                      # distinct 'updated' stamps, oldest first
    end = clock() + budget_s
    while True:
        try:
            rows = _get(base + "/api/bps/cords", token) or []
        except Exception:  # noqa: BLE001 - a check that can't run refuses nothing
            return None
        upd = next((row.get("updated") for row in rows
                    if isinstance(row, dict) and row.get("ent") == tracker), None)
        if isinstance(upd, bool) or not isinstance(upd, (int, float)):
            return None
        if not seen or upd != seen[-1]:
            seen.append(float(upd))
            if len(seen) == 3:
                return min(seen[1] - seen[0], seen[2] - seen[1])
        if clock() >= end:
            return seen[1] - seen[0] if len(seen) == 2 else None
        pause(poll_s)


def _dwell_problem(tracker, spacing, dwell, settle):
    """Why the run can't go with this dwell, or None.

    Each stop counts the positions BPS publishes after its settle time and
    needs SURVEY_MIN_FIXES of them; with one every `spacing` seconds that
    takes the settle plus SURVEY_MIN_FIXES + 1 spacings to be safe. The dwell
    it suggests allows a second more per spacing and rounds up to 5 s, so the
    next measurement's jitter doesn't refuse it again.
    """
    if spacing is None or spacing <= 1.5:
        return None
    need = settle + (SURVEY_MIN_FIXES + 1) * spacing
    if dwell >= need:
        return None
    suggest = 5 * math.ceil((settle + (SURVEY_MIN_FIXES + 1) * (spacing + 1)) / 5)
    why = (f"BPS published a position for '{tracker}' only every {spacing:.0f} s "
           "(its update_interval option, or passes that didn't hear the tag), so a "
           f"{dwell:g} s stop would hear too few positions after its {settle:g} s settle: "
           f"use --dwell {suggest} or more")
    if spacing <= _MAX_UPDATE_INTERVAL_S + 1:
        why += (", or set update_interval to 1 while surveying (a survey run from the panel "
                "does that by itself)")
    return why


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
    if getattr(args, "max_minutes", None) is None:   # as the panel does: spots and dwell
        args.max_minutes = survey_time_limit(len(targets), args.dwell)
    offset = _ha_clock_offset(base, token)
    link = RobotLink(base, token, args.robot, offset, args.position_service)
    problems, notes = asyncio.run(survey_preflight(link, args, snap, reg, rooms, plan,
                                                   datetime.datetime.now()))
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
    else:
        print(f"Checking how often BPS updates {args.tracker}...")
        spacing = _publish_spacing(base, token, args.tracker)
        if spacing is None:
            notes.append(f"couldn't tell how often BPS updates '{args.tracker}' (fewer than two new "
                         "positions in 35 s, or BPS didn't say): if stops come back 'tag not heard', "
                         "set update_interval to 1 or use a longer --dwell")
        slow = _dwell_problem(args.tracker, spacing, args.dwell,
                              getattr(args, "settle", STOP_SETTLE_S))
        if slow:
            problems.append(slow)
    # Receivers BPS can't hear the tag through: the run measures BPS without
    # them. Not a refusal (that is how BPS tracks the tag today).
    try:
        receivers = [rx for floor in snap["floors"].values() if floor.get("scale")
                     for rx in floor["receivers"]]
        links = receiver_links(args.tracker, receivers,
                               _states_distance_entries(_get(base + "/api/states", token)))
    except Exception:  # noqa: BLE001 - a check that can't run refuses nothing
        links = []
    # Receivers BPS reads through their probe's identity count all the same
    # (the REST states have no unique_id, so the check above can't see it).
    relinked = _identity_links(base, token).get(args.tracker, {})
    links = [f for f in links if f.get("receiver") not in relinked]
    for rx, eid in sorted(relinked.items()):
        notes.append(f"{rx}: BPS reads {eid} for it, matched by the probe's identity (the "
                     "sensor named after it is missing or another board's); it counts.")
    for link_finding in links:
        print(f"warning: {_link_warning(link_finding)}")
    for n in notes:
        print(f"note: {n}")
    if problems:
        print("Not driving:")
        for p in problems:
            print(f"  - {p}")
        return 1
    try:
        # Tried twice: Roborock's map fetch fails now and then.
        dock_mm = asyncio.run(_read_position(link, "starting", budget_s=30.0))
    except Exception as e:  # noqa: BLE001
        print(f"error: couldn't read the robot's position: {e}", file=sys.stderr)
        return 1
    if plan.get("dock_mm") and math.hypot(dock_mm[0] - plan["dock_mm"][0],
                                          dock_mm[1] - plan["dock_mm"][1]) / 1000 > SURVEY_FRAME_TOL_M:
        print("Not driving: the dock isn't where the plan has it (re-mapped, or the dock moved). "
              "Register and plan again.")
        return 1
    minutes = survey_estimate_minutes(len(targets), args.dwell)
    print(f"\nAbout to drive {args.robot} to {len(targets)} spot(s), about {minutes:.0f} minutes, "
          f"then back to the dock (no new spot after {args.max_minutes:g} minutes; the one under "
          "way finishes).")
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
    counts = {"kept": 0, "invalid": 0, "rejected": 0}
    try:
        with open(args.stops_out, "a", encoding="utf-8") as fh:
            def emit(r):
                fh.write(json.dumps(r) + "\n")
                fh.flush()
            emit({"type": "stops-header", "started": time.time(), "url": base, "floor": reg["floor"],
                  "robot": args.robot, "clock_offset": offset, "registration": reg,
                  "plan": args.plan, "auto": True})
            try:
                ended, counts = asyncio.run(drive_survey(link, targets, dock_mm, opts, emit, print,
                                                         heard=heard, counts=counts))
            except KeyboardInterrupt:
                # asyncio.run turns Ctrl-C into a cancellation of the drive,
                # which sends the robot home once without waiting for it to
                # dock, then hands the Ctrl-C back here. counts is the live tally.
                ended = "interrupted"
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
                   help="hold the floor's own px/m instead of fitting the scale (= --scale 1)")
    g.add_argument("--rotation", type=float, metavar="DEG",
                   help="hold the rotation at DEG degrees (as this prints it) and fit the rest "
                        "around it")
    g.add_argument("--scale", type=float, metavar="RATIO",
                   help=f"hold the scale at RATIO times the floor's own px/m "
                        f"({SCALE_RATIO_MIN:g}-{SCALE_RATIO_MAX:g}; wins over --fix-scale)")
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
    sp.add_argument("--avoid", action="append", metavar="STOPS",
                    help="pick new spots, away from the stops in this file (a stops JSONL or a run "
                         "file from the panel's Download); repeatable")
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
    sd.add_argument("--max-minutes", type=float, default=None,
                    help="send the robot home after this long (default: from the spots and the "
                         "dwell, as the panel does)")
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
