"""The tracking shortcuts must never change an answer.

Two shortcuts keep the once-a-second tracking loop cheap:

- the zone geometry caches: a warm cache must give exactly the answer a cold
  one gives, whatever changed in the layout since it was filled;
- the per-tracker layout clone: it copies only what tracking writes (each
  receiver's distance and radius) and shares everything else with the live
  layout, so tracking must never write into the shared parts.

These tests are behavioural, so they pass with or without the shortcuts,
except test_zone_caches_never_outgrow_their_bound, which skips when there are
no caches.
"""
import asyncio
import copy
import json
import logging
import math
import time
import types

import pytest
from shapely.geometry import Point, Polygon

import bps

CACHES = ("_FLOOR_ZONE_POLY_CACHE", "_BUFFERED_POLY_CACHE", "_SNAP_REGION_CACHE")


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _clear():
    for name in CACHES:
        getattr(bps, name, {}).clear()


@pytest.fixture(autouse=True)
def _fresh_caches():
    # Each test starts cold, and leaves nothing warm behind for other tests.
    _clear()
    yield
    _clear()


def _sq(eid, x0, y0, x1, y1, **kw):
    return {"entity_id": eid, "poly": True,
            "cords": [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}], **kw}


def _data(zones, floor="G"):
    return [{"entity": "phone", "data": {"floor": [{"name": floor, "zones": copy.deepcopy(zones)}]}}]


def _one_pass(data, pts, floor):
    zp = list(bps._floor_zone_polygons(data, "phone", floor))
    out = []
    for p in pts:
        s = bps.snap_point_into_zones(zp, p)
        out.append((bps.find_zone_for_point(data, "phone", floor, p),
                    bps.find_nearest_zone(data, "phone", floor, p),
                    None if s is None else (round(s.x, 6), round(s.y, 6))))
    return out


def _answers(data, pts, floor="G"):
    """Every answer, asked twice: whatever the first pass filled in the caches,
    the second (warm) pass must give the same answers."""
    first = _one_pass(data, pts, floor)
    assert _one_pass(data, pts, floor) == first
    return first


def _poly(eid, pts, **kw):
    return {"entity_id": eid, "poly": True, "cords": [{"x": x, "y": y} for x, y in pts], **kw}


ROOM = _sq("room", 0, 0, 100, 100)
SQUARE = [(0, 0), (100, 0), (100, 100), (0, 100)]
BOWTIE = [{"x": 0, "y": 0}, {"x": 100, "y": 100}, {"x": 100, "y": 0}, {"x": 0, "y": 100}]


def _spike(tip_x):
    # A zero-width spike: make_valid drops it, so every tip_x repairs to the
    # SAME polygon, while the zone's buffer is sized from the raw points.
    return [_poly("z", [(0, 0), (100, 0), (100, 50), (tip_x, 50), (100, 50), (100, 100), (0, 100)])]


# A zone the floor cache can't key (an array name) and a draft with too few
# points: a floor holding the odd zone is built uncached, and must not be
# stored under the key of any floor an edit can turn it into.
ODD = {"entity_id": ["odd"], "poly": True, "cords": _sq("x", 200, 0, 300, 100)["cords"]}
DRAFT = {"entity_id": "draft", "poly": True, "cords": [{"x": 1, "y": 1}, {"x": 2, "y": 2}]}

