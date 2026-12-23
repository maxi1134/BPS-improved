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


# --------------------------------------------------------------------------- #
# A name that moved to another probe: which naming is current? (review of 2.6.0)
# --------------------------------------------------------------------------- #
def _n(scanner):
    """Bermuda's own name for a sensor: every sensor of a scanner carries its
    current name, whatever its entity id says."""
    return f"Distance to {scanner}"


def _moved(names=True, b_offline=False):
    """Probe A (ka) was 'salon' and is 'garage' now, still powered and not
    placed; new board B (kb) came along as 'esp32_b' and is 'salon' now. The
    tag's sensors were made before the renames, the phone's after. names:
    True, False (none), or "cyrillic" (names with no slug to compare)."""
    a, b = {True: (_n("Garage"), _n("Salon")), False: (None, None),
            "cyrillic": (_n("Гараж"), _n("Салон")), "slugged": (_n("Гараж"), _n("Салон"))}[names]
    sa, sb = ({"label_slug": "garazh"}, {"label_slug": "salon"}) if names == "slugged" \
        else ({}, {})
    off = DEAD if b_offline else {}
    return [
        _s("sensor.tag_distance_to_salon", "ka", "tagdev", a, **sa),
        _s("sensor.tag_distance_to_esp32_b", "kb", "tagdev", b, **sb, **off),
        _s("sensor.phone_distance_to_salon", "kb", "phonedev", b, **sb, **off),
        _s("sensor.phone_distance_to_garage", "ka", "phonedev", a, **sa),
    ]


@pytest.mark.parametrize("names", [True, "slugged"])
def test_a_name_given_to_another_probe_relinks_only_the_tracker_that_kept_it(names):
    # The tag's salon sensor is A's (its name says Garage): it reads B now.
    # The phone was right all along and stays as it is. Cyrillic names
    # compare through Home Assistant's slugs of them.
    assert core.identity_links_all(["salon"], _moved(names)) == \
        {"tag": {"salon": "sensor.tag_distance_to_esp32_b"}}


@pytest.mark.parametrize("names", [False, "cyrillic"])
def test_without_names_a_contested_sensor_is_left_alone(names):
    # Mirror images: nothing says which naming is current, so neither moves.
    assert core.identity_links_all(["salon"], _moved(names=names)) == {}


def test_a_stale_majority_doesnt_outvote_the_tracker_that_is_right():
    sensors = _moved() + [
        _s("sensor.keys_distance_to_salon", "ka", "keysdev", _n("Garage")),
        _s("sensor.keys_distance_to_esp32_b", "kb", "keysdev", _n("Salon"))]
    assert core.identity_links_all(["salon"], sensors) == {
        "tag": {"salon": "sensor.tag_distance_to_esp32_b"},
        "keys": {"salon": "sensor.keys_distance_to_esp32_b"}}


@pytest.mark.parametrize("names", [True, False, "cyrillic", "slugged"])
def test_a_dead_sensor_named_after_the_receiver_doesnt_take_a_wrong_reading(names):
    # B is offline, so every B sensor is dead (the tag's too). A, which the
    # stale tag still calls salon, is never read at salon for the phone: the
    # tag knows B under a name of its own, dead or not.
    links_ = core.identity_links_all(["salon"], _moved(names=names, b_offline=True))
    assert "phone" not in links_


@pytest.mark.parametrize("name, rx", [("Salon", "salon"), ("Гостиная", "gostinaia")])
def test_two_boards_with_one_name_are_left_alone(name, rx):
    # Both called the same, and Bermuda's _2 went to a different one per
    # tracker (a name with no slug to compare too: both boards are heard).
    sensors = [_s(f"sensor.tag_distance_to_{rx}", "k1", "tagdev", _n(name)),
               _s(f"sensor.tag_distance_to_{rx}_2", "k2", "tagdev", _n(name)),
               _s(f"sensor.phone_distance_to_{rx}", "k2", "phonedev", _n(name)),
               _s(f"sensor.phone_distance_to_{rx}_2", "k1", "phonedev", _n(name))]
    assert core.identity_links_all([rx], sensors) == {}


@pytest.mark.parametrize("name, slug", [("Salon", None), ("Køkken", "kokken"),
                                        ("Łazienka", "lazienka"), ("Салон", "salon"),
                                        ("Køkken", None), ("Гостиная", None)])
@pytest.mark.parametrize("leftover", [DEAD, OFF], ids=["dead", "disabled"])
def test_a_replaced_board_still_links_with_the_old_one_dead_everywhere(name, slug, leftover):
    # The old board (k1) is dead; the phone, newer, has its sensor too. A
    # name with no ASCII slug compares through Home Assistant's slug of it
    # (label_slug), or, with none, by the very name the two boards share.
    rx = slug or core._norm_name(name)
    if not rx.isascii():
        rx = "gostinaia"
    s_ = lambda eid, key, dev, **kw: _s(eid, key, dev, _n(name), label_slug=slug, **kw)
    sensors = [s_(f"sensor.tag_distance_to_{rx}", "k1", "tagdev", **leftover),
               s_(f"sensor.tag_distance_to_{rx}_2", "k2", "tagdev"),
               s_(f"sensor.phone_distance_to_{rx}", "k2", "phonedev"),
               s_(f"sensor.phone_distance_to_{rx}_2", "k1", "phonedev", **DEAD)]
    assert core.identity_links_all([rx], sensors) == \
        {"tag": {rx: f"sensor.tag_distance_to_{rx}_2"}}


