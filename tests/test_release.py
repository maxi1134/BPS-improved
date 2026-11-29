"""Release: a thing wrongly held in a room lets go, so the next cycle places it afresh.

Willow was shut in the Master Bedroom when its door closed; David opened and
shut it within 4 s, between two cycles, so Sextant never saw it open and held
her on that floor against a clear Ground Floor lead. The Live page's Release,
the sextant.release action and the thing's Release button all undo that.
"""
import asyncio
import types

import pytest

import sextant
from sextant import button, ws
from sextant.sensor import things_with_sensors, thing_of_unique_id
from conftest import make_hass


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _Conn:
    def __init__(self):
        self.results, self.errors = [], []

    def send_result(self, msg_id, result=None):
        self.results.append((msg_id, result))

    def send_error(self, msg_id, code, message):
        self.errors.append((msg_id, code, message))


@pytest.fixture
def held(tmp_path):
    hass = make_hass(tmp_path)
    hass.data["sextant_sensors"] = {"sensor.willow_sextant_room": object(), "sensor.willow_sextant_floor": object(),
                                    "sensor.sextant_accuracy": object()}
    sextant._last_seen["willow"] = {"zone": "Master Bedroom", "updated": 1.0}
    sextant._zone_state["willow"] = {"zone": "Master Bedroom", "locked": True}
    sextant._shut_in["willow"] = ("Second Floor", "Master Bedroom")
    sextant._floor_since["willow"] = 1.0
    sextant.update_trilateration_and_zone.last_floor = {"willow": "Second Floor"}
    yield hass
    sextant._released.discard("willow")
    for table in (sextant._last_seen, sextant._zone_state, sextant._shut_in, sextant._floor_since):
        table.pop("willow", None)


def _let_go(hass):
    assert sextant._floor_held_by_door("willow", "Second Floor") is False
    assert "willow" not in sextant._shut_in and "willow" not in sextant._zone_state
    assert "willow" not in sextant.update_trilateration_and_zone.last_floor
    assert sextant._last_seen["willow"]["zone"] == "Master Bedroom"   # the sighting stays


def test_live_page_release_lets_her_go(held):
    assert sextant._floor_held_by_door("willow", "Second Floor")
    conn = _Conn()
    run(ws.ws_thing_release(held, conn, {"id": 1, "type": "sextant/thing/release", "entity": " willow "}))
    assert not conn.errors and conn.results == [(1, {"entity": "willow"})]
    _let_go(held)


def test_release_refuses_a_thing_sextant_does_not_track(held):
    conn = _Conn()
    run(ws.ws_thing_release(held, conn, {"id": 1, "type": "sextant/thing/release", "entity": "wilow"}))
    assert conn.errors and "wilow" in conn.errors[0][2]
    assert "willow" in sextant._shut_in     # nothing else let go


def test_action_and_button_release_too(held):
    handlers = {}
    held.data["sextant"] = {}
    held.services = types.SimpleNamespace(async_register=lambda d, name, h, schema=None, **_kw: handlers.__setitem__(name, h))
    sextant._register_calibration_services(held)
    with pytest.raises(Exception, match="wilow"):
        run(handlers["release"](types.SimpleNamespace(data={"thing": "wilow"})))
    run(handlers["release"](types.SimpleNamespace(data={"thing": "willow"})))
    _let_go(held)

    sextant._shut_in["willow"] = ("Second Floor", "Master Bedroom")
    added = []
    held.data["sextant_buttons"], held.data["sextant_button_add"] = {}, lambda new, **_k: added.extend(new)
    button.ensure_release_buttons(held, things_with_sensors(held))
    button.ensure_release_buttons(held, ["willow"])     # once per thing
    assert [b.entity_id for b in added] == ["button.willow_sextant_release"]
    assert added[0]._attr_device_info["identifiers"] == {("sextant", "willow")}   # on her own device
    assert thing_of_unique_id(added[0]._attr_unique_id) == "willow"               # pruned with her sensors
    added[0].hass = held
    run(added[0].async_press())
    assert "willow" not in sextant._shut_in


def test_a_cycle_already_solving_her_cannot_hold_her(held):
    """A release while her cycle solves: that cycle writes the old floor and room back, so her next
    cycle forgets them again and lets her in as one arriving, who cannot be placed in a shut room first."""
    assert sextant.release_thing(held, "willow")
    sextant.update_trilateration_and_zone.last_floor["willow"] = "Second Floor"     # the running cycle's write
    sextant._shut_in["willow"] = ("Second Floor", "Master Bedroom")
    sextant._start_released("willow", 100.0)
    assert "willow" not in sextant.update_trilateration_and_zone.last_floor and "willow" not in sextant._shut_in
    assert sextant._zone_state["willow"]["zone"] is None and sextant._zone_state["willow"]["floor"] is None
    sextant._zone_state["willow"]["zone"] = "Great Room"
    sextant._start_released("willow", 110.0)        # once only
    assert sextant._zone_state["willow"]["zone"] == "Great Room"


def test_only_an_administrator_or_an_automation_presses_release(held):
    users = {"admin": types.SimpleNamespace(is_admin=True), "kid": types.SimpleNamespace(is_admin=False)}

    async def get_user(uid):
        return users.get(uid)
    held.auth = types.SimpleNamespace(async_get_user=get_user)
    b = button.SextantReleaseButton("willow")
    b.hass = held
    b._context = types.SimpleNamespace(user_id="kid")
    with pytest.raises(Exception):
        run(b.async_press())
    assert "willow" in sextant._shut_in
    for who in ("admin", None):
        sextant._shut_in["willow"] = ("Second Floor", "Master Bedroom")
        b._context = types.SimpleNamespace(user_id=who)
        run(b.async_press())
        assert "willow" not in sextant._shut_in


def test_a_renamed_button_goes_with_its_thing(held, monkeypatch):
    from sextant import sensor
    removed = []
    entry = types.SimpleNamespace(platform="sextant", unique_id="sextant_release_willow", entity_id="button.willow_free")
    reg = types.SimpleNamespace(entities={"button.willow_free": entry}, async_get=lambda eid: None,
                                async_remove=removed.append)
    held.data["sextant_buttons"] = {"willow": object()}
    monkeypatch.setattr(sensor.er, "async_get", lambda h: reg)
    monkeypatch.setattr(sensor, "_remove_sextant_device", lambda h, t: None)
    sensor.remove_sensors_for_things(held, ["willow"])
    assert removed == ["button.willow_free"] and held.data["sextant_buttons"] == {}
