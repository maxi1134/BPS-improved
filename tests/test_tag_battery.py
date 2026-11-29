"""A tag's battery level from its adverts (sextant.tag_battery) and its sensor."""
import sys

import pytest
from types import SimpleNamespace as NS

import sextant  # noqa: F401
from sextant import sensor as sensor_mod
from sextant import tag_battery as tb

HOLY = "0000180a-0000-1000-8000-00805f9b34fb"


@pytest.fixture(autouse=True)
def _no_holy_iot_yet(monkeypatch):
    monkeypatch.setattr(tb, "HOLY", set())   # never cleared in use, so each test starts empty
M = 0xAC65   # the test frames' major


def test_level_reads_holy_iot_and_the_standard_battery_service():
    # Leela's collar, 2026-11-26: byte 8 is 0x64, 100 %.
    leela = "DA:36:EE:88:7B:DA"
    assert tb.level({HOLY: bytes.fromhex("01da36ee887bda0464")}, leela) == 100
    assert tb.level({HOLY: bytes.fromhex("01da36ee887bda04ff")}, leela) == 100   # capped
    # Device Information that is not Holy-IoT's (no MAC in it) is no level.
    assert tb.level({HOLY: bytes.fromhex("01aabbccddeeff0464")}, leela) is None
    assert tb.level({"0000180f-0000-1000-8000-00805f9b34fb": b"\x2a"}, leela) == 42
    assert tb.level({HOLY: b"\x01\x02"}, leela) is None and tb.level({}, leela) is None and tb.level(None, leela) is None


def test_levels_now_reads_each_tracked_address(monkeypatch):
    import homeassistant.components as comps
    infos = {"DA:36:EE:88:7B:DA": NS(service_data={HOLY: bytes.fromhex("01da36ee887bda0450")}),
             "AA:BB:CC:DD:EE:FF": NS(service_data={})}
    bluetooth = NS(async_last_service_info=lambda h, a, c: infos.get(a))
    monkeypatch.setitem(sys.modules, "homeassistant.components.bluetooth", bluetooth)
    monkeypatch.setattr(comps, "bluetooth", bluetooth, raising=False)
    devices = {"da:36:ee:88:7b:da": {"slug": "leela"}, "aa:bb:cc:dd:ee:ff": {"slug": "phone"},
               "irk:abc": {"slug": "watch"}, "11:22:33:44:55:66": {}}
    assert tb.levels_now(None, devices) == {"leela": 80}
    assert tb.levels_now(None, None) == {}


def test_beacons_now_reads_each_collars_ibeacon_minor(monkeypatch):
    """Leela's collar, 2026-11-28: Slot 1 every 1.1 s, Shake as minor 2, Fall as minor 3."""
    import homeassistant.components as comps
    still = bytes.fromhex("0215decafbadfeedfacef00dda36ee887bdaac652a12c5")
    shake = still[:20] + (2).to_bytes(2, "big") + still[22:]
    assert tb.ibeacon_minors({65535: still}) == {"65535": 0x2A12}
    assert tb.ibeacon_minors({65535: shake, 76: b"\x10\x05"}) == {"65535": 2}   # Apple Nearby is no iBeacon
    assert tb.ibeacon_minors({65535: still[:-1]}) == {} and tb.ibeacon_minors(None) == {}
    fall = still[:20] + (3).to_bytes(2, "big") + still[22:]
    assert tb.ibeacon_minors({"65535": fall}) == {"65535": 3}
    infos = {"DA:36:EE:88:7B:DA": NS(service_data={}, manufacturer_data={65535: shake}, time=98.0),
             "AA:BB:CC:DD:EE:FF": NS(service_data={}, manufacturer_data={76: b"\x10\x05"}, time=99.0)}
    bluetooth = NS(async_last_service_info=lambda h, a, c: infos.get(a))
    monkeypatch.setitem(sys.modules, "homeassistant.components.bluetooth", bluetooth)
    monkeypatch.setattr(comps, "bluetooth", bluetooth, raising=False)
    devices = {"da:36:ee:88:7b:da": {"slug": "leela"}, "aa:bb:cc:dd:ee:ff": {"slug": "phone"}}
    tb.SEEN["DA:36:EE:88:7B:DA"] = {(M, 1), (M, 3)}   # heard between cycles
    assert tb.beacons_now(None, devices, now_mono=100.0) == {"leela": {
        "minors": {"65535": 2}, "age": 2.0, "seen": [1, 2, 3], "slots": [[M, 1], [M, 2], [M, 3]]}}
    assert tb.beacons_now(None, devices, now_mono=100.0)["leela"]["seen"] == [2]   # read once
    infos["DA:36:EE:88:7B:DA"] = NS(service_data={}, manufacturer_data={}, time=99.0)   # a scan response replaced it
    tb.SEEN["DA:36:EE:88:7B:DA"] = {(M, 3)}
    assert tb.beacons_now(None, devices, now_mono=100.0) == {"leela": {"minors": {}, "age": 1.0, "seen": [3], "slots": [[M, 3]]}}
    # Out of hearing: the cached Shake frame is not heard again every cycle, so it cannot say "moving" for ever.
    infos["DA:36:EE:88:7B:DA"] = NS(service_data={}, manufacturer_data={65535: shake}, time=10.0)
    assert "seen" not in tb.beacons_now(None, devices, now_mono=100.0)["leela"]



