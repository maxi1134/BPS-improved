"""The tracking loop's per-tracker copy, with the robot stack's machinery on.

test_zone_cache.test_tracking_never_writes_the_live_layout runs the real
update_tracked_entities over a layout that refuses every write. This runs the
same loop with what the stack adds to each pass switched on:
  - a robot-survey capture (the real survey.InputLog().add) on two trackers,
  - an identity link (links.py): ro_tag reads g2 through a renamed sensor,
    either seeded, or worked out by the real refresh from an entity registry
    whose unique_ids say which probe each sensor is for,
  - the slow diagnostics (liveness, self-test, history flush), once.
The controls check the check: a write into a part the copy shares with the
saved layout (tracker_* dicts, a zone, a floor's calibration, the sub-zone
list) must be caught, and a write into a part copied per tracker (a receiver,
a floor's own keys) must not.
"""
import copy
import json
import logging
import types

import pytest

import bps
from bps import links as links_mod
from bps import survey as survey_mod
from bps.const import IDENTITY_LINKS_KEY, SURVEY_CAPTURE_KEY

import test_zone_cache as zc

RENAMED = "sensor.ro_tag_distance_to_renamed_probe"


def _registry(sensor_ids):
    """An entity registry holding Bermuda's distance sensors. Each unique_id
    is "<tracker device>_<scanner>_range", and the renamed probe's sensor
    carries g2's scanner: the identity the refresh links by."""
    entries = {}
    for eid in sensor_ids:
        tracker, rx = eid[len("sensor."):].split("_distance_to_")
        rx = "g2" if eid == RENAMED else rx
        entries[eid] = types.SimpleNamespace(
            entity_id=eid, platform="bermuda", unique_id=f"{tracker}dev_key{rx}_range",
            original_name=None, disabled_by=None)
    return types.SimpleNamespace(entities=entries)


class _States:
    def __init__(self):
        self.d = {}

    def get(self, eid):
        return self.d.get(eid)

    def async_all(self, domain=None):
        return [types.SimpleNamespace(entity_id=eid, state=st.state, attributes=st.attributes)
                for eid, st in self.d.items()
                if domain is None or eid.startswith(domain + ".")]


def _run_loop(monkeypatch, tmp_path, caplog, *, refresh_links, mutate=None):
    from conftest import make_hass

    zc._WRITES.clear()
    caplog.set_level(logging.INFO)
    hass = make_hass(tmp_path)
    states = _States()
    hass.states = states
    clock = zc._Clock(1_800_000_000.0)
    monkeypatch.setattr(bps, "time", clock)
    monkeypatch.setattr(bps, "_bermuda_distance_sensor_ids", lambda h: sorted(states.d))
    monkeypatch.setattr(bps, "_build_device_availability", lambda h: ({}, {}))
    # The slow diagnostics run on the first pass; their intervals hold them after.
    for attr in ("last_liveness", "last_selftest", "last_history_flush", "last_history_prune"):
        monkeypatch.setattr(bps.update_tracked_entities, attr, 0.0, raising=False)
    for name in ("new_global_data", "tracked_entities", "apitricords"):
        monkeypatch.setattr(bps, name, copy.copy(getattr(bps, name)))
    for name in ("_kf_position_state", "_floor_probability", "_floor_challenge", "_floor_dark_cycles"):
        monkeypatch.setattr(bps, name, {})
    for attr in ("last_floor", "last_r_values"):
        monkeypatch.setattr(bps.update_trilateration_and_zone, attr, {}, raising=False)
    if not refresh_links:
        monkeypatch.setattr(links_mod, "refresh_due", lambda h, now=None: False)
    registry = types.SimpleNamespace(entities={})
    monkeypatch.setattr(survey_mod.er, "async_get", lambda h: registry, raising=False)

    async def _end_of_pass(_secs):
        raise zc._LoopDone

    monkeypatch.setattr(bps.asyncio, "sleep", _end_of_pass)
    calls, returns = {}, {}

    def _spy(mod, name):
        real = getattr(mod, name)
        if bps.asyncio.iscoroutinefunction(real):
            async def wrapper(*a, **k):
                calls[name] = calls.get(name, 0) + 1
                return await real(*a, **k)
        else:
            def wrapper(*a, **k):
                calls[name] = calls.get(name, 0) + 1
                out = real(*a, **k)
                returns.setdefault(name, []).append(copy.deepcopy(out))
                return out
        monkeypatch.setattr(mod, name, wrapper)

    for name in ("update_receiver_liveness", "run_selftest", "flush_position_history"):
        _spy(bps, name)
    _spy(links_mod, "refresh_identity_links")
    if mutate:
        mutate(monkeypatch)

    bucket = hass.data.setdefault("bps", {})
    logs = {"ro_phone": survey_mod.InputLog(), "ro_tag": survey_mod.InputLog()}
    bucket[SURVEY_CAPTURE_KEY] = {t: log.add for t, log in logs.items()}
    if not refresh_links:
        bucket[IDENTITY_LINKS_KEY] = {"ro_tag": {"g2": RENAMED}}

    # From cycle 12 a saved edit moves the divider, so the capture sees two layouts.
    plain = [zc._tracking_layout(), zc._tracking_layout(divider=260)]
    live = [zc._read_only(lay) for lay in plain]
    zones_seen = set()
    for cycle in range(24):
        clock.now += 0.25    # 6 s in all: inside every slow interval
        layout = live[cycle >= 12]
        bucket["layout"] = layout
        bps.apitricords = []
        bucket["apitricords"] = []
        caplog.clear()
        states.d.clear()
        readings = zc._readings(cycle, clock.now)
        # ro_tag's g2 only exists under the renamed probe's sensor.
        readings[RENAMED] = readings.pop("sensor.ro_tag_distance_to_g2")
        states.d.update(readings)
        registry.entities = _registry(readings).entities
        with pytest.raises(zc._LoopDone):
            zc.run(bps.update_tracked_entities(hass))
        if zc._WRITES:
            return {"writes": list(zc._WRITES), "cycle": cycle}
        errors = [r.getMessage() for r in caplog.records if "Error executing" in r.getMessage()]
        assert not errors, f"cycle {cycle}: the tracking pass failed: {errors}"
        rows = {r["ent"]: r for r in bucket.get("apitricords", []) if r["ent"] in zc.TRACKERS}
        assert set(rows) == set(zc.TRACKERS), f"cycle {cycle}: no fix for {set(zc.TRACKERS) - set(rows)}"
        zones_seen.update(r["zone"] for r in rows.values())
    for lay, before in zip(live, plain):
        assert json.loads(json.dumps(lay)) == before
    return {"writes": [], "logs": logs, "zones": zones_seen, "calls": calls, "returns": returns}