# (warm-up layout, layout under test, probe points): each pair differs in one
# thing the zone geometry depends on.
PAIRS = {
    "no_go toggled": ([ROOM, _sq("void", 40, 40, 60, 60, no_go=False)],
                      [ROOM, _sq("void", 40, 40, 60, 60, no_go=True)],
                      [Point(50, 50), Point(10, 10)]),
    "poly toggled": ([{"entity_id": "z", "poly": True, "cords": BOWTIE}],
                     [{"entity_id": "z", "poly": False, "cords": BOWTIE}],
                     [Point(50, 10), Point(10, 50)]),
    "legacy rectangle marked poly": ([{"entity_id": "z", "cords": BOWTIE}],
                                     [{"entity_id": "z", "poly": True, "cords": BOWTIE}],
                                     [Point(50, 10)]),
    "zone renamed": ([_sq("kitchen", 0, 0, 100, 100)],
                     [_sq("pantry", 0, 0, 100, 100)],
                     [Point(50, 50)]),
    "zone moved": ([_sq("room", 0, 0, 100, 100)],
                   [_sq("room", 1000, 1000, 1100, 1100)],
                   [Point(500, 500), Point(1050, 1050)]),
    "zone moved up only": ([_sq("room", 0, 0, 100, 100)],
                           [_sq("room", 0, 1000, 100, 1100)],
                           [Point(50, 50), Point(50, 1050)]),
    "zone stretched under a pixel": ([_sq("room", 0, 0, 100, 100)],
                                     [_sq("room", 0, 0, 100.4, 100)],
                                     [Point(100.2, 50)]),
    "first corner dragged": ([_poly("z", SQUARE)],
                             [_poly("z", [(-50, -50)] + SQUARE[1:])],
                             [Point(-20, -20)]),
    "last corner dragged": ([_poly("z", SQUARE)],
                            [_poly("z", SQUARE[:3] + [(-50, 150)])],
                            [Point(-20, 120)]),
    "corners redrawn in another order": ([_poly("z", SQUARE)],
                                         [{"entity_id": "z", "poly": True, "cords": BOWTIE}],
                                         [Point(50, 10)]),
    "triangle edited": ([_poly("tri", [(0, 0), (100, 0), (0, 100)])],
                        [_poly("tri", [(0, 0), (100, 0), (100, 100)])],
                        [Point(80, 50)]),
    "same bounding box, other shape": ([_poly("room", [(0, 0), (100, 0), (100, 50), (50, 50), (50, 100), (0, 100)])],
                                       [ROOM],
                                       [Point(102, 75)]),
    "spike length edited": (_spike(500), _spike(300), [Point(112, 25)]),
    "overlapping zones swapped": ([_sq("a", 0, 0, 100, 100), _sq("b", 50, 0, 150, 100)],
                                  [_sq("b", 50, 0, 150, 100), _sq("a", 0, 0, 100, 100)],
                                  [Point(75, 50)]),
    # Only dead space left: the point in the void is pushed out, and one just
    # outside it (but inside the snap margin) stays put. That one is asked
    # first, so its cold answer comes from an empty snap cache.
    "room deleted, void kept": ([ROOM, _sq("void", 40, 40, 60, 60, no_go=True)],
                                [_sq("void", 40, 40, 60, 60, no_go=True)],
                                [Point(61, 50), Point(50, 50)]),
    "odd zone deleted": ([ROOM, ODD], [ROOM], [Point(250, 50)]),
    "odd zone left as a draft": ([ROOM, ODD], [ROOM, DRAFT], [Point(250, 50)]),
    "odd floor down to drafts": ([ROOM, ODD], [DRAFT, DRAFT], [Point(250, 50)]),
    "odd floor down to one draft": ([ROOM, ODD], [DRAFT], [Point(250, 50)]),
    "odd zone renamed to a plain name": ([ROOM, ODD], [ROOM, {**ODD, "entity_id": "odd"}], [Point(250, 50)]),
    "zone stretched by a hundredth": ([_sq("room", 0, 0, 100, 100)],
                                      [_sq("room", 0, 0, 100.01, 100)],
                                      [Point(100.005, 50)]),
    # Buffers 5.1 and 5.125 px around the same repaired square.
    "spike edited by a pixel": (_spike(104), _spike(105), [Point(105.11, 25)]),
    # Only the void moves: the allowed rooms are the same polygons before and after.
    "void moved inside the room": ([ROOM, _sq("void", 40, 40, 60, 60, no_go=True)],
                                   [ROOM, _sq("void", 10, 10, 30, 30, no_go=True)],
                                   [Point(50, 50), Point(20, 20)]),
    "void moved, no room": ([_sq("void", 40, 40, 60, 60, no_go=True)],
                            [_sq("void", 10, 10, 30, 30, no_go=True)],
                            [Point(50, 50), Point(20, 20)]),
}