def test_the_frame_log_writes_a_line_each_time_a_collars_minor_changes():
    still = bytes.fromhex("0215decafbadfeedfacef00dda36ee887bdaac652a12c5")
    shake = still[:20] + (2).to_bytes(2, "big") + still[22:]
    tb.watch({"da:36:ee:88:7b:da": {"slug": "leela"}, "x": {}})
    assert tb.COLLARS == {"DA:36:EE:88:7B:DA": "leela"}
    last = {}
    adv = lambda data, addr="da:36:ee:88:7b:da": NS(address=addr, manufacturer_data=data, source="p1", rssi=-70)
    assert tb.frame_row(adv({65535: still}), last, 1.0) == {"t": 1.0, "e": "leela", "major": M, "minor": 0x2A12, "was": None, "was_major": None, "src": "p1", "rssi": -70}
    assert tb.frame_row(adv({65535: still, 76: b"\x10\x05"}), last, 2.0) is None    # same minor
    assert tb.frame_row(adv({65535: shake}), last, 3.0)["was"] == 0x2A12
    assert tb.frame_row(adv({}), last, 4.0) is None                                  # no frame
    scan = NS(address="da:36:ee:88:7b:da", manufacturer_data={}, service_data={HOLY: bytes.fromhex("01da36ee887bda0464")})
    assert tb.frame_row(scan, last, 4.5) is None and "DA:36:EE:88:7B:DA" in tb.HOLY  # a scan response marks it Holy-IoT
    assert tb.frame_row(adv({65535: still}, "AA:BB:CC:DD:EE:FF"), last, 5.0) is None # not a collar
    assert last == {"DA:36:EE:88:7B:DA": (M, 2)}
    assert tb.SEEN["DA:36:EE:88:7B:DA"] == {(M, 0x2A12), (M, 2)}
    tb.watch({})   # no longer tracked: its pending minors go
    assert tb.SEEN == {}


