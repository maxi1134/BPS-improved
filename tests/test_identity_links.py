"""BPS reads a receiver's distance from the sensor for its probe, whatever
Bermuda called that sensor.

Bermuda names a tracker's distance sensor once, after the scanner's name when
it makes it. A probe renamed later keeps its old name in the sensors made
before, so sensor.<tracker>_distance_to_<receiver> doesn't exist for those
trackers (or is another probe's), and the receiver silently stopped counting
for them. Bermuda's unique_id carries the scanner's identity, so the right
sensor can be found: survey_core.identity_links_all, only when unambiguous.
links.py keeps the result off the 1 s path; update_receiver_radii reads it.
"""
import asyncio
import time
import types

import pytest

import bps
from bps import links, survey
from bps import survey_core as core
from bps.const import IDENTITY_LINKS_KEY, SURVEY_CAPTURE_KEY

DEAD, OFF = {"live": False}, {"live": None, "disabled_by": "user"}


def _s(eid, scanner=None, device=None, name=None, **kw):
    """One Bermuda distance sensor as receiver_links takes it."""
    return {"entity_id": eid, "name": name, "scanner": scanner, "device": device,
            "disabled_by": None, **kw}


def _renamed():
    """Probe k1 was 'esphome_a' when the tag's sensors were made, and is
    'bermuda_a' now: the phone (newer) has the new name. Probe k2 is linked."""
    return [
        _s("sensor.tag_distance_to_esphome_a", "k1", "tagdev"),
        _s("sensor.tag_unfiltered_distance_to_esphome_a", "k1", "tagdev"),
        _s("sensor.tag_distance_to_bermuda_b", "k2", "tagdev"),
        _s("sensor.tag_unfiltered_distance_to_bermuda_b", "k2", "tagdev"),
        _s("sensor.phone_distance_to_bermuda_a", "k1", "phonedev"),
        _s("sensor.phone_distance_to_bermuda_b", "k2", "phonedev"),
    ]


# --------------------------------------------------------------------------- #
# The resolver
# --------------------------------------------------------------------------- #
def test_a_renamed_probe_is_read_through_the_tags_old_name_sensor():
    links_ = core.identity_links_all(["bermuda_a", "bermuda_b"], _renamed())
    assert links_ == {
        "tag": {"bermuda_a": "sensor.tag_distance_to_esphome_a"},
        "tag_unfiltered": {"bermuda_a": "sensor.tag_unfiltered_distance_to_esphome_a"},
    }
    assert core.identity_links("tag", ["bermuda_a", "bermuda_b"], _renamed()) == \
        {"bermuda_a": "sensor.tag_distance_to_esphome_a"}
    assert core.identity_links("phone", ["bermuda_a", "bermuda_b"], _renamed()) == {}


def test_the_tags_own_twin_doesnt_vote():
    # Only the tag and its _unfiltered twin (same device): nothing says which
    # probe 'bermuda_a' is but the tag's own sensors.
    sensors = [s for s in _renamed() if not s["entity_id"].startswith("sensor.phone")]
    sensors.append(_s("sensor.tag_unfiltered_distance_to_bermuda_a", "k1", "tagdev"))
    assert core.identity_links_all(["bermuda_a"], sensors) == {}


def test_a_replaced_board_reads_the_new_boards_sensor():
    # 'salon' got a new board (k2): the tag's salon sensor is the old board's
    # and still answers (it would put the old board's distances at salon).
    sensors = [_s("sensor.tag_distance_to_salon", "k1", "tagdev"),
               _s("sensor.tag_distance_to_salon_2", "k2", "tagdev"),
               _s("sensor.phone_distance_to_salon", "k2", "phonedev")]
    assert core.identity_links_all(["salon"], sensors) == \
        {"tag": {"salon": "sensor.tag_distance_to_salon_2"}}


def test_nothing_changes_while_the_names_agree():
    sensors = [_s("sensor.tag_distance_to_salon", "k1", "tagdev"),
               _s("sensor.phone_distance_to_salon", "k1", "phonedev")]
    assert core.identity_links_all(["salon"], sensors) == {}
    # A sensor with no scanner key can't be judged: left as it is.
    sensors[0] = _s("sensor.tag_distance_to_salon", None, "tagdev")
    sensors.append(_s("sensor.tag_distance_to_salon_old", "k1", "tagdev"))
    assert core.identity_links_all(["salon"], sensors) == {}