@pytest.mark.parametrize("case", sorted(PAIRS))
def test_a_warm_cache_gives_the_cold_answer(case):
    warm, under_test, pts = PAIRS[case]
    cold = _answers(_data(under_test), pts)
    _clear()
    _answers(_data(warm), pts)            # warm every cache with the other layout
    assert _answers(_data(under_test), pts) == cold
    # The same edit written into the very zones list and zone dicts that
    # served the warm read: the caches key on what the zones say, not on
    # which objects hold them.
    _clear()
    data = _data(warm)
    _answers(data, pts)
    zones = data[0]["data"]["floor"][0]["zones"]
    edited = copy.deepcopy(under_test)
    for old, new in zip(zones, edited):
        old.clear()
        old.update(new)
    del zones[len(edited):]
    zones.extend(edited[len(zones):])
    assert _answers(data, pts) == cold


def test_a_zone_turned_no_go_stops_matching_and_snaps_out():
    _answers(_data([ROOM, _sq("void", 40, 40, 60, 60)]), [Point(50, 50)])   # warm: void allowed
    data = _data([ROOM, _sq("void", 40, 40, 60, 60, no_go=True)])
    void = Polygon([(40, 40), (60, 40), (60, 60), (40, 60)])
    for _ in range(2):                    # cold for this layout, then warm
        zp = list(bps._floor_zone_polygons(data, "phone", "G"))
        assert bps.find_zone_for_point(data, "phone", "G", Point(50, 50)) == "room"
        snapped = bps.snap_point_into_zones(zp, Point(50, 50))
        assert snapped is not None
        assert void.distance(snapped) >= bps.NO_GO_SNAP_MARGIN_PX - 1e-6


def test_each_zone_uses_its_own_buffer():
    # Two rooms; a point 2 px outside the SECOND room is inside its 5% buffer
    # (5 px) and must be reported as that room, not "unknown". The edge itself
    # is checked on cached reads too: a hundredth of a pixel either side of 405.
    data = _data([_sq("a", 0, 0, 100, 100), _sq("b", 300, 0, 400, 100)])
    for _ in range(2):                    # cold, then warm
        assert bps.find_zone_for_point(data, "phone", "G", Point(-2, 50)) == "a"
        assert bps.find_zone_for_point(data, "phone", "G", Point(402, 50)) == "b"
        assert bps.find_zone_for_point(data, "phone", "G", Point(404.99, 50)) == "b"
        assert bps.find_zone_for_point(data, "phone", "G", Point(405.01, 50)) == "unknown"
        assert bps.find_zone_for_point(data, "phone", "G", Point(410, 50)) == "unknown"


def test_only_no_go_zones_push_the_point_exactly_the_margin_out():
    data = _data([_sq("void", 40, 40, 60, 60, no_go=True)])
    void = Polygon([(40, 40), (60, 40), (60, 60), (40, 60)])
    answers = []
    for _ in range(2):                    # cold, then warm: the cached path must keep its edge
        zp = list(bps._floor_zone_polygons(data, "phone", "G"))
        snapped = bps.snap_point_into_zones(zp, Point(50, 50))
        assert snapped is not None
        assert abs(void.distance(snapped) - bps.NO_GO_SNAP_MARGIN_PX) < 1e-6
        answers.append((snapped.x, snapped.y))
        # Outside the void but within the margin: not dead space, so it stays put.
        assert bps.snap_point_into_zones(zp, Point(61, 50)) is None
        # The void's own edge is dead space; a hair outside it is not.
        on_edge = bps.snap_point_into_zones(zp, Point(60, 50))
        assert on_edge is not None
        assert abs(void.distance(on_edge) - bps.NO_GO_SNAP_MARGIN_PX) < 1e-6
        assert bps.snap_point_into_zones(zp, Point(60.01, 50)) is None
    assert answers[0] == answers[1]


@pytest.mark.parametrize("bad", [
    {"entity_id": "bad", "cords": [{"x": 5}]},
    {"entity_id": "bad", "cords": [[1, 2], [3, 4]]},
    {"entity_id": "bad", "cords": [None, None]},
    {"entity_id": "bad", "cords": [{"x": [1], "y": 2}]},
    {"entity_id": "bad"},
    {"entity_id": "bad", "cords": None},
], ids=["point without y", "points as pairs", "nones", "unhashable x", "no cords", "cords null"])
def test_a_zone_without_three_points_is_still_skipped(bad):
    # Zones with fewer than 3 points are skipped before their points are read,
    # so a broken draft zone must not take positions down with it.
    data = _data([ROOM, bad])
    assert _answers(data, [Point(50, 50), Point(150, 50)]) == [("room", "room", None),
                                                               ("unknown", "room", (100.0, 50.0))]