@pytest.mark.parametrize("old_name", ["Salon", "Shed"])
def test_a_disabled_old_board_living_on_under_another_name_doesnt_hold_the_new_one_back(old_name):
    # The salon's old board (k1) is the shed's now. The tag's salon sensor for
    # it is disabled. It says Salon until Bermuda's next reload (Home
    # Assistant refreshes a disabled sensor's name when Bermuda adds it
    # again), Shed after. The new board (k2) is Salon, the old one Shed.
    sensors = [_s("sensor.tag_distance_to_salon", "k1", "tagdev", _n(old_name), **OFF),
               _s("sensor.tag_distance_to_salon_2", "k2", "tagdev", _n("Salon")),
               _s("sensor.phone_distance_to_salon", "k2", "phonedev", _n("Salon")),
               _s("sensor.phone_distance_to_shed", "k1", "phonedev", _n("Shed"))]
    assert core.identity_links_all(["salon"], sensors) == \
        {"tag": {"salon": "sensor.tag_distance_to_salon_2"}}


def test_two_live_boards_with_one_name_stay_alone_with_one_sensor_disabled():
    # The tag's k1 sensor is disabled, but the phone hears k1: a live board.
    sensors = [_s("sensor.tag_distance_to_salon", "k1", "tagdev", _n("Salon"), **OFF),
               _s("sensor.tag_distance_to_salon_2", "k2", "tagdev", _n("Salon")),
               _s("sensor.phone_distance_to_salon", "k2", "phonedev", _n("Salon")),
               _s("sensor.phone_distance_to_salon_2", "k1", "phonedev", _n("Salon"))]
    assert core.identity_links_all(["salon"], sensors) == {}


def test_a_live_board_with_a_name_that_cant_be_compared_is_never_taken():
    # Both boards were once 'Гостиная'; A (ka) is 'Гараж' now and B (kb),
    # still 'Гостиная', is offline. A's distance is never read for B.
    g, a = _n("Гостиная"), _n("Гараж")
    sensors = [_s("sensor.tag_distance_to_gostinaia", "ka", "tagdev", a),
               _s("sensor.tag_distance_to_gostinaia_2", "kb", "tagdev", g, **DEAD),
               _s("sensor.phone_distance_to_gostinaia", "kb", "phonedev", g, **DEAD),
               _s("sensor.phone_distance_to_gostinaia_2", "ka", "phonedev", a)]
    assert core.identity_links_all(["gostinaia"], sensors) == {}
    slugged = [{**s_, "label_slug": "gostinaia" if s_["name"] == g else "garazh"}
               for s_ in sensors]
    assert core.identity_links_all(["gostinaia"], slugged) == {}


def test_a_replaced_board_whose_old_one_lives_on_under_another_name():
    # The old board (k1) is the shed's now: the tag reads the new one at the
    # salon, the phone (right) is left alone.
    sensors = [_s("sensor.tag_distance_to_salon", "k1", "tagdev", _n("Shed")),
               _s("sensor.tag_distance_to_salon_2", "k2", "tagdev", _n("Salon")),
               _s("sensor.phone_distance_to_salon", "k2", "phonedev", _n("Salon")),
               _s("sensor.phone_distance_to_shed", "k1", "phonedev", _n("Shed"))]
    assert core.identity_links_all(["salon"], sensors) == \
        {"tag": {"salon": "sensor.tag_distance_to_salon_2"}}


def test_a_receiver_placed_under_the_probes_old_name_is_linked():
    # Placed as esphome_a; the probe is "Bermuda A" now and the phone, newer,
    # only has that name. No sensor is called esphome_a now: every vote counts.
    sensors = [_s("sensor.tag_distance_to_esphome_a", "k1", "tagdev", _n("Bermuda A")),
               _s("sensor.phone_distance_to_bermuda_a", "k1", "phonedev", _n("Bermuda A"))]
    assert core.identity_links_all(["esphome_a"], sensors) == \
        {"phone": {"esphome_a": "sensor.phone_distance_to_bermuda_a"}}


def test_accented_names_compare_as_home_assistant_slugs_them():
    assert core._fold_label("Entrée") == "entree" and core._fold_label("Straße") == "strasse"
    assert core._fold_label("Bjørn") is None          # slugify's own transliteration
    assert core._label_names("salon", "salon_2") is True
    assert core._label_names("salon", "salon_2", placed={"salon", "salon_2"}) is False
    assert core._label_names("salon2", "salon_2") is True
    assert core._label_names("garage", "salon") is False
    assert core._label_names(None, "salon") is None
    sensors = [_s("sensor.tag_distance_to_entree", "ka", "tagdev", _n("Garage")),
               _s("sensor.tag_distance_to_esp32_b", "kb", "tagdev", _n("Entrée")),
               _s("sensor.phone_distance_to_entree", "kb", "phonedev", _n("Entrée")),
               _s("sensor.phone_distance_to_garage", "ka", "phonedev", _n("Garage"))]
    assert core.identity_links_all(["entree"], sensors) == \
        {"tag": {"entree": "sensor.tag_distance_to_esp32_b"}}


def test_a_base_name_doesnt_name_a_receiver_while_the_base_is_placed():
    # 'Salon' (k1) is placed as salon, 'Salon 2' (k2) as salon_2 and renamed
    # 'Porch'. The watch came after that; then the Salon board died and a new
    # one (k3) took its name. The watch's salon_2 is k3: Bermuda's second
    # 'Salon' there, not the receiver salon_2's probe.
    salon, porch = _n("Salon"), _n("Porch")
    sensors = []
    for t in ("tag", "phone"):
        sensors += [_s(f"sensor.{t}_distance_to_salon", "k1", f"{t}dev", salon, **DEAD),
                    _s(f"sensor.{t}_distance_to_salon_2", "k2", f"{t}dev", porch),
                    _s(f"sensor.{t}_distance_to_salon_3", "k3", f"{t}dev", salon)]
    sensors += [_s("sensor.watch_distance_to_salon", "k1", "watchdev", salon, **DEAD),
                _s("sensor.watch_distance_to_porch", "k2", "watchdev", porch),
                _s("sensor.watch_distance_to_salon_2", "k3", "watchdev", salon)]
    assert core.identity_links_all(["salon", "salon_2"], sensors) == \
        {"watch": {"salon_2": "sensor.watch_distance_to_porch"}}