@pytest.mark.parametrize("candidate", [DEAD, OFF], ids=["not provided", "disabled"])
def test_a_candidate_that_doesnt_work_is_not_linked(candidate):
    sensors = _renamed()
    sensors[0] = {**sensors[0], **candidate}
    sensors[1] = {**sensors[1], **candidate}
    assert core.identity_links_all(["bermuda_a", "bermuda_b"], sensors) == {}


def test_two_candidates_for_one_probe_are_refused():
    sensors = _renamed() + [_s("sensor.tag_distance_to_esphome_a_2", "k1", "tagdev")]
    assert "tag" not in core.identity_links_all(["bermuda_a"], sensors)


def test_trackers_that_disagree_on_the_probe_are_refused():
    sensors = _renamed() + [_s("sensor.watch_distance_to_bermuda_a", "k7", "watchdev"),
                            _s("sensor.tag_distance_to_other", "k7", "tagdev")]
    assert core.identity_links_all(["bermuda_a"], sensors) == {}
    # ... unless the dissenter doesn't work: a dead or disabled sensor has no say.
    for quiet in (DEAD, OFF):
        sensors[-2] = {**sensors[-2], **quiet}
        assert core.identity_links_all(["bermuda_a"], sensors)["tag"] == \
            {"bermuda_a": "sensor.tag_distance_to_esphome_a"}


def test_a_sensor_named_after_another_placed_receiver_is_never_taken():
    # 'esphome_a' is placed too: its sensor is that receiver's, whatever the keys.
    assert "tag" not in core.identity_links_all(["bermuda_a", "esphome_a"], _renamed())


def test_one_sensor_two_receivers_is_refused():
    # Two placed receivers both said to be probe k1 by the phone.
    sensors = _renamed() + [_s("sensor.phone_distance_to_bermuda_a_copy", "k1", "phonedev")]
    assert "tag" not in core.identity_links_all(["bermuda_a", "bermuda_a_copy"], sensors)


def test_odd_input_is_ignored():
    assert core.identity_links_all([], _renamed()) == {}
    assert core.identity_links_all(None, None) == {}
    junk = [None, "x", {"entity_id": 5}, {"entity_id": "sensor.no_distance"},
            {"entity_id": "light.tag_distance_to_bermuda_a", "scanner": "k1"}]
    assert core.identity_links_all(["bermuda_a", "bermuda_b"], junk + _renamed())["tag"] == \
        {"bermuda_a": "sensor.tag_distance_to_esphome_a"}


@pytest.mark.parametrize("sensors,receivers", [
    (_renamed(), ["bermuda_a", "bermuda_b"]),
    ([_s("sensor.tag_distance_to_salon", "k1", "tagdev"),
      _s("sensor.tag_distance_to_salon_2", "k2", "tagdev"),
      _s("sensor.phone_distance_to_salon", "k2", "phonedev")], ["salon"]),
])
def test_every_link_is_what_the_link_check_suggests(sensors, receivers):
    # The survey's link check (receiver_links) tells the user to rename that
    # very sensor: the relink does what the fix would.
    for tracker, found in core.identity_links_all(receivers, sensors).items():
        said = {f["receiver"]: f for f in core.receiver_links(tracker, receivers, sensors)}
        for rx, eid in found.items():
            assert said[rx]["kind"] in ("renamed", "wrong_scanner") and said[rx]["sensor"] == eid


# --------------------------------------------------------------------------- #
# links.py: kept off the tracking path
# --------------------------------------------------------------------------- #
def _layout(*receivers, scale=40.0):
    return {"floor": [{"name": "F", "scale": scale,
                       "receivers": [{"entity_id": r, "cords": {"x": 0, "y": 0}} for r in receivers]},
                      {"name": "Unscaled", "scale": None,
                       "receivers": [{"entity_id": "attic_probe"}]}]}


def test_the_loop_receivers_are_the_scaled_floors():
    assert links.loop_receivers(_layout("a", "b", "a")) == ["a", "b"]
    assert links.loop_receivers(None) == [] and links.loop_receivers({"floor": [None, {}]}) == []


def test_linked_sensors_copes_with_any_hass():
    assert links.linked_sensors(types.SimpleNamespace(), "tag") == {}
    assert links.linked_sensors(types.SimpleNamespace(data={"bps": []}), "tag") == {}
    hass = types.SimpleNamespace(data={"bps": {IDENTITY_LINKS_KEY: {"tag": {"a": "sensor.x"}}}})
    assert links.linked_sensors(hass, "tag") == {"a": "sensor.x"}
    assert links.linked_sensors(hass, "phone") == {}


def _hass_with(sensors, layout):
    hass = types.SimpleNamespace(data={"bps": {"layout": layout}})
    return hass