def test_a_zone_named_with_an_array_still_answers():
    # A hand-edited name the cache can't hash: that floor is built without the
    # cache, and answers exactly as it did before the cache existed.
    odd = {"entity_id": ["odd"], "zone_id": "z_odd", "poly": True, "cords": _sq("x", 200, 0, 300, 100)["cords"]}
    assert _answers(_data([ROOM, odd]), [Point(50, 50), Point(250, 50)]) == [("room", "room", None),
                                                                            (["odd"], ["odd"], None)]


def test_a_floor_named_with_an_array_still_answers():
    # A hand-edited floor name the cache can't hash: built uncached, as before the cache.
    data = [{"entity": "phone", "data": {"floor": [{"name": ["G"], "zones": [copy.deepcopy(ROOM)]}]}}]
    assert _answers(data, [Point(50, 50)], floor=["G"]) == [("room", "room", None)]


def test_a_moved_zone_on_an_uncached_floor_keeps_its_own_buffer():
    # A floor with an odd zone is rebuilt on every read, so its polygons are
    # thrown away and a new one may reuse an old one's memory: the buffer
    # cache must not answer for the old polygon. Repeated to give that a chance.
    before = _data([_sq("room", 0, 0, 100, 100), ODD])
    after = _data([_sq("room", 1000, 0, 1100, 100), ODD])
    for _ in range(20):
        assert bps.find_zone_for_point(before, "phone", "G", Point(103, 50)) == "room"
        assert bps.find_zone_for_point(after, "phone", "G", Point(103, 50)) == "unknown"


def test_an_odd_floor_does_not_leak_into_an_emptied_floor():
    # The uncached build must not be stored under any key a real floor has:
    # here, the key of the same floor once every zone is deleted (the "odd"
    # PAIRS cover the odd zone deleted, turned into a draft or renamed, and
    # the floor down to drafts).
    _answers(_data([ROOM, ODD]), [Point(250, 50)])
    empty = _data([])
    assert list(bps._floor_zone_polygons(empty, "phone", "G")) == []
    assert bps.find_zone_for_point(empty, "phone", "G", Point(50, 50)) == "unknown"


@pytest.mark.parametrize("before, after", [(True, 1.0), (1, True), (1.0, 1), (1, "1"), ("1", 1)],
                         ids=["True to 1.0", "1 to True", "1.0 to 1", "1 to '1'", "'1' to 1"])
def test_a_rename_to_an_equal_name_of_another_type_is_reported_as_written(before, after):
    # 1, 1.0 and True compare equal (and 1 and "1" print alike), so a hand edit
    # between them must not be answered with the old name from a warm cache.
    _answers(_data([_sq(before, 0, 0, 100, 100)]), [Point(50, 50)])
    zone, nearest, _ = _one_pass(_data([_sq(after, 0, 0, 100, 100)]), [Point(50, 50)], "G")[0]
    assert type(zone) is type(after) and type(nearest) is type(after)


def test_a_warm_cache_does_not_hide_a_zone_with_no_name():
    nameless = {"poly": True, "cords": ROOM["cords"]}
    with pytest.raises(KeyError):                                   # cold: as before the cache
        _one_pass(_data([nameless]), [Point(50, 50)], "G")
    _one_pass(_data([{"entity_id": None, **nameless}]), [Point(50, 50)], "G")
    with pytest.raises(KeyError):                                   # warm: still the same
        _one_pass(_data([nameless]), [Point(50, 50)], "G")


def test_an_early_exit_does_not_leave_half_a_floor_behind():
    # find_zone_for_point stops at the first zone that covers the point; the
    # next full read must still see every zone of the floor.
    data = _data([_sq("a", 0, 0, 100, 100), _sq("b", 200, 0, 300, 100)])
    assert bps.find_zone_for_point(data, "phone", "G", Point(50, 50)) == "a"
    assert [z[0] for z in bps._floor_zone_polygons(data, "phone", "G")] == ["a", "b"]


def test_two_floors_sharing_a_name_read_the_same_warm():
    # The panel refuses duplicate floor names, but a hand-edited file can have them.
    data = [{"entity": "phone", "data": {"floor": [
        {"name": "G", "zones": [_sq("a", 0, 0, 100, 100)]},
        {"name": "G", "zones": [_sq("b", 200, 0, 300, 100)]},
    ]}}]
    for _ in range(2):                    # cold, then warm
        assert [z[0] for z in bps._floor_zone_polygons(data, "phone", "G")] == ["a", "b"]