def test_a_second_board_renamed_keeps_its_placement():
    # 'Bedroom 2' renamed 'Guest room', still placed as bedroom_2; the phone,
    # newer, only has guest_room. Bedroom's own name says nothing of it.
    sensors = [_s("sensor.tag_distance_to_bedroom", "k1", "tagdev", _n("Bedroom")),
               _s("sensor.tag_distance_to_bedroom_2", "k2", "tagdev", _n("Guest room")),
               _s("sensor.phone_distance_to_bedroom", "k1", "phonedev", _n("Bedroom")),
               _s("sensor.phone_distance_to_guest_room", "k2", "phonedev", _n("Guest room"))]
    assert core.identity_links_all(["bedroom", "bedroom_2"], sensors) == \
        {"phone": {"bedroom_2": "sensor.phone_distance_to_guest_room"}}


def test_a_base_name_vote_doesnt_count_while_a_scanner_has_the_receivers_own_name():
    # 'Salon 2' (k2) is placed as salon_2 and offline. The watch's salon_2 is
    # k1, its second 'Salon' (an old Salon board, k0, had salon): that says
    # nothing of salon_2 while k2 is still called 'Salon 2'.
    sensors = [_s("sensor.tag_distance_to_salon_2", "k2", "tagdev", _n("Salon 2"), **DEAD),
               _s("sensor.tag_distance_to_den", "k1", "tagdev", _n("Salon")),
               _s("sensor.phone_distance_to_salon_2", "k2", "phonedev", _n("Salon 2"), **DEAD),
               _s("sensor.phone_distance_to_salon", "k1", "phonedev", _n("Salon")),
               _s("sensor.watch_distance_to_salon", "k0", "watchdev", _n("Salon"), **DEAD),
               _s("sensor.watch_distance_to_salon_2", "k1", "watchdev", _n("Salon"))]
    assert core.identity_links_all(["salon_2"], sensors) == {}


@pytest.mark.parametrize("b_sensor", ["salon_3", "esp32_b"])
def test_two_boards_called_salon_placed_as_salon_and_salon_2_are_left_alone(b_sensor):
    # C (placed as salon) and A (placed as salon_2) were both 'Salon'. C died
    # and B took its name and spot. The phone, later, got salon=A, salon_2=B:
    # only Bermuda's order says which, so the tag's salon_2 stays as it is.
    salon = _n("Salon")
    sensors = [_s("sensor.tag_distance_to_salon", "kC", "tagdev", salon, **DEAD),
               _s("sensor.tag_distance_to_salon_2", "kA", "tagdev", salon),
               _s(f"sensor.tag_distance_to_{b_sensor}", "kB", "tagdev", salon),
               _s("sensor.phone_distance_to_salon", "kA", "phonedev", salon),
               _s("sensor.phone_distance_to_salon_2", "kB", "phonedev", salon)]
    assert core.identity_links_all(["salon", "salon_2"], sensors) == {}


@pytest.mark.parametrize("name, slug", [("Кухня", "kukhnia"), ("Кухня", None),
                                        ("Kitchen", None)])
def test_a_dead_leftover_isnt_a_replaced_board_while_another_live_probe_has_its_name(name, slug):
    # The kitchen's probe k2 moved to the garage ('Garage' in Home Assistant
    # only: Bermuda's name stays). Its replacement k3 died (the tag's sensor
    # is disabled), and k4 is in the kitchen now. Every name says the same.
    rx = slug or ("kitchen" if name == "Kitchen" else "kukhnia")
    s_ = lambda eid, key, dev, **kw: _s(eid, key, dev, _n(name), label_slug=slug, **kw)
    sensors = [s_(f"sensor.tag_distance_to_{rx}", "k2", "tagdev"),
               s_(f"sensor.tag_distance_to_{rx}_2", "k3", "tagdev", **OFF),
               s_(f"sensor.tag_distance_to_{rx}_3", "k4", "tagdev"),
               s_(f"sensor.watch_distance_to_{rx}", "k3", "watchdev", **DEAD),
               s_("sensor.watch_distance_to_garage", "k2", "watchdev"),
               s_(f"sensor.watch_distance_to_{rx}_2", "k4", "watchdev")]
    assert "watch" not in core.identity_links_all([rx], sensors)


def test_a_tracker_gone_before_a_rename_doesnt_hide_the_new_name():
    # The old phone left before 'esphome a' became 'Bermuda A': its leftover
    # still says 'esphome a', but Bermuda provides none of its sensors.
    sensors = [_s("sensor.tag_distance_to_esphome_a", "k1", "tagdev", _n("Bermuda A")),
               _s("sensor.phone_distance_to_bermuda_a", "k1", "phonedev", _n("Bermuda A")),
               _s("sensor.oldphone_distance_to_esphome_a", "k1", "olddev", _n("esphome a"),
                  **DEAD)]
    assert core.identity_links_all(["esphome_a"], sensors) == \
        {"phone": {"esphome_a": "sensor.phone_distance_to_bermuda_a"}}