def test_refresh_stores_the_links_and_keeps_them_on_trouble(monkeypatch):
    hass = _hass_with(None, _layout("bermuda_a", "bermuda_b"))
    monkeypatch.setattr(survey, "bermuda_distance_entries", lambda h: _renamed())
    got = links.refresh_identity_links(hass, now=100.0)
    assert got == hass.data["bps"][IDENTITY_LINKS_KEY]
    assert got["tag"] == {"bermuda_a": "sensor.tag_distance_to_esphome_a"}

    def broken(h):
        raise RuntimeError("registry trouble")
    monkeypatch.setattr(survey, "bermuda_distance_entries", broken)
    assert links.refresh_identity_links(hass, now=200.0) is None
    assert hass.data["bps"][IDENTITY_LINKS_KEY]["tag"] == got["tag"]


def test_refreshes_are_rare_unless_something_changed(monkeypatch):
    hass = _hass_with(None, _layout("bermuda_a"))
    monkeypatch.setattr(survey, "bermuda_distance_entries", lambda h: [])
    assert links.refresh_due(hass, now=0.0)                  # never done yet
    links.refresh_identity_links(hass, now=1000.0)
    assert not links.refresh_due(hass, now=1059.0)
    assert links.refresh_due(hass, now=1060.0)               # once a minute
    links.refresh_identity_links(hass, now=1060.0)
    links.mark_dirty(hass)                                   # registry changed
    assert not links.refresh_due(hass, now=1064.0) and links.refresh_due(hass, now=1065.0)
    links.refresh_identity_links(hass, now=1065.0)
    hass.data["bps"]["layout"] = _layout("bermuda_a", "new")  # layout saved
    assert not links.refresh_due(hass, now=1069.0) and links.refresh_due(hass, now=1070.0)
    assert not links.refresh_due(types.SimpleNamespace(), now=1e9)


def test_only_distance_sensor_registry_changes_mark_a_refresh():
    hass = types.SimpleNamespace(data={"bps": {}})
    listener = links.on_registry_updated(hass)
    listener(types.SimpleNamespace(data={"action": "update", "entity_id": "light.kitchen"}))
    assert not hass.data["bps"].get("_identity_links_state", {}).get("dirty")
    listener(types.SimpleNamespace(data={"action": "update", "entity_id": "sensor.tag_distance_to_new",
                                         "old_entity_id": "sensor.tag_distance_to_old"}))
    assert hass.data["bps"]["_identity_links_state"]["dirty"] is True
    hass.data["bps"]["_identity_links_state"]["dirty"] = False
    listener(types.SimpleNamespace(data={"action": "remove", "entity_id": "sensor.x",
                                         "old_entity_id": "sensor.tag_distance_to_gone"}))
    assert hass.data["bps"]["_identity_links_state"]["dirty"] is True
    listener(types.SimpleNamespace(data=None))                # never raises


def test_the_tracking_loop_refreshes_the_links(monkeypatch):
    """A pass of update_tracked_entities works the links out when they're
    due (a fresh start: never done yet), before it reads any tracker, so
    renamed probes count from the first cycle; not when they aren't."""
    calls = []

    class Stop(Exception):
        pass

    async def stop(*_a):
        raise Stop
    monkeypatch.setattr(bps.asyncio, "sleep", stop)
    monkeypatch.setattr(bps, "_bermuda_distance_sensor_ids", lambda h: calls.append("read") or [])
    async def _noop(_h):
        return None
    monkeypatch.setattr(bps, "prune_stale_positions", _noop)
    for name in ("last_liveness", "last_selftest", "last_history_flush"):
        monkeypatch.setattr(bps.update_tracked_entities, name, float("inf"), raising=False)
    monkeypatch.setattr(links, "refresh_identity_links",
                        lambda h, now=None: calls.append("refresh"))
    hass = types.SimpleNamespace(data={"bps": {}})
    for due, expected in ((True, ["refresh", "read"]), (False, ["read"])):
        calls.clear()
        monkeypatch.setattr(links, "refresh_due", lambda h, now=None: due)
        with pytest.raises(Stop):
            asyncio.run(bps.update_tracked_entities(hass))
        assert calls == expected


# --------------------------------------------------------------------------- #
# The tracking loop reads the linked sensor
# --------------------------------------------------------------------------- #
class _States:
    def __init__(self, states):
        self._s = dict(states)

    def get(self, eid):
        return self._s.get(eid)


def _state(value):
    return types.SimpleNamespace(state=value, attributes={"unit_of_measurement": "m"},
                                 last_updated=types.SimpleNamespace(timestamp=time.time))