def test_zone_caches_never_outgrow_their_bound():
    caches = [getattr(bps, n, None) for n in CACHES]
    if any(c is None for c in caches):
        pytest.skip("no module-level zone caches")
    for i in range(1100):
        data = _data([_sq("room", 0, 0, 100 + i, 100)])
        _one_pass(data, [Point(-1000, -1000)], "G")
        assert len(bps._FLOOR_ZONE_POLY_CACHE) <= 256
        assert len(bps._SNAP_REGION_CACHE) <= 256
        assert len(bps._BUFFERED_POLY_CACHE) <= 1024


def test_the_clone_survives_the_real_update_receiver_radii():
    clone = getattr(bps, "_clone_layout_for_entity", copy.deepcopy)
    layout = {
        "floor": [{
            "name": "F", "scale": 40.0,
            "receivers": [
                {"entity_id": "a", "cords": {"x": 0, "y": 0}, "correction": 1.1, "height": 2.0},
                {"entity_id": "b", "cords": {"x": 100, "y": 0}},
                {"entity_id": "c", "cords": {"x": 0, "y": 100}, "distance": 7.0},
            ],
            "zones": [ROOM],
            "calibration": {"k": [1, 2]},
        }],
        "tracker_heights": {"phone": 1.0},
    }
    snapshot = copy.deepcopy(layout)
    states = {"sensor.phone_distance_to_a": "2.5", "sensor.watch_distance_to_a": "4.0",
              "sensor.phone_distance_to_b": "3.0", "sensor.watch_distance_to_c": "bad"}

    class St:
        def __init__(self, s):
            self.state = s
            self.attributes = {"unit_of_measurement": "m"}

    class Hass:
        data = {}
        states = type("S", (), {"get": staticmethod(lambda eid: St(states[eid]) if eid in states else None)})()

    clones = {e: clone(layout) for e in ("phone", "watch")}
    for ent, data in clones.items():
        run(bps.update_receiver_radii(Hass(), {"entity": ent, "data": data, "source": layout}))
    assert layout == snapshot                      # the live layout is never written
    pa, wa = (clones[e]["floor"][0]["receivers"][0] for e in ("phone", "watch"))
    assert pa["distance"] != wa["distance"] and pa["cords"]["r"] != wa["cords"]["r"]
    assert "distance" not in clones["watch"]["floor"][0]["receivers"][1]


# --------------------------------------------------------------------------- #
# The whole tracking loop, run over a live layout that refuses every write
# --------------------------------------------------------------------------- #
_WRITES = []

_DICT_WRITES = ("__setitem__", "__delitem__", "pop", "popitem", "clear", "update",
                "setdefault", "__ior__")
_LIST_WRITES = ("__setitem__", "__delitem__", "append", "extend", "insert", "remove",
                "pop", "clear", "sort", "reverse", "__iadd__", "__imul__")


def _refuse(kind):
    def method(self, *args, **kwargs):
        _WRITES.append(kind)
        raise AssertionError(f"tracking wrote into the live layout ({kind})")
    return method


def _plain_deepcopy(self, memo):
    # A deep copy is a new object, so it may be written: hand out a plain one.
    return copy.deepcopy(dict(self) if isinstance(self, dict) else list(self), memo)


_ReadOnlyDict = type("_ReadOnlyDict", (dict,), {
    **{m: _refuse("dict." + m) for m in _DICT_WRITES}, "__deepcopy__": _plain_deepcopy})
_ReadOnlyList = type("_ReadOnlyList", (list,), {
    **{m: _refuse("list." + m) for m in _LIST_WRITES}, "__deepcopy__": _plain_deepcopy})


def _read_only(value):
    if isinstance(value, dict):
        out = _ReadOnlyDict()
        for key, item in value.items():
            dict.__setitem__(out, key, _read_only(item))
        return out
    if isinstance(value, list):
        out = _ReadOnlyList()
        for item in value:
            list.append(out, _read_only(item))
        return out
    return value