def test_a_collar_is_heard_from_every_receiver_not_only_the_one_ha_keeps(monkeypatch):
    """Leela asleep, 2026-11-28 10:23-10:40: HA kept a strong receiver's advert that was 15 min old
    while weaker ones heard her every second, so she had no motion reading and the hold was off."""
    import homeassistant.components as comps
    monkeypatch.setattr(tb, "FRESH", {})
    monkeypatch.setattr(tb, "_SUBS", {})
    monkeypatch.setattr(tb, "SEEN", {})
    leela = "DA:36:EE:88:7B:DA"
    still = bytes.fromhex("0215decafbadfeedfacef00dda36ee887bdaac652a12c5")
    one, shake = (still[:20] + m.to_bytes(2, "big") + still[22:] for m in (1, 2))
    raw = lambda frame: bytes([2, 1, 6, 1 + 2 + len(frame), 0xFF, 0xFF, 0xFF]) + frame   # flags, then the frame
    infos = {leela: NS(service_data={}, manufacturer_data={65535: shake}, time=10.0)}   # the kept advert: an old Shake
    subs, cancelled, fail = {}, [], [True]

    def register(h, cb, address):
        if fail.pop() if fail else False:
            raise RuntimeError("not ready")
        subs[address] = cb
        return lambda: cancelled.append(address)
    bluetooth = NS(async_last_service_info=lambda h, a, c: infos.get(a),
                   async_register_advertisement_callback=register,
                   async_register_callback=lambda *a: (lambda: cancelled.append("change")),
                   BluetoothCallbackMatcher=lambda **k: k, BluetoothScanningMode=NS(PASSIVE="passive"))
    monkeypatch.setitem(sys.modules, "homeassistant.components.bluetooth", bluetooth)
    monkeypatch.setattr(comps, "bluetooth", bluetooth, raising=False)
    written = []
    hass = NS(loop=NS(call_later=lambda *a: None), config=NS(path=lambda d: d),
              async_add_executor_job=lambda f, *a: written.append(a[1]))
    devices = {leela.lower(): {"slug": "leela"}}
    tb.watch(devices)
    stop = tb.setup_frame_log(hass)
    # The stale kept advert alone: no fresh frame, so no "seen". The first subscription fails and is tried again.
    assert "seen" not in tb.beacons_now(hass, devices, now_mono=100.0)["leela"]
    assert subs == {} and leela not in tb._SUBS
    tb.beacons_now(hass, devices, now_mono=100.0)
    assert list(subs) == [leela]
    # A weaker receiver hears her still: that newer frame is the one read, not the kept Shake.
    adv = lambda data, t, src, packet=None: NS(address=leela, manufacturer_data=data, source=src, rssi=-88, time=t, raw=packet)
    subs[leela](adv({65535: one}, 99.0, "weak", raw(one)))
    subs[leela](adv({65535: shake}, 98.0, "late", raw(shake)))    # a real Shake heard late: motion, but not the newest
    subs[leela](adv({65535: shake}, 99.5, "strong", bytes([2, 1, 6])))   # a scan response: merged Shake, no frame in it
    assert tb.FRESH[leela] == ((M, 1), 99.0)
    infos[leela].time = 99.8   # the kept advert renewed by that scan response still holds the old Shake
    assert tb.beacons_now(hass, devices, now_mono=100.0) == {"leela": {"minors": {"65535": 1}, "age": 1.0, "seen": [1, 2], "slots": [[M, 1], [M, 2]]}}
    tb.beacons_now(hass, devices, now_mono=101.0)
    assert list(subs) == [leela]   # subscribed once
    tb.HOLY.add(leela)
    stop()
    assert cancelled == ["change", leela] and tb._SUBS == {} and tb.FRESH == {} and tb.SEEN == {}
    assert tb.beacons_now(hass, devices, now_mono=101.5)["leela"]["holy"] is True   # the mark outlives the log
    assert [r["src"] for r in written[0]] == ["weak", "late"]   # the log heard the weaker receivers too
    # Once the frame log stops, nothing subscribes again.
    tb.beacons_now(hass, devices, now_mono=102.0)
    assert tb._SUBS == {}