@pytest.mark.parametrize("refresh_links", [False, True], ids=["links held", "links refreshed"])
def test_the_stack_machinery_never_writes_the_live_layout(monkeypatch, tmp_path, caplog, refresh_links):
    out = _run_loop(monkeypatch, tmp_path, caplog, refresh_links=refresh_links)
    assert out["writes"] == [], out
    assert {"left", "right"} <= out["zones"]
    calls = out["calls"]
    assert calls.get("update_receiver_liveness") == 1 and calls.get("run_selftest") == 1, calls
    assert calls.get("flush_position_history") == 1, calls
    assert bool(calls.get("refresh_identity_links")) == refresh_links, calls
    if refresh_links:
        # The refresh worked the link out from the registry, every time.
        assert out["returns"]["refresh_identity_links"], out["returns"]
        assert all(r == {"ro_tag": {"g2": RENAMED}} for r in out["returns"]["refresh_identity_links"]), \
            out["returns"]
    for tracker, log in out["logs"].items():
        assert len(log) == 24, (tracker, len(log))                 # every pass captured
        assert len(log.layouts) == 2, (tracker, len(log.layouts))  # the saved edit was seen
    vias = [s[3] for s in out["logs"]["ro_tag"].settings]
    assert vias and all(dict(v).get("g2") == RENAMED for v in vias), vias   # the link was used
    assert "g2" in out["logs"]["ro_tag"].receivers


def _wrap(name, write):
    def mutate(mp):
        real = getattr(bps, name)

        def wrapper(*a, **k):
            write(*a)
            return real(*a, **k)
        mp.setattr(bps, name, wrapper)
    return mutate


CONTROLS = {
    # Shared with the saved layout through the copy: must be caught.
    "tracker_heights write": (True, _wrap("_tracker_height",
                                          lambda data, *rest: data["tracker_heights"].__setitem__("x", 1))),
    "zone write": (True, _wrap("_floor_zone_polygons",
                               lambda data, ent, fl: data[0]["data"]["floor"][0]["zones"][0].__setitem__("seen", 1))),
    "calibration write": (True, _wrap("_capture_reading",
                                      lambda cap, floor, rec, *r: floor["calibration"].__setitem__("x", 1)
                                      if "calibration" in floor else None)),
    "sub-zone list write": (True, _wrap("_floor_sub_zone_polygons",
                                        lambda data, ent, fl: data[0]["data"]["floor"][0]["subzones"].append({}))),
    # Copied per tracker: allowed, must not be caught.
    "copied receiver write": (False, _wrap("_capture_reading",
                                           lambda cap, floor, rec, *r: rec.__setitem__("seen", 1))),
    "copied floor key write": (False, _wrap("_floor_zone_polygons",
                                            lambda data, ent, fl: data[0]["data"]["floor"][0].__setitem__("seen", 1))),
}


@pytest.mark.parametrize("case", sorted(CONTROLS))
def test_the_read_only_check_catches_only_shared_writes(monkeypatch, tmp_path, caplog, case):
    expect_caught, mutate = CONTROLS[case]
    out = _run_loop(monkeypatch, tmp_path, caplog, refresh_links=False, mutate=mutate)
    assert bool(out["writes"]) == expect_caught, out