def test_the_read_only_layout_catches_a_write():
    _WRITES.clear()
    layout = _read_only({"floor": [{"zones": [{"cords": [{"x": 1}]}]}]})
    with pytest.raises(AssertionError):
        layout["floor"][0]["zones"][0]["memo"] = 1
    with pytest.raises(AssertionError):
        layout["floor"][0]["zones"].append({})
    assert _WRITES == ["dict.__setitem__", "list.append"]
    assert copy.deepcopy(layout) == {"floor": [{"zones": [{"cords": [{"x": 1}]}]}]}
    _WRITES.clear()


SCALE = 40.0
TRACKERS = ("ro_phone", "ro_tag", "ro_watch")


def _tracking_layout(divider=200):
    return {
        "floor": [
            {
                "name": "G", "scale": SCALE,
                "receivers": [
                    {"entity_id": "g1", "cords": {"x": 0, "y": 0}, "height": 2.0, "correction": 1.1},
                    {"entity_id": "g2", "cords": {"x": 400, "y": 0}},
                    {"entity_id": "g3", "cords": {"x": 0, "y": 320}, "height": 0.5},
                    {"entity_id": "g4", "cords": {"x": 400, "y": 320}, "distance": 9.9},
                ],
                "zones": [
                    _sq("left", 0, 0, divider, 320),
                    # A legacy rectangle, corners stored in scan order.
                    {"entity_id": "right", "cords": [{"x": divider, "y": 0}, {"x": 400, "y": 320},
                                                     {"x": 400, "y": 0}, {"x": divider, "y": 320}]},
                    _sq("void", 180, 140, 220, 180, no_go=True),
                    {"entity_id": "bowtie", "poly": True,
                     "cords": [{"x": 600, "y": 0}, {"x": 700, "y": 100}, {"x": 700, "y": 0}, {"x": 600, "y": 100}]},
                    {"entity_id": "draft", "poly": True, "cords": [{"x": 1, "y": 1}, {"x": 2, "y": 2}]},
                ],
                # On the walk, so the sub-zone match runs too.
                "subzones": [{"entity_id": "desk", "parent": "left",
                              "cords": [{"x": 20, "y": 100}, {"x": 160, "y": 100},
                                        {"x": 160, "y": 220}, {"x": 20, "y": 220}]}],
                "calibration": {"source": "auto", "history": [1, 2]},
            },
            {
                "name": "U", "scale": 50.0,
                "receivers": [
                    {"entity_id": "u1", "cords": {"x": 0, "y": 0}},
                    {"entity_id": "u2", "cords": {"x": 500, "y": 0}},
                    {"entity_id": "u3", "cords": {"x": 0, "y": 400}},
                    {"entity_id": "g1", "cords": {"x": 250, "y": 200}},
                ],
                "zones": [_sq("attic", 0, 0, 500, 400)],
            },
        ],
        "tracker_heights": {"ro_phone": 1.2},
        "tracker_ref_offsets": {"ro_tag": 3.0},
        "tracker_icons": {"ro_phone": "mdi:cellphone"},
        "reading_max_age": 30,
    }


class _Stamp:
    def __init__(self, ts):
        self._ts = ts

    def timestamp(self):
        return self._ts


def _readings(cycle, now):
    """Bermuda states for one cycle: three trackers walking across floor G,
    through the no-go void, with feet, a stale reading and a broken one.
    ro_watch never hears g4 (stale), u1, u2 (broken) or u3; ro_tag never hears
    g3 or u3. Each tracker hears its own set, so a copy shared between any two
    of them shows."""
    x, y = 40 + 14 * cycle, 160.0
    states = {}

    def put(tracker, rx, metres, unit="m", age=1.0):
        value = metres / 0.3048 if unit == "ft" else metres
        states[f"sensor.{tracker}_distance_to_{rx}"] = types.SimpleNamespace(
            state=f"{value:.3f}",
            attributes={"unit_of_measurement": unit},
            last_updated=_Stamp(now - age))

    for i, (rx, rx_x, rx_y) in enumerate((("g1", 0, 0), ("g2", 400, 0), ("g3", 0, 320), ("g4", 400, 320))):
        d = math.hypot(x - rx_x, y - rx_y) / SCALE + 0.1 * math.sin(cycle + i)
        put("ro_phone", rx, d)
        if rx != "g3":
            put("ro_tag", rx, d * 0.7, unit="ft")
        put("ro_watch", rx, d * 1.05, age=120.0 if rx == "g4" else 1.0)
    for rx in ("u1", "u2", "u3"):
        put("ro_phone", rx, 9.0)
        if rx != "u3":
            put("ro_tag", rx, 9.5)
    states["sensor.ro_watch_distance_to_u2"] = types.SimpleNamespace(
        state="unknown", attributes={}, last_updated=_Stamp(now))
    return states