def _radii(states, linked, capture=None):
    bucket = {IDENTITY_LINKS_KEY: {"tag": linked}}
    if capture is not None:
        bucket[SURVEY_CAPTURE_KEY] = {"tag": capture}
    hass = types.SimpleNamespace(data={"bps": bucket}, states=_States(states))
    eids = {"entity": "tag", "data": _layout("bermuda_a", "bermuda_b")}
    asyncio.run(bps.update_receiver_radii(hass, eids))
    return {r["entity_id"]: r.get("distance") for r in eids["data"]["floor"][0]["receivers"]}


def test_update_receiver_radii_reads_a_renamed_probe_through_its_link():
    states = {"sensor.tag_distance_to_esphome_a": _state("2.5"),
              "sensor.tag_distance_to_bermuda_b": _state("4.0")}
    assert _radii(states, {}) == {"bermuda_a": None, "bermuda_b": 4.0}
    assert _radii(states, {"bermuda_a": "sensor.tag_distance_to_esphome_a"}) == \
        {"bermuda_a": 2.5, "bermuda_b": 4.0}
    # A replaced board: the sensor named after the receiver still answers,
    # with the old board's distance; the link wins.
    states["sensor.tag_distance_to_bermuda_a"] = _state("9.0")
    assert _radii(states, {})["bermuda_a"] == 9.0
    assert _radii(states, {"bermuda_a": "sensor.tag_distance_to_esphome_a"})["bermuda_a"] == 2.5


def test_the_survey_capture_says_which_sensors_were_read_by_identity():
    cycles = []
    states = {"sensor.tag_distance_to_esphome_a": _state("2.5")}
    _radii(states, {"bermuda_a": "sensor.tag_distance_to_esphome_a"}, capture=cycles.append)
    [cycle] = cycles
    assert cycle["via"] == {"bermuda_a": "sensor.tag_distance_to_esphome_a"}
    assert cycle["readings"]["bermuda_a"][0] == 2.5
    log = survey.InputLog()
    log.add(cycle)
    log.add({**cycle, "t": cycle["t"] + 1})
    log.add({**cycle, "t": cycle["t"] + 2, "via": {}})
    c0, c1, c2 = log.encode()["cycles"]
    assert c0["settings"]["via"] == {"bermuda_a": "sensor.tag_distance_to_esphome_a"}
    assert "settings" not in c1                       # only when it changes
    assert "via" not in c2["settings"]                # back to the names


# --------------------------------------------------------------------------- #
# The Debugging tab shows the sensor actually read
# --------------------------------------------------------------------------- #
def test_receiver_linking_shows_the_linked_sensor(monkeypatch):
    import json
    from homeassistant.helpers import entity_registry as er

    states = {"sensor.tag_distance_to_esphome_a": "2.5", "sensor.tag_distance_to_bermuda_a": "9.0",
              "sensor.phone_distance_to_bermuda_a": "3.0"}
    entries = {eid: types.SimpleNamespace(entity_id=eid, platform="bermuda") for eid in states}
    monkeypatch.setattr(er, "async_get",
                        lambda h: types.SimpleNamespace(async_get=entries.get), raising=False)
    hass = types.SimpleNamespace(
        data={"bps": {IDENTITY_LINKS_KEY: {"tag": {"bermuda_a": "sensor.tag_distance_to_esphome_a"}}}},
        states=types.SimpleNamespace(async_all=lambda domain: [
            types.SimpleNamespace(entity_id=e, state=v) for e, v in states.items()]))
    view = bps._scanner_linking(hass, json.dumps(_layout("bermuda_a")))
    [row] = [r for r in view["placed"] if r["entity_id"] == "bermuda_a"]
    assert row["sensors"] == [
        {"device": "phone", "entity_id": "sensor.phone_distance_to_bermuda_a", "state": "3.0"},
        {"device": "tag", "entity_id": "sensor.tag_distance_to_esphome_a", "via": "identity",
         "state": "2.5"}]
    assert row["status"] == "live" and row["sensor_count"] == 2
    # Without the link, the tag's sensor named after the receiver is what BPS reads.
    hass.data["bps"][IDENTITY_LINKS_KEY] = {}
    [row] = [r for r in bps._scanner_linking(hass, json.dumps(_layout("bermuda_a")))["placed"]
             if r["entity_id"] == "bermuda_a"]
    assert [s["entity_id"] for s in row["sensors"]] == [
        "sensor.phone_distance_to_bermuda_a", "sensor.tag_distance_to_bermuda_a"]