def test_two_renamed_boards_with_one_old_name_are_anyones_guess():
    # hall_2's board (k2) moved away as 'Living room'; a new 'Hall 2' (k4)
    # took its place and became 'Attic'. Nothing is called hall_2 now, and
    # every sensor named after it says its probe goes by another name: the
    # watch's (k4) is left alone, not traded for k2 on the others' word.
    sensors = []
    for t in ("tag", "phone"):
        sensors += [_s(f"sensor.{t}_distance_to_hall", "k3", f"{t}dev", _n("Hall")),
                    _s(f"sensor.{t}_distance_to_hall_2", "k2", f"{t}dev", _n("Living room")),
                    _s(f"sensor.{t}_distance_to_hall_2_2", "k4", f"{t}dev", _n("Attic"))]
    sensors += [_s("sensor.watch_distance_to_hall", "k3", "watchdev", _n("Hall")),
                _s("sensor.watch_distance_to_hall_2", "k4", "watchdev", _n("Attic")),
                _s("sensor.watch_distance_to_living_room", "k2", "watchdev",
                   _n("Living room"))]
    assert core.identity_links_all(["hall", "hall_2"], sensors) == {}


def test_a_replaced_trackers_leftovers_dont_block_its_new_sensors():
    # A new 'Keys' tag (newdev) replaced the old one (olddev, gone): its
    # sensors got _2 names. One old leftover is still there, dead.
    sensors = [_s("sensor.keys_distance_to_salon_2", "k1", "newdev", _n("Salon")),
               _s("sensor.keys_distance_to_garage_2", "k2", "newdev", _n("Garage")),
               _s("sensor.keys_distance_to_garage", "k2", "olddev", _n("Garage"), **DEAD),
               _s("sensor.phone_distance_to_salon", "k1", "phonedev", _n("Salon")),
               _s("sensor.phone_distance_to_garage", "k2", "phonedev", _n("Garage"))]
    assert core.identity_links_all(["salon", "garage"], sensors) == \
        {"keys": {"salon": "sensor.keys_distance_to_salon_2",
                  "garage": "sensor.keys_distance_to_garage_2"}}
    # Both devices provided: never mixed.
    sensors[2] = {**sensors[2], "live": True}
    assert "keys" not in core.identity_links_all(["salon", "garage"], sensors)


def test_check_doesnt_send_the_tracker_whose_sensor_is_right_renaming():
    # The phone's salon is B, the probe called Salon now: the tag's 'Garage'
    # sensor disagrees, and only the probes' names say the phone is right.
    # Those can lag behind a rename, so: a hedged line, no rename to follow.
    [phone] = core.receiver_links("phone", ["salon"], _moved())
    assert phone["kind"] == "contested" and phone["sensor"] is None and phone["named"]
    [tag] = core.receiver_links("tag", ["salon"], _moved())
    assert tag["kind"] == "wrong_scanner" and tag["sensor"] == "sensor.tag_distance_to_esp32_b"
    said = survey.link_warning(phone)
    assert "Receiver linking" in said and "Settings > Entities" not in said
    assert survey._split_links([phone, tag]) == ([], ["salon"])   # the tag's is misread


def _frozen():
    """The README's story with Bermuda's names frozen at the boards' first
    ESPHome names (as the real registry has them): board A, first flashed
    'salon', moved to the shed (Shed in Home Assistant only); new board B,
    flashed 'espresense-salon-2', is Salon in Home Assistant now."""
    return [_s("sensor.tag_distance_to_salon", "kA", "tagdev", _n("salon")),
            _s("sensor.tag_distance_to_salon_2", "kB", "tagdev", _n("espresense-salon-2")),
            _s("sensor.phone_distance_to_salon", "kB", "phonedev", _n("espresense-salon-2")),
            _s("sensor.phone_distance_to_shed", "kA", "phonedev", _n("salon"))]


def test_check_is_never_silent_when_trackers_disagree_on_frozen_names():
    # A's frozen name says it's salon's probe: the tag isn't sent renaming,
    # but it isn't left silent either (it may be reading the shed's probe).
    [tag] = core.receiver_links("tag", ["salon"], _frozen())
    assert tag["kind"] in ("contested", "wrong_scanner")
    [tag] = [f for f in core.receiver_links("tag", ["salon", "shed"], _frozen())
             if f["receiver"] == "salon"]
    assert tag["kind"] in ("contested", "wrong_scanner")


def _bedroom(frozen):
    """Two stories, one registry but for the names. Frozen: board W, flashed
    'bedroom', is the guest room's now, and R, flashed 'esp-a', is the
    bedroom's; the phone and the watch came later (right), the tag before.
    Following: board A was Bedroom and B Nursery when the phone and the watch
    met them; A moved to the salon as Salon, B into the bedroom as Bedroom;
    the keys came later (right)."""
    if frozen:
        sensors = [_s("sensor.tag_distance_to_bedroom", "kW", "tagdev", _n("bedroom")),
                   _s("sensor.tag_distance_to_esp_a", "kR", "tagdev", _n("esp-a"))]
        for t in ("phone", "watch"):
            sensors += [_s(f"sensor.{t}_distance_to_bedroom", "kR", f"{t}dev", _n("esp-a")),
                        _s(f"sensor.{t}_distance_to_guest_room", "kW", f"{t}dev",
                           _n("bedroom"))]
        return sensors, ["bedroom", "guest_room"], {"tag": False, "phone": True, "watch": True}
    sensors = []
    for t in ("phone", "watch"):
        sensors += [_s(f"sensor.{t}_distance_to_bedroom", "kA", f"{t}dev", _n("Salon")),
                    _s(f"sensor.{t}_distance_to_nursery", "kB", f"{t}dev", _n("Bedroom"))]
    sensors += [_s("sensor.keys_distance_to_bedroom", "kB", "keysdev", _n("Bedroom")),
                _s("sensor.keys_distance_to_salon", "kA", "keysdev", _n("Salon"))]
    return sensors, ["bedroom", "nursery"], {"keys": True, "phone": False, "watch": False}