class _LoopDone(BaseException):
    """Ends the tracking loop at its closing sleep (it catches Exception)."""


class _Clock:
    """bps's time module, with a wall clock the test moves (the Kalman filter
    and the reading ages read it), so every run gives the same fixes."""

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


def test_tracking_never_writes_the_live_layout(monkeypatch, tmp_path, caplog):
    from conftest import make_hass

    _WRITES.clear()
    caplog.set_level(logging.INFO)
    hass = make_hass(tmp_path)
    states = {}
    hass.states = types.SimpleNamespace(get=states.get)
    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(bps, "time", clock)
    monkeypatch.setattr(bps, "_bermuda_distance_sensor_ids", lambda h: sorted(states))
    # Keep the slow-cadence diagnostics (liveness, self-test, history flush) out of it.
    for attr in ("last_liveness", "last_selftest", "last_history_flush"):
        monkeypatch.setattr(bps.update_tracked_entities, attr, 1e18, raising=False)
    for name in ("new_global_data", "tracked_entities", "apitricords"):
        monkeypatch.setattr(bps, name, copy.copy(getattr(bps, name)))
    # Per-tracker filter and floor state starts empty and is thrown away after.
    for name in ("_kf_position_state", "_floor_probability", "_floor_challenge", "_floor_dark_cycles"):
        monkeypatch.setattr(bps, name, {})
    for attr in ("last_floor", "last_r_values"):
        monkeypatch.setattr(bps.update_trilateration_and_zone, attr, {}, raising=False)
    sub_zones_seen = set()
    real_sub_zone = bps.find_sub_zone_for_point

    def _sub_zone(*args):
        found = real_sub_zone(*args)
        sub_zones_seen.add(found[0])
        return found

    monkeypatch.setattr(bps, "find_sub_zone_for_point", _sub_zone)

    async def _end_of_pass(_secs):
        raise _LoopDone

    monkeypatch.setattr(bps.asyncio, "sleep", _end_of_pass)

    # From cycle 12 a saved edit moves the left/right divider onto the walk, so
    # a floor cache still serving the first layout would publish wrong zones.
    plain = [_tracking_layout(), _tracking_layout(divider=260)]
    live = [_read_only(lay) for lay in plain]
    every_receiver = {(f["name"], r["entity_id"]) for f in plain[0]["floor"] for r in f["receivers"]}
    zones_seen = [set(), set()]          # before and after the edit
    for cycle in range(24):
        clock.now += 1.0
        layout = live[cycle >= 12]
        hass.data.setdefault("bps", {})["layout"] = layout
        # Start each pass with no published rows, so a pass that publishes
        # nothing can't hide behind the rows of an earlier one.
        bps.apitricords = []
        hass.data["bps"]["apitricords"] = []
        caplog.clear()
        states.clear()
        states.update(_readings(cycle, clock.now))
        with pytest.raises(_LoopDone):
            run(bps.update_tracked_entities(hass))
        assert not _WRITES, f"cycle {cycle}: tracking wrote into the live layout: {_WRITES}"
        errors = [r.getMessage() for r in caplog.records if "Error executing" in r.getMessage()]
        assert not errors, f"cycle {cycle}: the tracking pass failed: {errors}"
        rows = {r["ent"]: r for r in hass.data["bps"].get("apitricords", []) if r["ent"] in TRACKERS}
        assert set(rows) == set(TRACKERS), f"cycle {cycle}: no fix published for {set(TRACKERS) - set(rows)}"
        zones_seen[cycle >= 12].update((r["zone"], r["cords"][0]) for r in rows.values())
        # Each tracker worked on its own copy: it holds the readings it heard,
        # and the radii drawn from them, none of another's.
        heard, radii = ({e["entity"]: {(f["name"], r["entity_id"]) for f in e["data"]["floor"]
                                       for r in f["receivers"] if has(r)}
                         for e in bps.new_global_data}
                        for has in (lambda r: "distance" in r, lambda r: "r" in r["cords"]))
        assert heard["ro_phone"] == every_receiver, f"cycle {cycle}"
        assert heard["ro_tag"] == every_receiver - {("G", "g3"), ("U", "u3")}, f"cycle {cycle}"
        assert heard["ro_watch"] == every_receiver - {("G", "g4"), ("U", "u1"), ("U", "u2"), ("U", "u3")}, \
            f"cycle {cycle}"
        # Distance and radius go together here only because this layout saves
        # no radius, and its one saved distance (g4) is refreshed or dropped
        # each pass; update_receiver_radii does not promise it in general.
        assert radii == heard, f"cycle {cycle}"
    for lay, before in zip(live, plain):
        assert json.loads(json.dumps(lay)) == before
    assert {"left", "right"} <= {zone for seen in zones_seen for zone, _ in seen}
    # The first layout's left zone ends at x 200 (213 with its buffer): a fix
    # past 220 can only be "left" if the floor was rebuilt from the edit.
    assert any(zone == "left" and x > 220 for zone, x in zones_seen[1]), zones_seen[1]
    assert "desk" in sub_zones_seen