def test_packet_frame_reads_this_packets_frame_only():
    still = bytes.fromhex("0215decafbadfeedfacef00dda36ee887bdaac652a12c5")
    packet = bytes([2, 1, 6, 3, 0x03, 0x0A, 0x18, 26, 0xFF, 0xFF, 0xFF]) + still
    assert tb.packet_frame(NS(raw=packet, manufacturer_data={})) == (M, 0x2A12)
    assert tb.packet_frame(NS(raw=bytes([2, 1, 6]), manufacturer_data={65535: still})) is None   # scan response
    assert tb.packet_frame(NS(raw=bytes([26, 0xFF, 0x4C, 0x00]) + still, manufacturer_data={})) is None   # Apple's company
    assert tb.packet_frame(NS(raw=bytes([30, 0xFF]), manufacturer_data={})) is None   # cut short
    assert tb.packet_frame(NS(raw=None, manufacturer_data={65535: still})) == (M, 0x2A12)  # no raw bytes: the merged frame


def test_a_holy_iot_collar_is_marked_and_stays_marked(monkeypatch):
    """Leela's collar: frames under 0xFFFF, and a scan response (0x180A) that repeats her MAC.
    Only some adverts carry the scan response, so once seen it is kept."""
    import homeassistant.components as comps
    monkeypatch.setattr(tb, "HOLY", set())
    monkeypatch.setattr(tb, "SEEN", {})
    one = bytes.fromhex("0215decafbadfeedfacef00dda36ee887bda2a120001c5")   # her real slot 1: major 10770, minor 1
    assert tb.ibeacon_frames({65535: one}) == {"65535": (10770, 1)}
    leela = "DA:36:EE:88:7B:DA"
    infos = {leela: NS(service_data={HOLY: bytes.fromhex("01da36ee887bda0464")}, manufacturer_data={65535: one}, time=99.0)}
    bluetooth = NS(async_last_service_info=lambda h, a, c: infos.get(a))
    monkeypatch.setitem(sys.modules, "homeassistant.components.bluetooth", bluetooth)
    monkeypatch.setattr(comps, "bluetooth", bluetooth, raising=False)
    devices = {leela.lower(): {"slug": "leela"}}
    assert tb.beacons_now(None, devices, now_mono=100.0)["leela"] == {
        "minors": {"65535": 1}, "age": 1.0, "seen": [1], "slots": [[10770, 1]], "holy": True}
    infos[leela].service_data = {}   # an advert without the scan response
    assert tb.beacons_now(None, devices, now_mono=100.0)["leela"]["holy"] is True
    # Another tag's 0x180A without the MAC in it is not Holy-IoT's.
    assert not tb.is_holy_iot({HOLY: bytes.fromhex("01aabbccddeeff0464")}, leela)
    tb.watch({})
    assert leela in tb.HOLY   # kept: losing it for a cycle shows a Shake as plain moving


def test_a_collar_no_longer_tracked_stops_being_heard(monkeypatch):
    monkeypatch.setattr(tb, "FRESH", {"DA:36:EE:88:7B:DA": ((M, 1), 5.0)})
    cancelled = []
    monkeypatch.setattr(tb, "_SUBS", {"DA:36:EE:88:7B:DA": lambda: cancelled.append(1), "AA:BB:CC:DD:EE:FF": None})
    tb.watch({})
    assert tb.FRESH == {} and tb._SUBS == {} and cancelled == [1]

def test_the_sensor_is_made_once_then_updated(monkeypatch):
    added, written = [], []
    hass = NS(data={"sextant_sensors": {}, "sextant_add_entities": added.extend})
    monkeypatch.setattr(sensor_mod, "find_bermuda_via_device", lambda h, t: None)
    import sextant as pkg
    monkeypatch.setattr(pkg, "update_sextant_sensor_state", lambda h, eid, state: written.append((eid, state)))
    sensor_mod.publish_tag_batteries(hass, {"leela": 90})
    (s,) = added
    assert s.entity_id == "sensor.leela_sextant_battery" and s.native_value == 90 and s._updated
    assert sensor_mod.thing_of_unique_id(s.unique_id) == "leela"
    sensor_mod.publish_tag_batteries(hass, {"leela": 85})
    assert len(added) == 1 and written == [("sensor.leela_sextant_battery", 85)]
    s._state = "unknown"
    assert s.native_value is None