@pytest.mark.parametrize("frozen", [True, False])
def test_check_hedges_where_a_name_may_be_frozen_or_may_have_followed_a_move(frozen):
    # The same registry either way (but for the names): nothing tells the
    # stories apart, so every tracker gets a hedged line, none a rename to
    # follow or silence, and the line says what the names do back.
    sensors, rx, right = _bedroom(frozen)
    for tracker, is_right in right.items():
        [f] = [f for f in core.receiver_links(tracker, rx, sensors) if f["receiver"] == "bedroom"]
        assert f["kind"] == "contested" and f["sensor"] is None, (tracker, f)
        # The names back the probe that goes by the bedroom's name now.
        named = (tracker == "tag") if frozen else is_right
        assert f["named"] is named, tracker
        said = survey.link_warning(f)
        assert ("is the right one" in said) is named
        assert ("may be reading another probe" in said) is (not named)
        assert "Settings > Entities" not in said
        # Another tracker reads the same probe here: only "some" disagree.
        assert said.startswith("bedroom: some of the other trackers' sensors")
        # Backed by the names: likely read right, a note; not: a warning.
        assert survey.check_lines([f]) == (([], [said]) if named else ([said], []))


def test_contested_says_the_names_back_another_probe_when_they_do():
    # The den's board was replaced twice: k1 (Den when the phone met it) is
    # esp32-b now, k3 (the den's when the nut met it) is Office, and k5 is
    # Den. Both trackers read a probe whose name isn't the den's.
    s = [_s("sensor.phone_distance_to_den", "k1", "phonedev", _n("esp32-b")),
         _s("sensor.phone_distance_to_shed", "k3", "phonedev", _n("Office")),
         _s("sensor.phone_distance_to_bedroom", "k5", "phonedev", _n("Den")),
         _s("sensor.nut_distance_to_esp32_b", "k1", "nutdev", _n("esp32-b")),
         _s("sensor.nut_distance_to_den", "k3", "nutdev", _n("Office")),
         _s("sensor.nut_distance_to_bedroom", "k5", "nutdev", _n("Den"))]
    for t in ("phone", "nut"):
        [f] = core.receiver_links(t, ["den"], s)
        assert f["kind"] == "contested" and f["named"] is False
        said = survey.link_warning(f)
        assert "is the right one" not in said and "may be reading another probe" in said
    # Frozen names, a third board in the unplaced garage still 'salon': the
    # tag reads A at the salon, the phone B (right). Neither is named salon.
    s = [_s("sensor.tag_distance_to_salon", "kA", "tagdev", _n("esp-a")),
         _s("sensor.tag_distance_to_bedroom", "kB", "tagdev", _n("bedroom")),
         _s("sensor.tag_distance_to_garage", "kC", "tagdev", _n("salon")),
         _s("sensor.phone_distance_to_office", "kA", "phonedev", _n("esp-a")),
         _s("sensor.phone_distance_to_salon", "kB", "phonedev", _n("bedroom")),
         _s("sensor.phone_distance_to_garage", "kC", "phonedev", _n("salon"))]
    for t in ("tag", "phone"):
        [f] = core.receiver_links(t, ["salon"], s, also_placed=["salon", "garage"])
        assert f["kind"] == "contested" and f["named"] is False and f["sensor"] is None


def test_contested_weighs_the_probes_current_names_against_every_receiver():
    # The den story again, but a tracker Bermuda no longer tracks left a
    # sensor for k1 from back when k1 was Den: k1 isn't called Den now.
    s = [_s("sensor.phone_distance_to_den", "k1", "phonedev", _n("esp32-b")),
         _s("sensor.phone_distance_to_shed", "k3", "phonedev", _n("Office")),
         _s("sensor.phone_distance_to_bedroom", "k5", "phonedev", _n("Den")),
         _s("sensor.nut_distance_to_esp32_b", "k1", "nutdev", _n("esp32-b")),
         _s("sensor.nut_distance_to_den", "k3", "nutdev", _n("Office")),
         _s("sensor.nut_distance_to_bedroom", "k5", "nutdev", _n("Den")),
         _s("sensor.oldtag_distance_to_den", "k1", "olddev", _n("Den"), **DEAD)]
    [f] = core.receiver_links("phone", ["den"], s)
    assert f["kind"] == "contested" and f["named"] is False
    # salon_2 placed, salon on a floor with no scale: the tag's probe called
    # Salon is salon's, not salon_2's ('Salon 2' is), even though the loop
    # doesn't read salon.
    s = [_s("sensor.tag_distance_to_salon_2", "kX", "tagdev", _n("Salon")),
         _s("sensor.tag_distance_to_salon_3", "kZ", "tagdev", _n("Salon 2")),
         _s("sensor.phone_distance_to_salon_2", "kY", "phonedev", _n("Porch")),
         _s("sensor.phone_distance_to_salon_3", "kZ", "phonedev", _n("Salon 2"))]
    [f] = core.receiver_links("tag", ["salon_2"], s, also_placed=["salon_2", "salon"])
    assert f["kind"] == "contested" and f["named"] is False
    # ... and 'Salon' isn't salon_2's either while a probe is 'Salon 2',
    # whether or not salon is placed anywhere.
    [f] = core.receiver_links("tag", ["salon_2"], s)
    assert f["kind"] == "contested" and f["named"] is False
    # With no 'Salon 2' and no salon placed, 'Salon' is salon_2's name (Home
    # Assistant's _2 for a second 'Salon'): the names back the tag's probe.
    s = [_s("sensor.tag_distance_to_salon_2", "kX", "tagdev", _n("Salon")),
         _s("sensor.phone_distance_to_salon_2", "kY", "phonedev", _n("Porch"))]
    [f] = core.receiver_links("tag", ["salon_2"], s)
    assert f["kind"] == "contested" and f["named"] is True