def test_each_pass_of_the_running_loop_starts_from_the_saved_layout(monkeypatch, tmp_path, caplog):
    # One call of the loop, three passes: a reading that goes unavailable must
    # be gone on the next pass, and so must a receiver deleted from the saved
    # layout. Each pass clones the live layout afresh, so nothing a pass wrote
    # survives into the next.
    from conftest import make_hass

    caplog.set_level(logging.INFO)
    hass = make_hass(tmp_path)
    states = {}
    hass.states = types.SimpleNamespace(get=states.get)
    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(bps, "time", clock)
    monkeypatch.setattr(bps, "_bermuda_distance_sensor_ids", lambda h: sorted(states))
    for attr in ("last_liveness", "last_selftest", "last_history_flush"):
        monkeypatch.setattr(bps.update_tracked_entities, attr, 1e18, raising=False)
    for name in ("new_global_data", "tracked_entities", "apitricords"):
        monkeypatch.setattr(bps, name, copy.copy(getattr(bps, name)))
    for name in ("_kf_position_state", "_floor_probability", "_floor_challenge", "_floor_dark_cycles"):
        monkeypatch.setattr(bps, name, {})
    for attr in ("last_floor", "last_r_values"):
        monkeypatch.setattr(bps.update_trilateration_and_zone, attr, {}, raising=False)
    errors = []
    edited = _tracking_layout()
    edited["floor"][1]["receivers"] = [r for r in edited["floor"][1]["receivers"] if r["entity_id"] != "u1"]
    hass.data.setdefault("bps", {})["layout"] = _tracking_layout()
    heard = []

    def readings():
        clock.now += 1.0
        states.clear()
        states.update(_readings(len(heard), clock.now))

    async def _between_passes(_secs):
        errors.extend(r.getMessage() for r in caplog.records if "Error executing" in r.getMessage())
        caplog.clear()
        heard.append({e["entity"]: {(f["name"], r["entity_id"]) for f in e["data"]["floor"]
                                    for r in f["receivers"] if "distance" in r}
                      for e in bps.new_global_data})
        if len(heard) == 3:
            raise _LoopDone
        readings()
        if len(heard) == 1:               # pass 2: same layout, ro_phone loses u2
            states["sensor.ro_phone_distance_to_u2"] = types.SimpleNamespace(
                state="unavailable", attributes={}, last_updated=_Stamp(clock.now))
        else:                             # pass 3: u1 deleted from the saved layout
            hass.data["bps"]["layout"] = edited

    monkeypatch.setattr(bps.asyncio, "sleep", _between_passes)
    readings()
    with pytest.raises(_LoopDone):
        run(bps.update_tracked_entities(hass))
    assert not errors, f"a tracking pass failed: {errors}"
    assert {("U", "u1"), ("U", "u2")} <= heard[0]["ro_phone"]
    assert ("U", "u2") not in heard[1]["ro_phone"]
    assert ("U", "u2") in heard[2]["ro_phone"]
    assert all(("U", "u1") not in seen for seen in heard[2].values())