def test_a_base_name_doesnt_back_a_probe_while_another_has_the_receivers_own():
    # Labels follow names. k2 was 'Hall 2' when the tag and the keys met it,
    # k1 'Office'. k2 moved to the main hall as 'Hall', k1 into the second
    # hall as 'Hall 2'; the phone came later (right). The office stays placed.
    s = []
    for t in ("tag", "keys"):
        s += [_s(f"sensor.{t}_distance_to_hall_2", "k2", f"{t}dev", _n("Hall")),
              _s(f"sensor.{t}_distance_to_office", "k1", f"{t}dev", _n("Hall 2"))]
    s += [_s("sensor.phone_distance_to_hall", "k2", "phonedev", _n("Hall")),
          _s("sensor.phone_distance_to_hall_2", "k1", "phonedev", _n("Hall 2"))]
    rx = ["hall_2", "office"]
    for t in ("tag", "keys"):
        [f] = [f for f in core.receiver_links(t, rx, s) if f["receiver"] == "hall_2"]
        assert f["kind"] == "contested" and f["named"] is False, t
        # Likely read from another probe: a warning, not a muted note.
        warnings, notes = survey.check_lines([f])
        assert len(warnings) == 1 and notes == [] and "is the right one" not in warnings[0]
    [f] = [f for f in core.receiver_links("phone", rx, s) if f["receiver"] == "hall_2"]
    assert f["kind"] == "contested" and f["named"] is True


def test_a_vote_whose_name_says_another_probe_doesnt_make_a_misread_contested():
    # kY is called Salon. The phone reads it at the salon; the tag and the
    # watch read kX, whose name says Garage. The watch's vote for kX doesn't
    # count (its name isn't the salon's while kY's is), so the tag's salon is
    # misread, plainly: the watch agreeing with the tag doesn't hedge it.
    s = [_s("sensor.tag_distance_to_salon", "kX", "tagdev", _n("Garage")),
         _s("sensor.tag_distance_to_salon_2", "kY", "tagdev", _n("Salon")),
         _s("sensor.phone_distance_to_salon", "kY", "phonedev", _n("Salon")),
         _s("sensor.watch_distance_to_salon", "kX", "watchdev", _n("Garage"))]
    [f] = core.receiver_links("tag", ["salon"], s)
    assert f["kind"] == "wrong_scanner" and f["sensor"] == "sensor.tag_distance_to_salon_2"


def test_a_dead_sensor_is_never_contested():
    # Nothing provides the phone's salon sensor: whatever the names say,
    # there's no reading to hedge about.
    sensors = [dict(x, live=False) if x["entity_id"] == "sensor.phone_distance_to_salon" else x
               for x in _moved()]
    [f] = core.receiver_links("phone", ["salon"], sensors)
    assert f["kind"] == "dead"


def test_a_disagreement_the_loop_reads_past_stays_contested():
    # _moved(): the loop reads the tag through B, the phone's probe. That link
    # follows the same names, which can be frozen (identity_links_all's known
    # limit): the phone's hedged line is the one hint left then, so it stays.
    assert core.identity_links_all(["salon"], _moved()) == \
        {"tag": {"salon": "sensor.tag_distance_to_esp32_b"}}
    [phone] = core.receiver_links("phone", ["salon"], _moved())
    assert phone["kind"] == "contested" and phone["named"] is True


def test_check_weighs_names_of_receivers_on_unscaled_floors_like_the_loop():
    # salon_2 on a scaled floor, salon on one with no scale: 'Salon' still
    # names salon's probe, not salon_2's, for the Check as for the loop.
    salon, porch = _n("Salon"), _n("Porch")
    sensors = []
    for t in ("tag", "phone"):
        sensors += [_s(f"sensor.{t}_distance_to_salon", "k1", f"{t}dev", salon, **DEAD),
                    _s(f"sensor.{t}_distance_to_salon_2", "k2", f"{t}dev", porch),
                    _s(f"sensor.{t}_distance_to_salon_3", "k3", f"{t}dev", salon)]
    sensors += [_s("sensor.watch_distance_to_salon", "k1", "watchdev", salon, **DEAD),
                _s("sensor.watch_distance_to_porch", "k2", "watchdev", porch),
                _s("sensor.watch_distance_to_salon_2", "k3", "watchdev", salon)]
    assert core.receiver_links("tag", ["salon_2"], sensors, also_placed=["salon"]) == []
    assert core.receiver_links("phone", ["salon_2"], sensors, also_placed=["salon"]) == []
    assert core.identity_links_all(["salon_2"], sensors, also_placed=["salon_2", "salon"]) == \
        {"watch": {"salon_2": "sensor.watch_distance_to_porch"}}


def test_each_link_says_whether_a_new_board_or_tracker_took_the_name():
    kind = core.identity_link_kind
    board = [_s("sensor.tag_distance_to_salon", "k1", "tagdev", **DEAD),
             _s("sensor.tag_distance_to_salon_2", "k2", "tagdev"),
             _s("sensor.tag_unfiltered_distance_to_salon", "k1", "tagdev", **DEAD),
             _s("sensor.tag_unfiltered_distance_to_salon_12", "k2", "tagdev")]
    # Home Assistant's _2 because the tracker's salon was taken: a newer board.
    assert kind("salon", "sensor.tag_distance_to_salon_2", board) == "new_board"
    assert kind("salon", "sensor.tag_unfiltered_distance_to_salon_12", board) == "new_board"
    # ... by another device of the same name: a new tracker, the same probe.
    tracker = [_s("sensor.keys_distance_to_garage_2", "k2", "newdev"),
               _s("sensor.keys_distance_to_garage", "k2", "olddev", **DEAD)]
    assert kind("garage", "sensor.keys_distance_to_garage_2", tracker) == "new_tracker"
    # Nothing took the name, or no such suffix: which name is the old one,
    # nothing says ('Probe 1' renamed 'Probe'; 'Office 2' renamed 'Office').
    assert kind("probe", "sensor.tag_distance_to_probe_1",
                [_s("sensor.tag_distance_to_probe", "k9", "tagdev")]) == "other_name"
    assert kind("office", "sensor.tag_distance_to_office_2",
                [_s("sensor.tag_distance_to_office_2", "k1", "tagdev")]) == "other_name"
    assert kind("salon", "sensor.tag_distance_to_salon_2") == "other_name"
    assert kind("bermuda_a", "sensor.tag_distance_to_esphome_a", board) == "other_name"
    assert kind("salon_2", "sensor.tag_distance_to_salon_3", board) == "other_name"
    assert kind("salon", None) == "other_name"


def test_the_note_for_each_kind_of_link():
    t, e = "tag", "sensor.tag_distance_to_salon"
    new = survey.relinked_note(t, "salon", "sensor.tag_distance_to_salon_2", kind="new_board")
    assert "newer board" in new and f"Renaming it to {e}" in new
    new = survey.relinked_note(t, "salon", "sensor.tag_distance_to_salon_2", taken=True,
                               kind="new_board")
    assert "newer board" in new and f"delete or rename {e}" in new
    other = survey.relinked_note(t, "salon", "sensor.tag_distance_to_esp32_b")
    assert "goes by another name (sensor.tag_distance_to_esp32_b)" in other
    assert "old name" not in other                 # which one is old, nothing says
    taken = survey.relinked_note(t, "salon", "sensor.tag_distance_to_esp32_b", taken=True)
    assert f"the tag's {e} is another board's" in taken
    again = survey.relinked_note(t, "salon", "sensor.tag_distance_to_salon_2", taken=True,
                                 kind="new_tracker")
    assert "added the tag again as a new device" in again and f"delete the old {e}" in again
    assert "board" not in again


def test_label_slugs_come_from_home_assistant(monkeypatch):
    monkeypatch.setattr(links, "slugify", lambda s: {"Køkken": "kokken"}.get(s, s.lower()))
    assert links.label_slug("Distance to Køkken") == "kokken"
    assert links.label_slug("Unfiltered Distance to Køkken") == "kokken"
    assert links.label_slug("Kitchen distance to Salon") == "salon"
    assert links.label_slug(None) is None and links.label_slug("Salon") is None
    assert core._scanner_text("Distance to   Salon TV ") == "Salon TV"


def test_a_receiver_on_an_unscaled_floor_is_never_taken_for_another():
    # P was 'salon', is 'attic_probe' now and placed in the attic (no scale);
    # Q is 'salon' now. The phone's attic_probe sensor is P's: never salon's.
    sensors = [_s("sensor.tag_distance_to_salon", "kp", "tagdev"),
               _s("sensor.keys_distance_to_salon", "kp", "keysdev"),
               _s("sensor.phone_distance_to_salon", "kq", "phonedev", **DEAD),
               _s("sensor.phone_distance_to_attic_probe", "kp", "phonedev")]
    layout = {"floor": [
        {"name": "Main", "scale": 0.05, "receivers": [{"entity_id": "salon"}]},
        {"name": "Attic", "scale": None, "receivers": [{"entity_id": "attic_probe"}]}]}
    assert "phone" not in links.compute_identity_links(layout, sensors)
    assert links.placed_anywhere(layout) == ["salon", "attic_probe"]


def test_two_bermuda_devices_under_one_slug_are_never_mixed():
    # Two "Nut" tags: the second device's sensors got _2 at the end.
    sensors = [_s("sensor.nut_distance_to_esphome_a", "k1", "dev1", disabled_by="user"),
               _s("sensor.nut_distance_to_esphome_a_2", "k1", "dev2"),
               _s("sensor.nut_distance_to_bermuda_b", "k2", "dev1"),
               _s("sensor.phone_distance_to_bermuda_a", "k1", "phonedev"),
               _s("sensor.phone_distance_to_bermuda_b", "k2", "phonedev")]
    assert "nut" not in core.identity_links_all(["bermuda_a", "bermuda_b"], sensors)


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


def test_a_second_refresh_drops_a_link_the_rename_fixed(monkeypatch):
    hass = _hass_with(None, _layout("bermuda_a", "bermuda_b"))
    entries = _renamed()
    monkeypatch.setattr(survey, "bermuda_distance_entries", lambda h: entries)
    links.refresh_identity_links(hass, now=1000.0)
    assert links.linked_sensors(hass, "tag") == {"bermuda_a": "sensor.tag_distance_to_esphome_a"}
    # The user renamed the tag's sensors: the names agree, nothing to link.
    for e in entries:
        e["entity_id"] = e["entity_id"].replace("_to_esphome_a", "_to_bermuda_a")
    links.refresh_identity_links(hass, now=1060.0)
    assert links.linked_sensors(hass, "tag") == {} and hass.data["bps"][IDENTITY_LINKS_KEY] == {}


def test_a_dirty_refresh_is_not_repeated(monkeypatch):
    hass = _hass_with(None, _layout("bermuda_a"))
    monkeypatch.setattr(survey, "bermuda_distance_entries", lambda h: [])
    links.refresh_identity_links(hass, now=1000.0)
    links.mark_dirty(hass)
    assert links.refresh_due(hass, now=1005.0)
    links.refresh_identity_links(hass, now=1005.0)
    assert not links.refresh_due(hass, now=1011.0)            # once a minute again
    assert links.refresh_due(hass, now=1065.0)


def test_a_saved_layout_is_seen_whatever_its_address(monkeypatch):
    """The state keeps the layout it refreshed against, so a saved layout is
    seen even when Python gives the new dict the old one's address."""
    hass = _hass_with(None, _layout("bermuda_a"))
    monkeypatch.setattr(survey, "bermuda_distance_entries", lambda h: [])
    links.refresh_identity_links(hass, now=1000.0)
    old_id = id(hass.data["bps"]["layout"])
    hass.data["bps"]["layout"] = None
    for _ in range(2000):                     # without the reference, one comes back
        new = _layout("bermuda_a", "new")
        if id(new) == old_id:
            break
    hass.data["bps"]["layout"] = new
    assert links.refresh_due(hass, now=1005.0)


def test_one_registry_listener_whatever_the_reloads():
    calls, unsubs = [], []

    def listen(event, handler):
        calls.append(event)
        unsubs.append(event)
        return lambda: unsubs.remove(event)
    hass = types.SimpleNamespace(data={"bps": {}}, bus=types.SimpleNamespace(async_listen=listen))
    bps.register_links_listener(hass)
    bps.register_links_listener(hass)                         # a reload
    assert calls == ["entity_registry_updated"] * 2 and unsubs == ["entity_registry_updated"]
    hass.data.pop("bps_links_listener_unsub")()
    assert unsubs == []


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
         "kind": "other_name", "replaced": True, "state": "2.5"}]
    assert row["status"] == "live" and row["sensor_count"] == 2
    # Disabled (no state), but in the registry: still another board's.
    del states["sensor.tag_distance_to_bermuda_a"]
    [row] = [r for r in bps._scanner_linking(hass, json.dumps(_layout("bermuda_a")))["placed"]
             if r["entity_id"] == "bermuda_a"]
    assert [s.get("replaced") for s in row["sensors"]] == [None, True]
    # Read from a _2 sensor: a newer board under the receiver's name.
    states["sensor.tag_distance_to_bermuda_a_2"] = "2.6"
    entries["sensor.tag_distance_to_bermuda_a_2"] = types.SimpleNamespace(
        entity_id="sensor.tag_distance_to_bermuda_a_2", platform="bermuda")
    hass.data["bps"][IDENTITY_LINKS_KEY] = {"tag": {"bermuda_a": "sensor.tag_distance_to_bermuda_a_2"}}
    monkeypatch.setattr(links, "distance_entries", lambda h: [
        _s("sensor.tag_distance_to_bermuda_a", "k9", "tagdev"),
        _s("sensor.tag_distance_to_bermuda_a_2", "k1", "tagdev")])
    [row] = [r for r in bps._scanner_linking(hass, json.dumps(_layout("bermuda_a")))["placed"]
             if r["entity_id"] == "bermuda_a"]
    assert [s.get("kind") for s in row["sensors"]] == [None, "new_board"]
    monkeypatch.setattr(links, "distance_entries", lambda h: [
        _s("sensor.tag_distance_to_bermuda_a", "k1", "olddev", **DEAD),
        _s("sensor.tag_distance_to_bermuda_a_2", "k1", "tagdev")])
    [row] = [r for r in bps._scanner_linking(hass, json.dumps(_layout("bermuda_a")))["placed"]
             if r["entity_id"] == "bermuda_a"]
    assert [s.get("kind") for s in row["sensors"]] == [None, "new_tracker"]
    del states["sensor.tag_distance_to_bermuda_a_2"], entries["sensor.tag_distance_to_bermuda_a_2"]
    hass.data["bps"][IDENTITY_LINKS_KEY] = {"tag": {"bermuda_a": "sensor.tag_distance_to_esphome_a"}}
    # The tag's sensor named after the receiver gone (renamed, not replaced).
    del entries["sensor.tag_distance_to_bermuda_a"]
    [row] = [r for r in bps._scanner_linking(hass, json.dumps(_layout("bermuda_a")))["placed"]
             if r["entity_id"] == "bermuda_a"]
    assert [s.get("replaced") for s in row["sensors"]] == [None, False]
    states["sensor.tag_distance_to_bermuda_a"] = "9.0"
    entries["sensor.tag_distance_to_bermuda_a"] = types.SimpleNamespace(
        entity_id="sensor.tag_distance_to_bermuda_a", platform="bermuda")
    # Without the link, the tag's sensor named after the receiver is what BPS reads.
    hass.data["bps"][IDENTITY_LINKS_KEY] = {}
    [row] = [r for r in bps._scanner_linking(hass, json.dumps(_layout("bermuda_a")))["placed"]
             if r["entity_id"] == "bermuda_a"]
    assert [s["entity_id"] for s in row["sensors"]] == [
        "sensor.phone_distance_to_bermuda_a", "sensor.tag_distance_to_bermuda_a"]
