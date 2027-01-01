"""Editing a saved floor (issue #134): the pure part (floor_edit.py)."""
import pytest

from bps import floor_edit as fe
from bps import survey_core as core

EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})


def _layout(*names):
    return {"floor": [{"name": n, "scale": 80.0, "receivers": [], "zones": []} for n in names]}


@pytest.mark.parametrize("new, why", [
    (None, "Give the floor a name."),
    ("   ", "Give the floor a name."),
    ("x" * 61, "60 characters"),
    ("a/b", "can't contain"),
    ("a\\b", "can't contain"),
    ("a:b", "can't contain"),
    ('a"b', "can't contain"),
    ("a\nb", "can't contain"),
    ("a\tb", "can't contain"),
    (".hidden", "can't contain"),
    ("trailing.", "can't contain"),
    ("Upstairs", 'already a floor named "Upstairs"'),
    (" upstairs ", 'already a floor named "Upstairs"'),
    ("Ground", "already the floor's name"),
    ("  Ground ", "already the floor's name"),
])
def test_a_bad_new_name_is_refused_with_a_reason(new, why):
    name, error = fe.validate_name(_layout("Ground", "Upstairs"), "Ground", new)
    assert name is None and why in error


def test_a_good_name_is_trimmed_and_a_case_change_is_allowed():
    layout = _layout("Ground", "Upstairs")
    assert fe.validate_name(layout, "Ground", "  Main floor ") == ("Main floor", None)
    assert fe.validate_name(layout, "ground", "GROUND") == ("GROUND", None)
    assert fe.validate_name(layout, "Ground", "x" * 60) == ("x" * 60, None)
    assert fe.validate_name(layout, "Ground", "Rez-de-chaussée") == ("Rez-de-chaussée", None)
    name, error = fe.validate_name(layout, "Basement", "Cellar")
    assert name is None and 'no floor named "Basement"' in error


def test_every_spelling_of_the_floor_is_renamed():
    layout = _layout("Ground", "ground ", "Upstairs")
    # Both spellings are the same floor to BPS, so neither is a clash.
    assert fe.validate_name(layout, "GROUND", "Main") == ("Main", None)
    assert fe.rename_layout(layout, "GROUND", "Main") == 2
    assert [f["name"] for f in layout["floor"]] == ["Main", "Main", "Upstairs"]


def test_the_floors_pictures_are_found_by_name_whatever_their_extension():
    files = ["Ground.png", "ground.JPG", "Ground.txt", "Groundfloor.png", "Upstairs.webp", "Ground"]
    assert fe.floor_files(files, " ground", EXTS) == ["Ground.png", "ground.JPG"]
    assert fe.floor_files(files, "Cellar", EXTS) == []
    # Only the last dot splits the extension: "my.floor" is a name.
    assert fe.floor_files(["my.floor.png", "my.png"], "my.floor", EXTS) == ["my.floor.png"]


def test_the_calibration_state_moves_with_the_name():
    cal = {"results": {"Ground": {"floor": "Ground", "rms": 1.0}, "Upstairs": {"rms": 2.0}},
           "applied": {"ground": {"a": 1}}, "floor": "Ground",
           "receivers": {"rx1": {"floor": "Ground"}, "rx2": {"floor": "Upstairs"}}}
    assert fe.rename_calibration(cal, "Ground", "Main") is True
    assert cal["results"] == {"Main": {"floor": "Main", "rms": 1.0}, "Upstairs": {"rms": 2.0}}
    assert cal["applied"] == {"Main": {"a": 1}} and cal["floor"] == "Main"
    assert cal["receivers"]["rx1"]["floor"] == "Main" and cal["receivers"]["rx2"]["floor"] == "Upstairs"
    assert fe.rename_calibration(cal, "Cellar", "Main") is False
    assert fe.rename_calibration(None, "Ground", "Main") is False


def test_the_surveys_state_moves_and_its_plan_still_matches_its_line_up():
    reg = {"floor": "Ground", "a": [0.08, 0.0], "b": [-1000.0, 2000.0], "flip": True}
    other = {"floor": "Ground", "a": [0.09, 0.0], "b": [0.0, 0.0], "flip": False}
    state = {
        "settings": {"vacuum": "vacuum.robo", "floor": "ground"},
        "fit_for": {"map_entity": "image.m", "floor": "Ground"},
        "registration": dict(reg),
        "plan": {"floor": "Ground", "registration": core.registration_fingerprint(reg)},
        "runs": [{"id": "r1", "floor": "Ground"}, {"id": "r2", "floor": "Upstairs"}],
        "off_places": [{"floor": " GROUND", "px": [1.0, 2.0]}, {"floor": "Upstairs", "px": [3.0, 4.0]}],
    }
    assert fe.rename_survey(state, "Ground", "Main", core.registration_fingerprint) is True
    assert state["settings"]["floor"] == "Main" and state["fit_for"]["floor"] == "Main"
    assert state["registration"]["floor"] == "Main" and state["plan"]["floor"] == "Main"
    assert state["plan"]["registration"] == core.registration_fingerprint(state["registration"])
    assert [r["floor"] for r in state["runs"]] == ["Main", "Upstairs"]
    assert [p["floor"] for p in state["off_places"]] == ["Main", "Upstairs"]
    # A plan made for another line-up stays made for it: still refused.
    stale = core.registration_fingerprint(other)
    state2 = {"registration": dict(reg), "plan": {"floor": "Ground", "registration": stale}}
    fe.rename_survey(state2, "Ground", "Main", core.registration_fingerprint)
    assert state2["plan"]["registration"] == stale
    assert fe.rename_survey({"settings": {"floor": "Upstairs"}}, "Ground", "Main",
                            core.registration_fingerprint) is False
    assert fe.rename_survey(None, "Ground", "Main", core.registration_fingerprint) is False


# --------------------------------------------------------------------------- #
# The endpoints: POST /api/bps/rename_floor and /api/bps/floor_picture
# --------------------------------------------------------------------------- #
import asyncio
import inspect
import io
import json
import os
import time
import types

import bps
from bps import calibration as cal_mod
from bps import history as H
from bps import robot_calibration as robot_mod
from bps import survey
from conftest import ADMIN, make_hass

REG = {"floor": "Ground", "a": [0.08, 0.0], "b": [-1000.0, 2000.0], "flip": True, "map_entity": "image.m"}
ENT = "tag"


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _Req:
    def __init__(self, hass, body=None, form=None, user=ADMIN):
        self.app = {"hass": hass}
        self.query = {}
        self._body, self._form, self._user = body, form, user

    def get(self, key, default=None):
        return self._user if key == "hass_user" else default

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def post(self):
        return self._form


class _Upload:
    def __init__(self, filename, data=b"new picture"):
        self.filename = filename
        self.file = io.BytesIO(data)


class House:
    """A saved house with two floors, and something kept under "Ground" in
    every place BPS keys by floor name."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.hass = hass = make_hass(tmp_path)
        self.maps = tmp_path / "bps_maps"
        self.maps.mkdir()
        for name, data in (("Ground.png", b"g-png"), ("ground.webp", b"g-webp"),
                           ("Upstairs.png", b"u-png"), ("notes.txt", b"notes")):
            (self.maps / name).write_bytes(data)
        self.layout = {"floor": [
            {"name": "Ground", "scale": 80.0, "receivers": [{"entity_id": "rx1", "cords": {"x": 1, "y": 2}}],
             "zones": [], "calibration": {"source": "robot"}},
            {"name": "Upstairs", "scale": 60.0, "receivers": [], "zones": []},
        ]}
        run(bps.save_bps_data(hass, self.layout))
        cal = cal_mod.get_calibration_state(hass)
        cal["results"] = {"Ground": {"floor": "Ground", "rms": 1.0}, "Upstairs": {"rms": 2.0}}
        cal["applied"] = {"Ground": {"rx1": 1.2}}
        self.robot = robot_mod.get_robot_calibration(hass)
        run(self.robot.async_ensure_loaded())
        self.robot.data["evidence"] = [{"floor": "Ground", "run": "r1"}, {"floor": "Upstairs", "run": "r1"}]
        self.robot.data["last"] = {"Ground": {"floor": "Ground", "checked_at": 1.0}}
        self.robot.data["trim_owner"] = {ENT: "Ground"}
        self.mgr = survey.get_survey_manager(hass)
        run(self.mgr.async_ensure_loaded())
        self.mgr.data["settings"]["floor"] = "Ground"
        self.mgr.data["registration"] = dict(REG)
        self.mgr.data["plan"] = {"floor": "Ground", "registration": core.registration_fingerprint(REG)}
        self.mgr.data["runs"] = [{"id": "r1", "floor": "Ground"}, {"id": "r0", "floor": "Upstairs"}]
        self.mgr.data["off_places"] = [{"floor": "Ground", "px": [1.0, 2.0]}]
        self.hist = bps.get_position_history(hass)
        now = time.time()
        self.hist.record(ENT, now - 5, 1.0, 1.0, "Ground", 80.0)
        self.hist.record("phone", now - 5, 1.0, 1.0, "Upstairs", 60.0)
        self.hdir = bps.history_dir(hass)
        H.append_segments(self.hdir, {"20261230": [
            json.dumps({"e": ENT, "t": 1.0, "x": 0, "y": 0, "f": "Ground"}),
            json.dumps({"e": "phone", "t": 2.0, "x": 0, "y": 0, "f": "Upstairs"}),
            json.dumps({"e": ENT, "t": 3.0, "x": 0, "y": 0, "f": "ground "}),
        ], "20261229": [json.dumps({"e": "phone", "t": 0.5, "x": 0, "y": 0, "f": "Upstairs"})]})
        monkeypatch.setattr(bps, "_floor_probability", {ENT: {"Ground": 0.7, "Upstairs": 0.3}})
        monkeypatch.setattr(bps, "_floor_challenge", {ENT: {"floor": "Upstairs", "count": 2},
                                                     "phone": {"floor": "Ground", "count": 1}})
        monkeypatch.setattr(bps, "_kf_position_state", {ENT: {"floor": "Ground"}, "phone": {"floor": "Upstairs"}})
        monkeypatch.setattr(bps.update_trilateration_and_zone, "last_floor",
                            {ENT: "Ground", "phone": "Upstairs"}, raising=False)

    def rename(self, old, new, **kw):
        resp = run(bps.BPSRenameFloorAPI().post(_Req(self.hass, body={"old": old, "new": new}, **kw)))
        return resp.status, resp.json_body

    def picture(self, floor, upload):
        resp = run(bps.BPSFloorPictureAPI().post(_Req(self.hass, form={"floor": floor, "file": upload})))
        return resp.status, resp.json_body

    def files(self):
        return sorted(os.listdir(self.maps))

    def names(self):
        return [f["name"] for f in bps.get_bps_data(self.hass)["floor"]]


def test_a_rename_takes_everything_kept_under_the_name(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    status, res = house.rename("ground", "  Main floor ")
    assert status == 200, res
    assert res["name"] == "Main floor" and res["warnings"] == []
    assert res["moved"]["files"] == {"Ground.png": "Main floor.png", "ground.webp": "Main floor.webp"}
    # The pictures and the layout (receivers, zones, scale and its calibration note kept).
    assert house.files() == ["Main floor.png", "Main floor.webp", "Upstairs.png", "notes.txt"]
    assert (house.maps / "Main floor.png").read_bytes() == b"g-png"
    layout = bps.get_bps_data(house.hass)
    assert house.names() == ["Main floor", "Upstairs"]
    assert layout["floor"][0]["receivers"] == house.layout["floor"][0]["receivers"]
    assert layout["floor"][0]["scale"] == 80.0 and layout["floor"][0]["calibration"] == {"source": "robot"}
    # Calibration.
    cal = cal_mod.get_calibration_state(house.hass)
    assert set(cal["results"]) == {"Main floor", "Upstairs"} and cal["results"]["Main floor"]["floor"] == "Main floor"
    assert cal["applied"] == {"Main floor": {"rx1": 1.2}}
    # Robot calibration.
    robot = house.robot.data
    assert [s["floor"] for s in robot["evidence"]] == ["Main floor", "Upstairs"]
    assert robot["last"] == {"Main floor": {"floor": "Main floor", "checked_at": 1.0}}
    assert robot["trim_owner"] == {ENT: "Main floor"}
    # The robot survey: its plan still goes with its line-up.
    data = house.mgr.data
    assert data["settings"]["floor"] == "Main floor" and data["registration"]["floor"] == "Main floor"
    assert data["plan"]["registration"] == core.registration_fingerprint(data["registration"])
    assert [r["floor"] for r in data["runs"]] == ["Main floor", "Upstairs"]
    assert data["off_places"] == [{"floor": "Main floor", "px": [1.0, 2.0]}]
    # Everything above is saved, not just in memory.
    back = house.hass._store_backing
    keys = {k: v for k, v in back.items()}
    calib = next(v for k, v in keys.items() if "calib" in k and "robot" not in k)
    assert set(calib["results"]) == {"Main floor", "Upstairs"}
    robot_saved = next(v for k, v in keys.items() if "robot_calibration" in k)
    assert robot_saved["trim_owner"] == {ENT: "Main floor"}
    survey_saved = next(v for k, v in keys.items() if k.endswith("bps_survey") or k == "bps_survey")
    assert survey_saved["settings"]["floor"] == "Main floor"
    # The history: on disk, in memory and queued.
    rows = H.read_segments(house.hdir, H.list_day_keys(house.hdir))
    assert [(r["e"], r["f"]) for r in rows] == [("phone", "Upstairs"), (ENT, "Main floor"),
                                                ("phone", "Upstairs"), (ENT, "Main floor")]
    assert res["moved"]["history"] == 2
    assert house.hist.tracks[ENT].floors == ["Main floor"] and house.hist.tracks["phone"].floors == ["Upstairs"]
    assert all(json.loads(line)["f"] in ("Main floor", "Upstairs") for _d, _e, line in house.hist._pending)
    # The tracking loop's memory: no tracker loses its floor for a few cycles.
    assert bps._floor_probability == {ENT: {"Main floor": 0.7, "Upstairs": 0.3}}
    assert bps._floor_challenge["phone"]["floor"] == "Main floor" and bps._floor_challenge[ENT]["floor"] == "Upstairs"
    assert bps._kf_position_state == {ENT: {"floor": "Main floor"}, "phone": {"floor": "Upstairs"}}
    assert bps.update_trilateration_and_zone.last_floor == {ENT: "Main floor", "phone": "Upstairs"}


def test_a_case_change_is_a_rename_too(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    status, res = house.rename("Ground", "GROUND")
    assert status == 200, res
    assert house.files() == ["GROUND.png", "GROUND.webp", "Upstairs.png", "notes.txt"]
    assert house.names() == ["GROUND", "Upstairs"]
    assert house.mgr.data["registration"]["floor"] == "GROUND"
    assert list(cal_mod.get_calibration_state(house.hass)["applied"]) == ["GROUND"]


@pytest.mark.parametrize("old, new, status, why", [
    ("Ground", "Upstairs", 400, 'already a floor named "Upstairs"'),
    ("Ground", "a/b", 400, "can't contain"),
    ("Ground", "", 400, "Give the floor a name"),
    ("Ground", 7, 400, "Give the floor a name"),
    ("Cellar", "Main", 400, 'no floor named "Cellar"'),
    ("Ground", "notes", 200, None),            # a .txt isn't a picture: no clash
])
def test_a_bad_rename_changes_nothing(tmp_path, monkeypatch, old, new, status, why):
    house = House(tmp_path, monkeypatch)
    before = (house.files(), house.names(), json.dumps(house.mgr.data, sort_keys=True))
    got, res = house.rename(old, new)
    assert got == status, res
    if why:
        assert why in res["error"]
        assert (house.files(), house.names(), json.dumps(house.mgr.data, sort_keys=True)) == before


def test_a_picture_already_named_so_is_never_overwritten(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    (house.maps / "main.JPG").write_bytes(b"someone else's")
    status, res = house.rename("Ground", "Main")
    assert status == 409 and 'picture named "main.JPG"' in res["error"]
    assert "Ground.png" in house.files() and (house.maps / "main.JPG").read_bytes() == b"someone else's"
    assert house.names() == ["Ground", "Upstairs"]


@pytest.mark.parametrize("body", [None, "Ground", {"new": "Main"}, {"old": 3, "new": "Main"}, ValueError("bad")])
def test_a_rename_needs_both_names(tmp_path, monkeypatch, body):
    house = House(tmp_path, monkeypatch)
    resp = run(bps.BPSRenameFloorAPI().post(_Req(house.hass, body=body)))
    assert resp.status == 400 and "new name" in resp.json_body["error"]
    assert house.names() == ["Ground", "Upstairs"]


def test_no_rename_while_a_run_a_calibration_or_a_check_is_on(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    cal = cal_mod.get_calibration_state(house.hass)
    cal.update(state="sampling", mode="manual", floor="Ground")
    status, res = house.rename("Ground", "Main")
    assert status == 409 and "calibration run" in res["error"]
    cal.update(state="sampling", mode="auto")            # auto calibration samples all the time: fine
    house.robot._pending = {"ground": 1}
    status, res = house.rename("Ground", "Main")
    assert status == 409 and "checking the runs" in res["error"]
    house.robot._pending = {}
    loop = asyncio.new_event_loop()
    house.mgr.task = loop.create_future()                  # a run on its way
    status, res = house.rename("Ground", "Main")
    assert status == 409 and "robot survey is running" in res["error"]
    assert house.names() == ["Ground", "Upstairs"] and "Ground.png" in house.files()
    house.mgr.task = None
    assert house.rename("Ground", "Main")[0] == 200


def test_a_layout_that_wont_save_puts_the_pictures_back(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)

    async def broken(hass, data):
        raise OSError("disk full")
    monkeypatch.setattr(bps, "save_bps_data", broken)
    status, res = house.rename("Ground", "Main")
    assert status == 500 and "Could not save" in res["error"]
    assert house.files() == ["Ground.png", "Upstairs.png", "ground.webp", "notes.txt"]
    assert house.names() == ["Ground", "Upstairs"] and house.mgr.data["settings"]["floor"] == "Ground"
    assert bps._floor_probability[ENT] == {"Ground": 0.7, "Upstairs": 0.3}


def test_a_picture_that_wont_move_puts_the_others_back(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    real = os.replace
    calls = []

    def flaky(src, dst):
        calls.append(os.path.basename(str(src)))
        if len(calls) == 2:
            raise OSError("locked")
        return real(src, dst)
    monkeypatch.setattr(bps.os, "replace", flaky)
    status, res = house.rename("Ground", "Main")
    assert status == 500 and "picture" in res["error"]
    monkeypatch.setattr(bps.os, "replace", real)
    assert house.files() == ["Ground.png", "Upstairs.png", "ground.webp", "notes.txt"]
    assert house.names() == ["Ground", "Upstairs"]


def test_one_part_that_fails_is_reported_and_the_rest_still_moves(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)

    async def broken(old, new):
        raise RuntimeError("store gone")
    monkeypatch.setattr(house.robot, "async_rename_floor", broken)
    status, res = house.rename("Ground", "Main")
    assert status == 200 and res["warnings"] == ["robot calibration"]
    assert house.names() == ["Main", "Upstairs"] and house.mgr.data["settings"]["floor"] == "Main"
    assert H.read_segments(house.hdir, ["20261230"])[0]["f"] == "Main"


def test_a_floor_without_a_picture_renames_too(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    status, res = house.rename("Upstairs", "Attic")
    assert status == 200 and res["moved"]["files"] == {"Upstairs.png": "Attic.png"}
    os.remove(house.maps / "Attic.png")
    status, res = house.rename("Attic", "Loft")
    assert status == 200 and res["moved"]["files"] == {} and house.names() == ["Ground", "Loft"]


# ---- a new picture ----------------------------------------------------------
def test_a_new_picture_replaces_the_old_ones_and_keeps_the_layout(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    layout = json.dumps(bps.get_bps_data(house.hass), sort_keys=True)
    status, res = house.picture("ground", _Upload("photo of plan.JPG", b"jpeg bytes"))
    assert status == 200, res
    assert res == {"floor": "Ground", "file": "Ground.jpg", "removed": ["Ground.png", "ground.webp"]}
    assert house.files() == ["Ground.jpg", "Upstairs.png", "notes.txt"]
    assert (house.maps / "Ground.jpg").read_bytes() == b"jpeg bytes"
    assert json.dumps(bps.get_bps_data(house.hass), sort_keys=True) == layout
    # Same extension: written over, nothing else goes.
    status, res = house.picture("Ground", _Upload("x.jpg", b"second"))
    assert status == 200 and res["removed"] == [] and (house.maps / "Ground.jpg").read_bytes() == b"second"


def test_a_new_picture_keeps_the_files_spelling(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    os.remove(house.maps / "Ground.png")
    status, res = house.picture("Ground", _Upload("p.png"))
    assert status == 200 and res["file"] == "ground.png" and res["removed"] == ["ground.webp"]


def test_a_floor_with_no_picture_gets_one_under_its_name(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    for name in ("Ground.png", "ground.webp"):
        os.remove(house.maps / name)
    status, res = house.picture("Ground", _Upload("p.webp"))
    assert status == 200 and res["file"] == "Ground.webp" and res["removed"] == []


@pytest.mark.parametrize("floor, upload, status, why", [
    ("Cellar", _Upload("p.png"), 400, 'no floor named "Cellar"'),
    ("Ground", _Upload("p.html"), 400, "isn't a picture BPS takes"),
    ("Ground", _Upload("p"), 400, "isn't a picture BPS takes"),
    ("Ground", _Upload("p.png", b""), 400, "empty"),
    ("Ground", None, 400, "Send the floor"),
    ("", _Upload("p.png"), 400, "Send the floor"),
    (None, _Upload("p.png"), 400, "Send the floor"),
    ("Ground", "not a file", 400, "Send the floor"),
])
def test_a_bad_picture_changes_nothing(tmp_path, monkeypatch, floor, upload, status, why):
    house = House(tmp_path, monkeypatch)
    before = {n: (house.maps / n).read_bytes() for n in house.files()}
    got, res = house.picture(floor, upload)
    assert got == status and why in res["error"]
    assert {n: (house.maps / n).read_bytes() for n in house.files()} == before


def test_a_picture_too_large_is_refused(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    monkeypatch.setattr(bps, "MAX_MAP_UPLOAD_BYTES", 10)
    status, res = house.picture("Ground", _Upload("p.png", b"x" * 11))
    assert status == 413 and "too large" in res["error"]
    assert house.files() == ["Ground.png", "Upstairs.png", "ground.webp", "notes.txt"]
    assert house.picture("Ground", _Upload("p.png", b"x" * 10))[0] == 200


def test_a_picture_that_wont_write_keeps_the_old_one(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)

    def broken(src, dst):
        raise OSError("read-only")
    monkeypatch.setattr(bps.os, "replace", broken)
    status, res = house.picture("Ground", _Upload("p.jpg"))
    assert status == 500
    assert house.files() == ["Ground.png", "Upstairs.png", "ground.webp", "notes.txt"]   # no .tmp left


def test_the_floor_list_shows_every_picture_an_upload_takes(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    for name in ("b.GIF", "a.svg", "C.avif", "x.tmp", "Ground.png.tmp"):
        (house.maps / name).write_bytes(b"x")
    (house.maps / "folder.png").mkdir()
    # Ground has two pictures (Ground.png, ground.webp): the newest is its picture.
    os.utime(house.maps / "Ground.png", (1000, 1000))
    os.utime(house.maps / "ground.webp", (2000, 2000))
    resp = run(bps.BPSMapsListAPI().get(_Req(house.hass)))
    assert resp.json_body == ["a.svg", "b.GIF", "C.avif", "ground.webp", "Upstairs.png"]
    os.utime(house.maps / "Ground.png", (3000, 3000))
    resp = run(bps.BPSMapsListAPI().get(_Req(house.hass)))
    assert resp.json_body == ["a.svg", "b.GIF", "C.avif", "Ground.png", "Upstairs.png"]


# ---- the pieces --------------------------------------------------------------
def test_history_renames_a_floor_in_memory_and_in_the_queue():
    hist = H.PositionHistory(H.history_config({}))
    now = time.time()
    hist.record("a", now - 10, 1.0, 1.0, "Ground", 80.0)
    hist.record("a", now - 5, 2.0, 2.0, "Upstairs", 60.0)
    hist.record("b", now - 5, 2.0, 2.0, "Upstairs", 60.0)
    assert hist.rename_floor(" GROUND", "Main") == 1
    assert hist.tracks["a"].floors == ["Main", "Upstairs"] and hist.tracks["b"].floors == ["Upstairs"]
    queued = [json.loads(line) for _day, _e, line in hist._pending]
    assert [(r["e"], r["f"]) for r in queued] == [("a", "Main"), ("a", "Upstairs"), ("b", "Upstairs")]
    assert hist.rename_floor("Cellar", "Attic") == 0      # no floor of that name: nothing


def test_history_segments_are_rewritten_only_where_the_floor_is(tmp_path):
    d = str(tmp_path / "hist")
    H.append_segments(d, {
        "20261230": [json.dumps({"e": "a", "t": 1.0, "x": 0, "y": 0, "f": "Ground"}), "{torn",
                     json.dumps({"e": "b", "t": 2.0, "x": 0, "y": 0, "f": "Up"})],
        "20261229": [json.dumps({"e": "b", "t": 0.5, "x": 0, "y": 0, "f": "Up"}), "{torn"],
    })
    untouched = H.segment_path(d, "20261229")
    before = open(untouched, "rb").read()
    assert H.rename_floor_segments(d, "ground", "Main") == (1, [])
    assert open(untouched, "rb").read() == before             # nothing of the floor: left alone
    rows = H.read_segments(d, ["20261230"])
    assert [(r["e"], r["f"]) for r in rows] == [("a", "Main"), ("b", "Up")]
    assert not [n for n in os.listdir(d) if n.endswith(".tmp")]
    assert H.rename_floor_segments(str(tmp_path / "none"), "Ground", "Main") == (0, [])


def test_robot_calibration_follows_every_spelling_of_the_floor(tmp_path):
    hass = make_hass(tmp_path)
    robot = robot_mod.get_robot_calibration(hass)
    run(robot.async_ensure_loaded())
    robot.data["evidence"] = [{"floor": "Ground"}, {"floor": "ground "}, {"floor": "Upstairs"}]
    robot.data["last"] = {"Ground": {"floor": "Ground", "checked_at": 2.0}}
    robot.data["previous"] = {"ground": {"floor": "ground", "trim_owner": {"tag": "ground"}, "at": 1.0}}
    robot.data["joint"] = {"Upstairs": {"floor": "Upstairs", "runs": []}}
    robot.data["trim_owner"] = {"tag": "Ground", "phone": "Upstairs"}
    assert run(robot.async_rename_floor("GROUND", "Main")) is True
    assert [s["floor"] for s in robot.data["evidence"]] == ["Main", "Main", "Upstairs"]
    assert robot.data["last"] == {"Main": {"floor": "Main", "checked_at": 2.0}}
    assert robot.data["previous"]["Main"]["trim_owner"] == {"tag": "Main"}
    assert robot.data["previous"]["Main"]["floor"] == "Main"
    assert robot.data["joint"] == {"Upstairs": {"floor": "Upstairs", "runs": []}}
    assert robot.data["trim_owner"] == {"tag": "Main", "phone": "Upstairs"}
    # Nothing under either name: nothing moves. (Never onto a floor that
    # exists: the server refuses that rename before it gets here.)
    assert run(robot.async_rename_floor("Cellar", "Attic")) is False


def test_the_survey_saves_what_it_renamed(tmp_path):
    hass = make_hass(tmp_path)
    mgr = survey.get_survey_manager(hass)
    run(mgr.async_ensure_loaded())
    saves = []

    async def save():
        saves.append(json.loads(json.dumps(mgr.data)))
    mgr._save = save
    assert run(mgr.async_rename_floor_locked("Ground", "Main")) is False and saves == []
    mgr.data["settings"]["floor"] = "Ground"
    assert run(mgr.async_rename_floor_locked("ground", "Main")) is True
    assert saves[-1]["settings"]["floor"] == "Main"


# --------------------------------------------------------------------------- #
# The panel (script.js slices under node)
# --------------------------------------------------------------------------- #
import re
from pathlib import Path

ROOT = Path(bps.__file__).parent
SCRIPT = (ROOT / "frontend" / "script.js").read_text(encoding="utf-8")
HTML = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")


def _js_helpers():
    from test_panel_js import NODE, _fn, _node
    if NODE is None:
        pytest.skip("node not installed")
    same = re.search(r"\n    const sameFloorName = .*?;\n", SCRIPT, re.S).group(0)
    return _fn, _node, same + _fn("removeExtension")


def _listener(element, event="click"):
    """The body of element.addEventListener(event, async () => {...}), as an
    expression: its handler."""
    start = SCRIPT.index(f"    {element}.addEventListener('{event}', ")
    end = SCRIPT.index("\n    });\n", start)
    return SCRIPT[start + len(f"    {element}.addEventListener('{event}', "):end] + "\n    }"


def test_the_panel_checks_a_new_name_as_the_server_does(tmp_path):
    _fn, _node, base = _js_helpers()
    js = base + _fn("floorRenameProblem") + _fn("floorPictureAspectNote") + r"""
const floors = [{ name: "Ground" }, { name: "Upstairs" }];
const p = (n) => floorRenameProblem(n, "Ground", floors);
console.log(JSON.stringify({
  ok: [p("Main"), p("GROUND"), p("x".repeat(60)), p("Rez-de-chaussee")],
  bad: [p(""), p("  "), p("x".repeat(61)), p("a/b"), p("a\\b"), p("a:b"), p('a"b'), p("a\nb"), p(".x"), p("x."),
        p("Ground"), p("upstairs"), p(" Upstairs ")],
  aspect: [floorPictureAspectNote({ w: 2000, h: 1000 }, { w: 4000, h: 2004 }),
           floorPictureAspectNote({ w: 2000, h: 1000 }, { w: 2000, h: 1500 }),
           floorPictureAspectNote({ w: 0, h: 0 }, { w: 2000, h: 1500 })],
}));
"""
    out = _node(tmp_path, js)
    assert out["ok"] == [""] * 4
    bad = out["bad"]
    assert bad[0] == bad[1] == "Give the floor a name."
    assert "60 characters" in bad[2]
    assert all("can't contain" in b for b in bad[3:10])
    assert bad[10] == "That is already the floor's name."
    assert bad[11] == bad[12] == 'There is already a floor named "Upstairs".'
    assert out["aspect"][0] == "" and out["aspect"][2] == ""
    assert re.search(r"2000.{1,3}1000 before, 2000.{1,3}1500 now", out["aspect"][1]) and "top-left corner" in out["aspect"][1]


def test_the_panel_offers_the_buttons_for_a_saved_floor_only(tmp_path):
    _fn, _node, base = _js_helpers()
    js = base + _fn("savedFloorFile") + _fn("floorEditUpdate") + _fn("floorEditBlocked") + r"""
const el = () => ({ style: {}, disabled: false, readOnly: false, title: "" });
const floorEditRow = el(), floorRenameBtn = el(), floorPictureBtn = el(), mapname = el();
const mapSelector = { options: [{ value: "" }, { value: "ground.png" }, { value: "Upstairs.webp" }] };
const saveButton = { isConnected: false };
let SelMapName = "Ground", new_floor = false, saveInFlight = false, adjustPreview = null,
    floorPicturePreview = null, floorRenaming = false, floorPictureSaving = false;
let finalcords = { floor: [{ name: "Ground" }, { name: "Upstairs" }, { name: "Draft" }] };
const view = () => { floorEditUpdate(); return { shown: floorEditRow.style.display, ro: mapname.readOnly,
  dis: floorRenameBtn.disabled && floorPictureBtn.disabled, blocked: floorEditBlocked() }; };
const out = {};
out.saved = view();
SelMapName = "Draft"; out.noPicture = view();                 // in the layout, never saved with a picture
SelMapName = "Ground"; new_floor = true; out.newUpload = view(); new_floor = false;
finalcords = { floor: [{ name: "Upstairs" }] }; out.notInLayout = view();
finalcords = { floor: [{ name: "Ground" }] };
SelMapName = ""; out.none = view(); SelMapName = "Ground";
saveButton.isConnected = true; out.unsaved = view(); saveButton.isConnected = false;
saveInFlight = true; out.saving = view(); saveInFlight = false;
adjustPreview = {}; out.adjust = view(); adjustPreview = null;
floorPicturePreview = {}; out.preview = view(); floorPicturePreview = null;
floorRenaming = true; out.renaming = view(); floorRenaming = false;
floorPictureSaving = true; out.keeping = view(); floorPictureSaving = false;
out.file = [savedFloorFile(" GROUND"), savedFloorFile("upstairs"), savedFloorFile("Cellar"), savedFloorFile("")];
console.log(JSON.stringify(out));
"""
    out = _node(tmp_path, js)
    assert out["saved"] == {"shown": "", "ro": True, "dis": False, "blocked": ""}
    for key in ("noPicture", "newUpload", "notInLayout", "none"):
        assert out[key]["shown"] == "none" and out[key]["ro"] is False, key
    assert "Save Floor Plan first" in out["unsaved"]["blocked"]
    assert "still on its way" in out["saving"]["blocked"]
    assert "Adjust" in out["adjust"]["blocked"]
    assert "new picture" in out["preview"]["blocked"] and out["preview"]["dis"] is True
    assert "being renamed" in out["renaming"]["blocked"] and out["renaming"]["dis"] is True
    assert "still on its way" in out["keeping"]["blocked"]
    assert out["file"] == ["ground.png", "Upstairs.webp", "", ""]


def _rename_harness(reply, prompt='"  Main  "', blocked='""', switch="", reload_ok="true", reread="", server=""):
    _fn, _node, _base = _js_helpers()
    return _fn("floorRenamingSet") + _fn("floorEditReread") + r"""
const toasts = [], posts = [], reloads = [], local = [], resync = [];
const bpsToast = (m) => toasts.push(m);
const BPS_DENIED_TEXT = "DENIED";
const bpsDenied = (r) => r.status === 403 && r.denied;
// The open floor is its picture's file name ("ground.png"); the layout spells it "Ground".
let SelMapName = "ground", floorRenaming = false, updates = 0, promptCurrent = null;
let finalcords = { floor: [{ name: "Ground" }, { name: "Upstairs" }] };
const tracePointsByDevice = new Map([["tag", [{ floor: "Ground" }]]]);
const floorMapPanel = { inert: false, busy: null, setAttribute(k, v) { this.busy = v; }, removeAttribute() { this.busy = null; } };
const floorEditUpdate = () => { updates++; };
const floorEditBlocked = () => %s;
const floorRenameProblem = (text, current) => { promptCurrent = current; return ""; };
const bpsPromptText = async (msg, opts) => { opts.check("x"); %s return %s; };
let inertDuring = null;
const bpsFetch = async (url, opts) => { inertDuring = [floorMapPanel.inert, floorMapPanel.busy, floorRenaming];
  posts.push({ url, opts }); const r = %s; if (r === "THROW") throw new Error("gone"); return r; };
const floorEditReload = async (name, layoutToo) => { reloads.push([name, layoutToo, floorRenaming]); return %s; };
let marked = null;
const floorEditRenameLocal = (old, name, renames, marks) => { local.push([old, name, renames]);
  marked = marks instanceof Map && marks.get("tag") === tracePointsByDevice.get("tag")[0];
  tracePointsByDevice.get("tag").push({ floor: name });     // a later point: not the mark
  if (sameFloorName(SelMapName, old)) SelMapName = name; };
const pollCalibration = () => resync.push("calibration");
let scannerLinkingLoading = false;
const loadScannerLinking = () => resync.push("linking");
const fetchBPSData = async () => { resync.push("layout"); %s return true; };
const getSavedMaps = async () => { resync.push("list"); %s return true; };
const sameFloorName = (a, b) => String(a).trim().toLowerCase() === String(b).trim().toLowerCase();
const handler = %s;
handler().then(() => console.log(JSON.stringify({ toasts, posts: posts.map(p => ({ url: p.url,
  method: p.opts.method, body: JSON.parse(p.opts.body) })), reloads, local, resync, promptCurrent,
  renaming: floorRenaming, updates, inertDuring, inertAfter: floorMapPanel.inert, busyAfter: floorMapPanel.busy,
  marked })));
""" % (blocked, switch, prompt, reply, reload_ok, server, reread, _listener("floorRenameBtn"))


def test_the_rename_button_sends_the_names_and_reloads_the_floor(tmp_path):
    _fn, _node, _base = _js_helpers()
    ok = ('{ ok: true, status: 200, json: async () => ({ name: "Main", moved: {}, warnings: ["robot survey"], '
          'renames: 4 }) }')
    out = _node(tmp_path, _rename_harness(ok))
    # The layout's spelling goes to the server and to the dialog's check.
    assert out["posts"] == [{"url": "/api/bps/rename_floor", "method": "POST", "body": {"old": "Ground", "new": "Main"}}]
    assert out["promptCurrent"] == "Ground"
    # Nothing on the map tab can be touched while it's on its way.
    assert out["inertDuring"] == [True, "true", True] and out["inertAfter"] is False and out["busyAfter"] is None
    # The tab stays inert until the renamed layout is read back, then comes back.
    assert out["reloads"] == [["Main", True, True]] and out["renaming"] is False and out["updates"] >= 2
    assert out["local"] == [["Ground", "Main", 4]] and out["resync"] == []
    assert out["marked"] is True                    # each trace's newest point when it was sent
    assert out["toasts"] == ['Renamed to "Main". Its robot survey kept the old name: the Home Assistant log says why.']
    # Renamed, but the layout couldn't be read back: say so.
    out = _node(tmp_path, _rename_harness(ok, reload_ok="false"))
    assert len(out["toasts"]) == 1 and "couldn't read it back" in out["toasts"][0]
    # Refused: the server's reason, nothing reloaded.
    bad = '{ ok: false, status: 409, json: async () => ({ error: "A robot survey is running." }) }'
    out = _node(tmp_path, _rename_harness(bad))
    assert out["toasts"] == ["A robot survey is running."] and out["reloads"] == [] and out["renaming"] is False
    assert out["local"] == [] and out["resync"] == [] and out["inertAfter"] is False
    denied = '{ ok: false, status: 403, denied: true, json: async () => ({}) }'
    assert _node(tmp_path, _rename_harness(denied))["toasts"] == ["DENIED"]
    # A proxy that gave up may have let it through: the floors are read again.
    proxy = '{ ok: false, status: 504, json: async () => { throw new Error("html"); } }'
    out = _node(tmp_path, _rename_harness(proxy))
    assert out["resync"] == ["layout", "list"] and out["toasts"] == ["Could not rename the floor."]
    assert out["local"] == [] and out["reloads"] == [] and out["inertAfter"] is False
    # ... and it had: the open floor follows, as when the answer comes.
    through = 'finalcords = { floor: [{ name: "Main" }, { name: "Upstairs" }], floor_renames: 1 };'
    for reply in (proxy, '"THROW"'):
        out = _node(tmp_path, _rename_harness(reply, server=through))
        assert out["local"] == [["Ground", "Main", None]] and out["reloads"] == [["Main", False, True]]
        assert out["toasts"] == ['Renamed to "Main".'] and out["renaming"] is False and out["inertAfter"] is False
        assert out["resync"] == ["layout", "list", "calibration", "linking"] and out["marked"] is True
    # ... even when the floor list couldn't be read back: the layout says so.
    out = _node(tmp_path, _rename_harness(proxy, server=through, reread='throw new TypeError("gone");'))
    assert out["local"] == [["Ground", "Main", None]] and len(out["toasts"]) == 1
    assert "couldn't read the floor list back" in out["toasts"][0]
    # A change of case only, checked by its exact spelling.
    upper = 'finalcords = { floor: [{ name: "GROUND" }, { name: "Upstairs" }], floor_renames: 1 };'
    out = _node(tmp_path, _rename_harness(proxy, prompt='"GROUND"', server=upper))
    assert out["local"] == [["Ground", "GROUND", None]] and out["toasts"] == ['Renamed to "GROUND".']
    out = _node(tmp_path, _rename_harness(proxy, prompt='"GROUND"'))
    assert out["local"] == [] and out["toasts"] == ["Could not rename the floor."]
    # No answer: it may have gone through, so the floors are read again.
    out = _node(tmp_path, _rename_harness('"THROW"'))
    assert out["resync"] == ["layout", "list"] and out["reloads"] == [] and out["renaming"] is False
    assert len(out["toasts"]) == 1 and "the floor list is read again" in out["toasts"][0]
    # ... and Home Assistant still gone: the buttons come back, and the page says to reload.
    out = _node(tmp_path, _rename_harness('"THROW"', reread='throw new TypeError("Failed to fetch");'))
    assert out["renaming"] is False and out["inertAfter"] is False and out["updates"] >= 3
    assert len(out["toasts"]) == 1 and "Reload the page before changing anything" in out["toasts"][0]
    # Cancelled, blocked, or another floor opened while the dialog was up: nothing is sent.
    assert _node(tmp_path, _rename_harness(ok, prompt="undefined"))["posts"] == []
    out = _node(tmp_path, _rename_harness(ok, blocked='"Save Floor Plan first."'))
    assert out["posts"] == [] and out["toasts"] == ["Save Floor Plan first."]
    out = _node(tmp_path, _rename_harness(ok, switch='SelMapName = "Upstairs";'))
    assert out["posts"] == [] and out["toasts"] == ["Another floor is open now."]


def _keep_harness(script):
    _fn, _node, _base = _js_helpers()
    return _node, _fn("keepFloorPicture") + r"""
const toasts = [], posts = [], reloads = [], cancels = [];
const bpsToast = (m) => toasts.push(m);
const BPS_DENIED_TEXT = "DENIED";
const bpsDenied = (r) => r.status === 403;
const btn = () => ({ disabled: false });
const keepBtn = btn(), cancelBtn = btn();
const saveButton = { isConnected: false };
const document = { getElementById: (id) => id === "bpsPictureKeep" ? keepBtn : id === "bpsPictureCancel" ? cancelBtn : null };
class FormData { constructor() { this.parts = []; } append(k, v, n) { this.parts.push([k, typeof v === "string" ? v : n]); } }
let SelMapName = "Ground", floorPictureSaving = false;
let reply;
let floorPicturePreview = { file: { name: "plan.jpg" }, url: "blob:x", floor: "Ground" };
const sameFloorName = (a, b) => String(a).toLowerCase() === String(b).toLowerCase();
const cancelFloorPicture = async (reload) => { cancels.push(reload); floorPicturePreview = null; };
const floorEditReload = async (name, layoutToo) => { reloads.push([name, layoutToo, floorPictureSaving]); return true; };
const getSavedMaps = async () => { reloads.push(["list"]); };
const plForgetImages = () => {};
let updates = 0;
const floorEditUpdate = () => { updates++; };
let onSend = () => {};
const bpsFetch = async (url, opts) => { posts.push({ url, parts: opts.body.parts, method: opts.method,
  busy: [keepBtn.disabled, cancelBtn.disabled], saving: floorPictureSaving }); onSend(); return reply; };
(async () => {
  const out = {};
""" + script + r"""
  console.log(JSON.stringify(out));
})();
"""


def test_keeping_a_picture_sends_it_and_only_rereads_the_list_and_picture(tmp_path):
    _node, js = _keep_harness(r"""
  reply = { ok: false, status: 400, json: async () => ({ error: "That picture is empty." }) };
  await keepFloorPicture();
  out.refused = { toasts: toasts.splice(0), keep: keepBtn.disabled, cancel: cancelBtn.disabled,
                  preview: !!floorPicturePreview, reloads: reloads.splice(0), saving: floorPictureSaving };
  reply = { ok: true, status: 200, json: async () => ({ floor: "Ground", file: "Ground.jpg", removed: [] }) };
  await keepFloorPicture();
  out.kept = { toasts: toasts.splice(0), posts, cancels, reloads: reloads.splice(0), preview: floorPicturePreview,
               saving: floorPictureSaving };
  await keepFloorPicture();                       // nothing on show: nothing sent
  out.after = posts.length;
""")
    out = _node(tmp_path, js)
    assert out["refused"] == {"toasts": ["That picture is empty."], "keep": False, "cancel": False,
                              "preview": True, "reloads": [], "saving": False}
    kept = out["kept"]
    # Keep and Cancel are both greyed out while it's on its way, and the panel knows it is.
    assert kept["posts"][-1] == {"url": "/api/bps/floor_picture", "method": "POST", "busy": [True, True],
                                 "saving": True, "parts": [["floor", "Ground"], ["file", "plan.jpg"]]}
    assert kept["cancels"] == [False] and kept["reloads"] == [["Ground", False, True]] and kept["preview"] is None
    assert kept["toasts"] == ['"Ground" has its new picture.'] and kept["saving"] is False
    assert out["after"] == 2


def test_keeping_a_picture_leaves_another_floors_new_picture_alone(tmp_path):
    # While A's picture uploads, another floor is opened (A's preview goes)
    # and gets a new picture of its own: A's answer mustn't drop B's.
    _node, js = _keep_harness(r"""
  reply = { ok: true, status: 200, json: async () => ({ floor: "Ground", file: "Ground.jpg", removed: [] }) };
  onSend = () => { SelMapName = "Upstairs";
                   floorPicturePreview = { file: { name: "b.png" }, url: "blob:b", floor: "Upstairs" }; };
  await keepFloorPicture();
  out.r = { cancels, preview: floorPicturePreview && floorPicturePreview.floor, reloads, toasts };
""")
    out = _node(tmp_path, js)["r"]
    assert out["cancels"] == [] and out["preview"] == "Upstairs" and out["reloads"] == [["list"]]
    assert out["toasts"] == ['"Ground" has its new picture.']


def test_keeping_a_picture_waits_for_unsaved_edits(tmp_path):
    _node, js = _keep_harness(r"""
  saveButton.isConnected = true;
  await keepFloorPicture();
  out.r = { posts: posts.length, toasts, preview: !!floorPicturePreview };
""")
    out = _node(tmp_path, js)["r"]
    assert out == {"posts": 0, "toasts": ["Save Floor Plan first (or reload the page to drop the changes)."],
                   "preview": True}


def test_the_panel_forgets_the_old_name_in_its_trace_and_history(tmp_path):
    _fn, _node, base = _js_helpers()
    js = base + _fn("floorEditRenameLocal") + r"""
const tracePointsByDevice = new Map([["tag", [{ x: 1, y: 1, floor: "ground" }, { x: 2, y: 2, floor: "Up" },
                                              { x: 3, y: 3 }]]]);
const historyState = { data: { floors: ["Up", "Ground "] } };
const historyLoad = async () => {};
let finalcords = { floor: [{ name: "Ground" }, { name: "Up" }], floor_renames: 2 };
let SelMapName = "ground";
const mapname = { value: "ground" };
floorEditRenameLocal("Ground", "Main", 3);
const one = { floors: finalcords.floor.map(f => f.name), count: finalcords.floor_renames, open: SelMapName,
              box: mapname.value };
SelMapName = mapname.value = "Up";
floorEditRenameLocal("Main", "Attic", undefined);
floorEditRenameLocal("Nowhere", "Other", 7);      // 3 + 1 is 4: renames made elsewhere are in it
console.log(JSON.stringify({ trace: tracePointsByDevice.get("tag").map(p => p.floor || null),
                             hist: historyState.data.floors, one,
                             two: { floors: finalcords.floor.map(f => f.name), count: finalcords.floor_renames,
                                    open: SelMapName, box: mapname.value } }));
"""
    out = _node(tmp_path, js)
    assert out["trace"] == ["Attic", "Up", None] and out["hist"] == ["Up", "Attic"]
    # Its layout and the open floor too, so a read back that fails saves nothing old.
    assert out["one"] == {"floors": ["Main", "Up"], "count": 3, "open": "Main", "box": "Main"}
    # Another floor open stays so; no count from the server leaves the one it has.
    assert out["two"] == {"floors": ["Attic", "Up"], "count": 3, "open": "Up", "box": "Up"}


def test_no_edit_starts_on_a_picture_not_kept_yet(tmp_path):
    _fn, _node, _base = _js_helpers()
    js = _fn("checkCanvasImage") + r"""
const toasts = []; const bpsToast = (m) => toasts.push(m);
const canvas = { width: 2000, height: 1000 };
let floorPicturePreview = { floor: "Ground" }, floorRenaming = false, floorPictureSaving = false;
const a = checkCanvasImage();
floorPicturePreview = null;
const b = checkCanvasImage();
floorRenaming = true;
const c = checkCanvasImage();
floorRenaming = false; floorPictureSaving = true;
const d = checkCanvasImage();
console.log(JSON.stringify({ a, b, c, d, toasts }));
"""
    assert _node(tmp_path, js) == {"a": False, "b": True, "c": False, "d": False,
                                   "toasts": ["Keep or cancel the new picture first.", "The floor is being renamed.",
                                              "The new picture is still on its way."]}
    # Adjust and a receiver drag check it too.
    adjust = SCRIPT[SCRIPT.index("    async function openAdjustPreview(target) {"):]
    assert adjust.index("if (floorPicturePreview) { bpsToast('Keep or cancel the new picture first.'); return; }") \
        < adjust.index("if (target === 'subzones') {")
    assert "hit && !surveyTabShown() && !floorPicturePreview\n            && !floorRenaming && !floorPictureSaving) {" in SCRIPT
    assert adjust.index("if (floorPictureSaving) { bpsToast('The new picture is still on its way.'); return; }") \
        < adjust.index("if (target === 'subzones') {")


def test_the_panel_has_the_floor_edit_controls():
    for element in ('id="floorEditRow"', 'id="floorRename"', 'id="floorPicture"', 'id="floorPictureFile"'):
        assert element in HTML
    assert re.search(r'<input type="file" id="floorPictureFile" accept="[^"]*\.gif[^"]*\.svg[^"]*" hidden>', HTML)
    for name in ("floorEditRow", "floorRename", "floorPicture", "floorPictureFile"):
        assert f"document.getElementById('{name}')" in SCRIPT
    # Every way the open floor changes drops a new picture on show and
    # re-decides the buttons.
    select = SCRIPT[SCRIPT.index("    async function selectExistingMap(value) {"):]
    assert select.index("cancelFloorPicture(false);") < select.index("const seq = ++floorImageSeq;")
    assert "floorEditUpdate();\n        const src = await fetchFloorImage(value);" in select
    for marker in ("upload.addEventListener('change'", "clearCanvasButton.addEventListener('click'"):
        body = SCRIPT[SCRIPT.index(marker):SCRIPT.index("\n    });\n", SCRIPT.index(marker))]
        assert "cancelFloorPicture(false);" in body and "floorEditUpdate()" in body, marker
    # Delete refuses while a new picture is on show or on its way (its save
    # could fail and leave the preview gone with the old picture's frame).
    marker = 'deleteButton.addEventListener("click"'
    body = SCRIPT[SCRIPT.index(marker):SCRIPT.index("\n    });\n", SCRIPT.index(marker))]
    assert body.index("if (floorPicturePreview || floorPictureSaving) {") < body.index("savedata(true)")
    assert "floorEditUpdate()" in body
    assert SCRIPT.count("getSavedMaps().then(floorEditUpdate);") == 2
    # The bar sits clear of a tool's Save / Cancel.
    assert "actions.className = 'bps-adjust-actions bps-picture-actions';" in SCRIPT
    assert ".bps-adjust-actions.bps-picture-actions { left: auto; right: 10px; }" in \
        (ROOT / "frontend" / "bpsstyle.css").read_text(encoding="utf-8")


def test_a_picture_in_another_case_of_the_same_name_is_never_deleted(tmp_path, monkeypatch):
    # ground.webp is there; the new .webp is written as Ground.webp (the
    # floor's first picture's spelling). On a disk that ignores case those
    # are one file: removing "the other copy" would delete the new picture.
    house = House(tmp_path, monkeypatch)
    status, res = house.picture("Ground", _Upload("p.webp", b"fresh webp"))
    assert status == 200 and res["file"] == "Ground.webp" and "Ground.png" in res["removed"]
    webp = [n for n in house.files() if n.lower() == "ground.webp"]
    assert len(webp) == 1 and (house.maps / webp[0]).read_bytes() == b"fresh webp"
    assert "Ground.png" not in house.files()


# --------------------------------------------------------------------------- #
# What the adversarial review found (each test fails on the code before it)
# --------------------------------------------------------------------------- #
def _post_rename(house, old="Ground", new="Main"):
    return bps.BPSRenameFloorAPI().post(_Req(house.hass, body={"old": old, "new": new}))


def test_two_pictures_that_would_get_one_name_are_refused(tmp_path, monkeypatch):
    # Ground.png and ground.PNG side by side (a disk that tells case apart):
    # both would become Main.png, and the second would overwrite the first.
    house = House(tmp_path, monkeypatch)
    monkeypatch.setattr(bps, "_list_maps", lambda path: ["Ground.png", "ground.PNG", "Upstairs.png"])
    status, res = house.rename("Ground", "Main")
    assert status == 409 and "Ground.png and ground.PNG" in res["error"] and "Change picture" in res["error"]
    assert house.names() == ["Ground", "Upstairs"] and "Ground.png" in house.files()


def test_a_floor_without_a_picture_takes_the_one_under_its_new_name(tmp_path, monkeypatch):
    # The way out when the layout lost a rename: nothing to move, so the
    # picture already named so is the floor's.
    house = House(tmp_path, monkeypatch)
    os.remove(house.maps / "Upstairs.png")
    (house.maps / "attic.jpg").write_bytes(b"attic")
    status, res = house.rename("Upstairs", "Attic")
    assert status == 200 and res["moved"]["files"] == {} and house.names() == ["Ground", "Attic"]
    assert (house.maps / "attic.jpg").read_bytes() == b"attic"


def _save_layout(house, layout):
    form = {"coordinates": json.dumps(layout), "new_floor": "false"}
    return run(bps.BPSSaveAPIText().post(_Req(house.hass, form=form)))


def test_a_layout_saved_from_before_a_rename_is_refused(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    before = json.loads(json.dumps(bps.get_bps_data(house.hass)))
    status, res = house.rename("Ground", "Main")
    assert status == 200 and res["renames"] == 1 and bps.get_bps_data(house.hass)["floor_renames"] == 1
    resp = _save_layout(house, before)                     # a panel left open since
    assert resp.status == 409 and "A floor was renamed since this page was loaded" in resp.body_text
    assert "Reload the page" in resp.body_text and house.names() == ["Main", "Upstairs"]
    # A panel that has the rename saves; so does one that makes a new "Ground".
    fresh = json.loads(json.dumps(bps.get_bps_data(house.hass)))
    assert _save_layout(house, fresh).status == 200
    fresh["floor"].append({"name": "ground", "scale": 50, "receivers": [], "zones": []})
    assert _save_layout(house, fresh).status == 200 and house.names() == ["Main", "Upstairs", "ground"]


def test_a_layout_from_before_any_of_several_renames_is_refused(tmp_path, monkeypatch):
    # Names can't tell: two floors swapping names, or a rename undone, give
    # a layout with every name it had. The count can.
    house = House(tmp_path, monkeypatch)
    before = json.loads(json.dumps(bps.get_bps_data(house.hass)))
    assert house.rename("Ground", "Main")[0] == 200
    middle = json.loads(json.dumps(bps.get_bps_data(house.hass)))
    assert house.rename("Upstairs", "Ground")[0] == 200
    assert house.rename("Main", "Upstairs")[0] == 200
    assert house.names() == ["Upstairs", "Ground"]
    for stale in (before, middle):
        assert _save_layout(house, stale).status == 409
    assert house.names() == ["Upstairs", "Ground"] and bps.get_bps_data(house.hass)["floor_renames"] == 3


def test_the_rename_count_holds_across_a_restart(tmp_path, monkeypatch):
    # It's in the layout, not in memory: a page left open over a restart
    # is refused too. A layout with no count, or a bad one, counts 0.
    house = House(tmp_path, monkeypatch)
    before = json.loads(json.dumps(bps.get_bps_data(house.hass)))
    assert house.rename("Ground", "Main")[0] == 200
    house.hass.data.pop(bps._RENAMED_FLOORS, None)
    assert _save_layout(house, before).status == 409
    assert [bps._layout_renames(x) for x in ({}, {"floor_renames": "3"}, {"floor_renames": True},
                                              {"floor_renames": -2}, None, {"floor_renames": 4})] == [0, 0, 0, 0, 0, 4]


def test_a_rename_runs_to_its_end_when_the_request_goes(tmp_path, monkeypatch):
    # Home Assistant cancels a handler when the page closes mid-request.
    house = House(tmp_path, monkeypatch)
    lock = asyncio.Lock()
    monkeypatch.setattr(bps, "BPS_FILE_LOCK", lock)

    async def scenario():
        await lock.acquire()
        handler = asyncio.ensure_future(_post_rename(house))
        for _ in range(30):
            await asyncio.sleep(0)
        inner = list(bps._FLOOR_EDIT_TASKS)
        handler.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        gone = handler.cancelled()
        lock.release()
        return gone, await inner[0]

    gone, resp = run(scenario())
    assert gone and resp.status == 200
    assert house.names() == ["Main", "Upstairs"] and house.mgr.data["settings"]["floor"] == "Main"
    assert H.read_segments(house.hdir, ["20261230"])[0]["f"] == "Main"


@pytest.mark.parametrize("which", ["survey", "robot check", "layout", "history"])
def test_a_rename_waits_for_every_lock_it_takes(tmp_path, monkeypatch, which):
    house = House(tmp_path, monkeypatch)
    file_lock = asyncio.Lock()
    monkeypatch.setattr(bps, "BPS_FILE_LOCK", file_lock)
    locks = {"survey": house.mgr.lock, "robot check": house.robot.check_lock, "layout": file_lock,
             "history": bps._history_lock(house.hass)}

    async def scenario():
        lock = locks[which]
        await lock.acquire()
        task = asyncio.ensure_future(_post_rename(house))
        for _ in range(30):
            await asyncio.sleep(0)
        then = (task.done(), house.names(), H.read_segments(house.hdir, ["20261230"])[0]["f"])
        lock.release()
        return then, await task

    (done, names, row), resp = run(scenario())
    assert not done and resp.status == 200
    assert row == "Ground"                       # nothing rewritten on disk while it waited
    if which != "history":
        assert names == ["Ground", "Upstairs"]   # nor the layout


def test_the_picture_waits_for_the_layout_lock(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    lock = asyncio.Lock()
    monkeypatch.setattr(bps, "BPS_FILE_LOCK", lock)

    async def scenario():
        await lock.acquire()
        req = _Req(house.hass, form={"floor": "Ground", "file": _Upload("p.jpg", b"jpg")})
        task = asyncio.ensure_future(bps.BPSFloorPictureAPI().post(req))
        for _ in range(30):
            await asyncio.sleep(0)
        then = (task.done(), house.files())
        lock.release()
        return then, await task

    (done, files), resp = run(scenario())
    assert not done and "Ground.jpg" not in files and resp.status == 200


def test_pictures_are_put_back_one_by_one_when_the_layout_wont_save(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)

    async def broken(hass, data):
        raise OSError("disk full")
    monkeypatch.setattr(bps, "save_bps_data", broken)
    real = os.replace

    def flaky(src, dst):
        if os.path.basename(str(src)) == "Main.webp":     # the second one back
            raise OSError("locked")
        return real(src, dst)
    monkeypatch.setattr(bps.os, "replace", flaky)
    status, res = house.rename("Ground", "Main")
    monkeypatch.setattr(bps.os, "replace", real)
    assert status == 500 and "Main.webp" in res["error"]
    # The one that went back stays back (the old code moved it forward again).
    assert "Ground.png" in house.files() and "Main.png" not in house.files()


def test_a_deleted_floors_leftovers_never_merge_with_a_renamed_floor(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    cal = cal_mod.get_calibration_state(house.hass)
    cal["results"]["main"] = {"rms": 9.0, "stale": True}          # left by a floor deleted since
    cal["applied"]["MAIN"] = {"rx9": 1.4}
    robot = house.robot.data
    robot["previous"] = {"Ground": {"at": 100.0, "rx": "ground's"}, "main": {"at": 200.0, "rx": "leftover"}}
    robot["joint"] = {"Main": {"runs": ["old"], "trim": True}}
    robot["evidence"].append({"floor": "main ", "run": "old"})
    robot["trim_owner"]["phone"] = "MAIN"
    assert house.rename("Ground", "Main")[0] == 200
    assert cal["results"]["Main"] == {"floor": "Main", "rms": 1.0} and "main" not in cal["results"]
    assert cal["applied"] == {"Main": {"rx1": 1.2}}
    assert robot["previous"] == {"Main": {"at": 100.0, "rx": "ground's"}}
    assert robot["joint"] == {}
    assert [s["run"] for s in robot["evidence"]] == ["r1", "r1"]
    assert robot["trim_owner"] == {ENT: "Main"}


def test_a_case_only_rename_keeps_every_spelling_of_its_own(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    house.robot.data["previous"] = {"ground": {"at": 5.0}}
    assert house.rename("Ground", "GROUND")[0] == 200
    assert house.robot.data["previous"] == {"GROUND": {"at": 5.0}}
    assert [s["floor"] for s in house.robot.data["evidence"]] == ["GROUND", "Upstairs"]


def test_a_part_that_couldnt_be_saved_is_reported(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)

    async def unsaved(hass):
        return False
    monkeypatch.setattr(bps, "save_calibration_state", unsaved)
    monkeypatch.setattr(bps.history_mod, "rename_floor_segments", lambda d, o, n, *a: (3, ["20261230"]))

    async def survey_broken(old, new):
        raise RuntimeError("store gone")
    monkeypatch.setattr(house.mgr, "async_rename_floor_locked", survey_broken)
    status, res = house.rename("Ground", "Main")
    assert status == 200 and res["warnings"] == ["calibration", "robot survey", "position history"]
    assert res["moved"]["history"] == 3


def test_the_history_reports_a_day_it_couldnt_rewrite(tmp_path, monkeypatch):
    d = str(tmp_path / "hist")
    H.append_segments(d, {"20261230": [json.dumps({"e": "a", "t": 1.0, "x": 0, "y": 0, "f": "Ground"})],
                          "20261229": [json.dumps({"e": "a", "t": 0.5, "x": 0, "y": 0, "f": "Ground"})]})
    real = os.replace

    def flaky(src, dst):
        if "20261229" in str(dst):
            raise OSError("locked")
        return real(src, dst)
    monkeypatch.setattr(H.os, "replace", flaky)
    assert H.rename_floor_segments(d, "Ground", "Main") == (1, ["20261229"])
    assert not [n for n in os.listdir(d) if n.endswith(".tmp")]
    assert H.read_segments(d, ["20261229"])[0]["f"] == "Ground"      # left as it was


def test_a_tracking_pass_planned_before_the_rename_is_dropped(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    plan = bps._plan_floor_solves([], ENT)
    assert plan["gen"] == bps._floor_names_gen
    wrote = []
    monkeypatch.setattr(bps, "update_bps_sensor_state", lambda hass, eid, state, attributes=None: wrote.append(eid))
    assert house.rename("Ground", "Main")[0] == 200
    wrote.clear()
    run(bps._publish_trilateration(house.hass, [], plan, []))
    assert wrote == []                     # planned with the old names: nothing published
    run(bps._publish_trilateration(house.hass, [], bps._plan_floor_solves([], ENT), []))
    assert wrote == [f"sensor.{ENT}_bps_nearest_zone"]


class _Sensor:
    def __init__(self, state):
        self._state = state
        self.writes = 0

    def async_write_ha_state(self):
        self.writes += 1


def test_what_is_published_follows_the_rename(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    monkeypatch.setattr(bps, "apitricords", [
        {"ent": ENT, "floor": "ground", "floors": {"Ground": 0.7, "Upstairs": 0.3}},
        {"ent": "phone", "floor": "Upstairs", "floors": {"Upstairs": 1.0}}])
    sensors = {f"sensor.{ENT}_bps_floor": _Sensor("Ground"), f"sensor.{ENT}_bps_zone": _Sensor("Ground"),
               "sensor.phone_bps_floor": _Sensor("Upstairs")}
    house.hass.data["bps_sensors"] = sensors
    assert house.rename("Ground", "Main")[0] == 200
    assert bps.apitricords[0]["floor"] == "Main" and bps.apitricords[0]["floors"] == {"Upstairs": 0.3, "Main": 0.7}
    assert bps.apitricords[1] == {"ent": "phone", "floor": "Upstairs", "floors": {"Upstairs": 1.0}}
    assert sensors[f"sensor.{ENT}_bps_floor"]._state == "Main" and sensors[f"sensor.{ENT}_bps_floor"].writes == 1
    assert sensors[f"sensor.{ENT}_bps_zone"]._state == "Ground"       # a zone that happens to share the name
    assert sensors["sensor.phone_bps_floor"].writes == 0


def test_the_survey_in_memory_follows_the_rename(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    house.mgr.run = {"id": "r1", "floor": "Ground"}
    house.mgr._candidates = (time.monotonic(), {"floors": ["Ground"]})
    assert house.rename("Ground", "Main")[0] == 200
    assert house.mgr.run["floor"] == "Main" and house.mgr._candidates is None


def test_a_robot_check_asked_for_under_the_old_name_checks_the_floor(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    assert house.rename("Ground", "Main")[0] == 200
    house.robot.data["enabled"] = True
    report = run(house.robot.async_check("Ground", "test"))
    assert report is not None and report["floor"] == "Main"
    assert "Ground" not in house.robot.data["last"] and "Main" in house.robot.data["last"]


def test_a_floor_name_that_cant_be_a_file_name_gets_no_picture(tmp_path, monkeypatch):
    # A floor saved by hand (or before the rename rules) named "../www/evil":
    # its picture would land outside bps_maps.
    house = House(tmp_path, monkeypatch)
    layout = bps.get_bps_data(house.hass)
    layout["floor"].append({"name": "../www/evil", "scale": 50, "receivers": [], "zones": []})
    run(bps.save_bps_data(house.hass, layout))
    status, res = house.picture("../www/evil", _Upload("p.svg", b"<svg/>"))
    assert status == 400 and "Rename it first" in res["error"]
    assert not (tmp_path / "www").exists() and not list(tmp_path.glob("**/evil*"))


def _symlink_or_skip(link, target):
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("this system can't make symlinks")


def test_a_linked_picture_is_moved_or_removed_as_a_link(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    _symlink_or_skip(house.maps / "Ground.jpg", house.maps / "Upstairs.png")
    status, res = house.picture("Ground", _Upload("p.webp", b"new"))
    assert status == 200 and "Ground.jpg" in res["removed"]
    assert (house.maps / "Upstairs.png").read_bytes() == b"u-png"       # the other floor's picture stays
    _symlink_or_skip(house.maps / "Ground.jpg", house.maps / "Upstairs.png")
    assert house.rename("Ground", "Main")[0] == 200
    assert os.path.islink(house.maps / "Main.jpg") and (house.maps / "Upstairs.png").read_bytes() == b"u-png"


def test_a_picture_larger_than_home_assistant_takes_says_so(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)

    class _Big(_Req):
        async def post(self):
            raise bps.web.HTTPRequestEntityTooLarge()
    resp = run(bps.BPSFloorPictureAPI().post(_Big(house.hass)))
    assert resp.status == 413 and "16 MB" in resp.json_body["error"]


def test_a_map_card_still_finds_a_picture_saved_under_another_extension(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    assert house.picture("Ground", _Upload("p.jpg", b"jpg"))[0] == 200
    resp = run(bps.BPSMapImageAPI().get(_Req(house.hass), "Ground.png"))
    assert resp.status == 200 and os.path.basename(str(resp.path)) == "Ground.jpg"
    resp = run(bps.BPSMapImageAPI().get(_Req(house.hass), "Cellar.png"))
    assert resp.status == 404
    resp = run(bps.BPSMapImageAPI().get(_Req(house.hass), "../bps_maps/Ground.png"))
    assert resp.status == 200 and os.path.basename(str(resp.path)) == "Ground.jpg"


def _savedata_harness(setup):
    _fn, _node, _base = _js_helpers()
    return _node, _fn("savedata") + r"""
const toasts = [], posts = [];
const bpsToast = (m) => toasts.push(m);
const BPS_DENIED_TEXT = "DENIED";
const bpsDenied = (r) => r.status === 403;
const btn = () => ({ disabled: false, remove() {} });
const saveButton = btn(), deleteButton = btn(), drawAreaButton = btn(), addDeviceButton = btn(),
      clearCanvasButton = btn(), SetScaleButton = btn();
const removeListeners = () => {};
class FormData { constructor() { this.parts = []; } append(k, v) { this.parts.push([k, typeof v === "object" ? v.name : v]); } }
class File { constructor(bits, name) { this.name = name; } }
const sameFloorName = (a, b) => String(a).trim().toLowerCase() === String(b).trim().toLowerCase();
const removeExtension = (n) => n.replace(/\.[^/.]+$/, "");
let saveInFlight = false, floorRenaming = false, myScaleVal = 80, new_floor = false, removefile = false,
    imgfilename = "", floorImageSeq = 0, SelMapName = "Ground", finalcords = { floor: [] };
const upload = { files: [] };
const mapSelector = { options: [{ value: "" }, { value: "Ground.jpg" }] };
let reply = { ok: true, status: 200, text: async () => "" };
const bpsFetch = async (url, opts) => { posts.push(opts.body.parts); return reply; };
(async () => {
  const out = {};
""" + setup + r"""
  out.toasts = toasts; out.posts = posts;
  console.log(JSON.stringify(out));
})();
"""


def test_the_panel_never_saves_over_a_rename(tmp_path):
    # While the floor is being renamed: nothing is sent.
    _node, js = _savedata_harness("floorRenaming = true; out.r = await savedata(true);")
    out = _node(tmp_path, js)
    assert out["posts"] == [] and out["toasts"] == ["The floor is being renamed. Save again in a moment."]
    # Refused because a rename happened elsewhere: the server's reason is shown.
    _node, js = _savedata_harness(
        'reply = { ok: false, status: 409, text: async () => "The floor was renamed." }; await savedata(true);')
    assert _node(tmp_path, js)["toasts"] == ["The floor was renamed."]
    _node, js = _savedata_harness(
        'reply = { ok: false, status: 500, text: async () => "boom" }; await savedata(true);')
    assert _node(tmp_path, js)["toasts"] == ["Error saving data!"]


def test_a_re_upload_keeps_the_pictures_extension_lower_case(tmp_path):
    # "Plan.JPG" for a floor whose picture is Ground.jpg overwrites it, rather
    # than forking Ground.JPG beside it (two pictures a rename can't take).
    _node, js = _savedata_harness(
        'new_floor = true; upload.files = [{ name: "Plan.JPG", type: "image/jpeg" }]; await savedata(true);')
    out = _node(tmp_path, js)
    assert ["file", "Ground.jpg"] in out["posts"][0]
    # One saved as "Ground.JPG" before keeps that name, so it's still replaced.
    _node, js = _savedata_harness(
        'mapSelector.options[1].value = "Ground.JPG"; new_floor = true; '
        'upload.files = [{ name: "x.jpg", type: "image/jpeg" }]; await savedata(true);')
    assert ["file", "Ground.JPG"] in _node(tmp_path, js)["posts"][0]
    _node, js = _savedata_harness(
        'mapSelector.options[1].value = "Ground.JPG"; new_floor = true; '
        'upload.files = [{ name: "x.PNG", type: "image/png" }]; await savedata(true);')
    assert ["file", "Ground.png"] in _node(tmp_path, js)["posts"][0]


def test_reopening_the_floor_never_waits_for_its_picture(tmp_path):
    # Its download can be overtaken by another pick and never end: the
    # rename mustn't stay "in progress" until the page is reloaded.
    _fn, _node, base = _js_helpers()
    js = base + _fn("savedFloorFile") + _fn("floorEditReload") + r"""
const calls = [];
let layoutOk = true;
const mapSelector = { value: "", options: [{ value: "" }, { value: "Main.png" }] };
const fetchBPSData = async () => { calls.push("layout"); return layoutOk; };
let listOk = true;
const getSavedMaps = async () => { calls.push("list"); if (listOk === "throw") throw new TypeError("gone"); return listOk; };
const plForgetImages = () => { throw new Error("not set up"); };
const selectExistingMap = (file) => { calls.push("open " + file); return new Promise(() => {}); };
const pollCalibration = () => calls.push("calibration");
let scannerLinkingLoading = false;
const loadScannerLinking = () => calls.push("linking");
const floorEditUpdate = () => calls.push("update");
(async () => {
  const a = await floorEditReload("main", true);
  layoutOk = false;
  const b = await floorEditReload("Main", true);
  const c = await floorEditReload("Main", false);
  listOk = false;
  const d = await floorEditReload("Main", false);
  listOk = "throw";
  const e = await floorEditReload("Main", false);
  console.log(JSON.stringify({ a, b, c, d, e, calls, picked: mapSelector.value }));
})();
"""
    out = _node(tmp_path, js)
    assert out["a"] is True and out["b"] is False and out["c"] is True
    assert out["d"] is False and out["e"] is False          # the floor list couldn't be read
    assert out["calls"][:6] == ["layout", "list", "open Main.png", "calibration", "linking", "update"]
    assert out["picked"] == "Main.png" and out["calls"].count("layout") == 2


def test_a_floor_sensor_that_cant_be_written_doesnt_stop_the_rename(tmp_path, monkeypatch):
    # A disabled sensor is kept by BPS with no hass: writing it raises.
    house = House(tmp_path, monkeypatch)

    class _Disabled(_Sensor):
        def async_write_ha_state(self):
            raise RuntimeError("Attribute hass is None")
    sensors = {f"sensor.{ENT}_bps_floor": _Disabled("Ground"), "sensor.phone_bps_floor": _Sensor("ground")}
    house.hass.data["bps_sensors"] = sensors
    status, res = house.rename("Ground", "Main")
    assert status == 200 and res["warnings"] == []
    assert [s._state for s in sensors.values()] == ["Main", "Main"] and sensors["sensor.phone_bps_floor"].writes == 1
    assert "Main" in house.robot.data["last"] and house.mgr.data["registration"]["floor"] == "Main"


def test_the_rename_goes_on_when_the_tracking_memory_fails(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)

    def broken(hass, old, new):
        raise RuntimeError("boom")
    monkeypatch.setattr(bps, "_rename_floor_in_tracking", broken)
    status, res = house.rename("Ground", "Main")
    assert status == 200 and house.hass.data[bps._RENAMED_FLOORS] == {"ground": "Main"}
    assert house.mgr.data["registration"]["floor"] == "Main"


def test_a_picture_that_wont_move_and_wont_go_back_is_named(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    monkeypatch.setattr(bps, "_list_maps", lambda path: sorted(os.listdir(path)))
    real = os.replace

    def flaky(src, dst):
        if Path(dst).name == "Main.webp" or Path(src).name == "Main.png":
            raise OSError("locked")
        return real(src, dst)
    monkeypatch.setattr(bps.os, "replace", flaky)
    status, res = house.rename("Ground", "Main")
    assert status == 500 and "(Main.png)" in res["error"] and "kept the new name" in res["error"]
    assert house.names() == ["Ground", "Upstairs"]


def test_the_rename_is_a_task_home_assistant_waits_for(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    made = []

    def create(coro):
        made.append(coro)
        return asyncio.get_running_loop().create_task(coro)
    house.hass.async_create_task = create
    assert house.rename("Ground", "Main")[0] == 200 and len(made) == 1


def test_a_whole_tracking_pass_copied_before_the_rename_is_dropped(tmp_path, monkeypatch):
    # Its trackers are planned one by one; one planned after the rename
    # still has the pass's old copy of the layout.
    house = House(tmp_path, monkeypatch)
    items = [{"entity": e, "data": {"floor": []}, "gen": bps._floor_names_gen} for e in (ENT, "phone")]
    assert house.rename("Ground", "Main")[0] == 200
    plan = bps._plan_floor_solves(items, "phone")
    assert plan["gen"] != bps._floor_names_gen
    wrote = []
    monkeypatch.setattr(bps, "update_bps_sensor_state", lambda hass, eid, state, attributes=None: wrote.append(eid))
    run(bps._publish_trilateration(house.hass, items, plan, []))
    assert wrote == []
    # With no stamp (a caller that reads the layout as it plans): the names now.
    assert bps._plan_floor_solves([{"entity": "phone", "data": {"floor": []}}], "phone")["gen"] == bps._floor_names_gen
    src = inspect.getsource(bps.update_tracked_entities)
    assert '"gen": _floor_names_gen} for ent in unique_values' in src


def test_a_deleted_floors_line_up_runs_and_places_never_pass_to_a_renamed_floor(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    mgr = house.mgr.data
    # The survey was lined up on "Main", a floor deleted since.
    reg = dict(REG, floor="Main")
    mgr.update(registration=reg, plan={"floor": "Main", "registration": core.registration_fingerprint(reg)},
               fit_for={"vacuum": "vacuum.r", "map_entity": "image.m", "floor": "Main"}, pins=[{"mm": [0, 0]}])
    mgr["runs"].append({"id": "old", "floor": "main"})
    mgr["off_places"].append({"floor": "MAIN", "px": [5.0, 5.0]})
    assert house.rename("Upstairs", "Main")[0] == 200
    assert mgr["registration"] is None and mgr["plan"] is None and mgr["fit_for"] is None and mgr["pins"] == []
    assert [(r["id"], r["floor"]) for r in mgr["runs"]] == [("r1", "Ground"), ("r0", "Main")]
    assert mgr["off_places"] == [{"floor": "Ground", "px": [1.0, 2.0]}]
    assert house.hass._store_saves        # saved


def test_a_case_only_rename_keeps_the_surveys_line_up(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    assert house.rename("Ground", "GROUND")[0] == 200
    mgr = house.mgr.data
    assert mgr["registration"]["floor"] == "GROUND" and mgr["plan"]["floor"] == "GROUND"
    assert mgr["plan"]["registration"] == core.registration_fingerprint(mgr["registration"])
    assert [r["floor"] for r in mgr["runs"]] == ["GROUND", "Upstairs"] and mgr["off_places"][0]["floor"] == "GROUND"


def test_another_floors_undo_gives_a_deleted_owners_trim_to_nobody(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    robot = house.robot.data
    robot["previous"] = {"Upstairs": {"at": 1.0, "trim_owner": {"phone": "main", ENT: "Upstairs"}}}
    assert house.rename("Ground", "Main")[0] == 200
    assert robot["previous"]["Upstairs"]["trim_owner"] == {"phone": None, ENT: "Upstairs"}


def test_a_solve_asked_for_before_a_rename_is_kept_under_the_new_name(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    cal = cal_mod.get_calibration_state(house.hass)
    gate = asyncio.Event()

    async def slow_solve(hass, cal, floor):
        await gate.wait()
        return {"floor": floor, "solved_at": 5.0, "rms": 0.5}
    monkeypatch.setattr(cal_mod, "async_solve", slow_solve)

    async def go():
        solve = asyncio.ensure_future(cal_mod.BPSCalibrationAPI().post(
            _Req(house.hass, body={"action": "solve", "floor": "Ground"})))
        await asyncio.sleep(0)
        assert (await _post_rename(house)).status == 200
        gate.set()
        return await solve
    assert run(go()).status == 200
    assert "Ground" not in cal["results"] and cal["results"]["Main"] == {"floor": "Main", "solved_at": 5.0, "rms": 0.5}


def test_deleting_a_floor_removes_every_copy_of_its_picture(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    layout = json.loads(json.dumps(bps.get_bps_data(house.hass)))
    layout["floor"] = [f for f in layout["floor"] if f["name"] != "Ground"]
    form = {"coordinates": json.dumps(layout), "new_floor": "false", "remove": "Ground.png"}
    assert run(bps.BPSSaveAPIText().post(_Req(house.hass, form=form))).status == 200
    assert house.files() == ["Upstairs.png", "notes.txt"]
    # A floor still in the layout loses only the file sent.
    (house.maps / "upstairs.jpg").write_bytes(b"u-jpg")
    form = {"coordinates": json.dumps(layout), "new_floor": "false", "remove": "Upstairs.png"}
    assert run(bps.BPSSaveAPIText().post(_Req(house.hass, form=form))).status == 200
    assert house.files() == ["notes.txt", "upstairs.jpg"]


def _as_link(monkeypatch, maps, name, points_to):
    """name stands for a link to points_to: os.path.islink says so, and
    resolving it (_safe_maps_child) hands back points_to, as on a real
    link (Windows can't make one without admin rights)."""
    real_islink, real_child = os.path.islink, bps._safe_maps_child
    monkeypatch.setattr(bps.os.path, "islink", lambda p: Path(p) == maps / name or real_islink(p))
    monkeypatch.setattr(bps, "_safe_maps_child", lambda base, n, exts: (
        points_to if n == name else real_child(base, n, exts)))


def test_deleting_a_floor_whose_picture_is_a_link_removes_the_link_only(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    (house.maps / "Cellar.jpg").write_bytes(b"link")
    _as_link(monkeypatch, house.maps, "Cellar.jpg", house.maps / "Upstairs.png")
    layout = json.loads(json.dumps(bps.get_bps_data(house.hass)))
    form = {"coordinates": json.dumps(layout), "new_floor": "false", "remove": "Cellar.jpg"}
    assert run(bps.BPSSaveAPIText().post(_Req(house.hass, form=form))).status == 200
    assert "Cellar.jpg" not in house.files() and (house.maps / "Upstairs.png").read_bytes() == b"u-png"


def test_a_picture_linked_out_of_bps_maps_is_replaced_as_a_link(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    _as_link(monkeypatch, house.maps, "Ground.png", None)      # points outside: resolving refuses it
    status, res = house.picture("Ground", _Upload("p.png", b"new"))
    assert status == 200 and res["file"] == "Ground.png"
    assert (house.maps / "Ground.png").read_bytes() == b"new"


def test_a_real_link_is_deleted_or_replaced_as_a_link(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside")
    os.remove(house.maps / "Ground.png")
    _symlink_or_skip(house.maps / "Ground.png", outside)
    assert house.picture("Ground", _Upload("p.png", b"new"))[0] == 200
    assert outside.read_bytes() == b"outside" and not os.path.islink(house.maps / "Ground.png")
    _symlink_or_skip(house.maps / "Cellar.jpg", house.maps / "Upstairs.png")
    layout = json.loads(json.dumps(bps.get_bps_data(house.hass)))
    form = {"coordinates": json.dumps(layout), "new_floor": "false", "remove": "Cellar.jpg"}
    assert run(bps.BPSSaveAPIText().post(_Req(house.hass, form=form))).status == 200
    assert not os.path.lexists(house.maps / "Cellar.jpg") and (house.maps / "Upstairs.png").read_bytes() == b"u-png"


def test_a_calibration_or_history_step_that_raises_is_reported(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)

    def broken(*a, **k):
        raise RuntimeError("boom")

    async def broken_history(hass, old, new, before=None):
        raise RuntimeError("boom")
    monkeypatch.setattr(bps.floor_edit, "rename_calibration", broken)
    monkeypatch.setattr(bps, "_rename_floor_history", broken_history)
    status, res = house.rename("Ground", "Main")
    assert status == 200 and res["warnings"] == ["calibration", "position history"]
    assert house.names() == ["Main", "Upstairs"] and "Main" in house.robot.data["last"]


def test_the_new_pictures_notice_outlives_an_adjust_cancelled_under_it(tmp_path):
    _fn, _node, _base = _js_helpers()
    js = _fn("hideAdjustBar") + r"""
const controls = { innerHTML: "The new picture for Ground...", style: { display: "" } };
const document = { getElementById: (id) => id === "bpsAdjustControls" ? controls : null };
let floorPicturePreview = { floor: "Ground" };
hideAdjustBar();
const kept = controls.innerHTML;
floorPicturePreview = null;
hideAdjustBar();
console.log(JSON.stringify({ kept, after: controls.innerHTML, display: controls.style.display }));
"""
    assert _node(tmp_path, js) == {"kept": "The new picture for Ground...", "after": "", "display": "none"}


def test_the_survey_tab_drops_a_new_picture_not_kept():
    body = SCRIPT[SCRIPT.index("    function surveyOnTab(name) {"):]
    body = body[:body.index("\n    }\n")]
    assert "if (floorPicturePreview) cancelFloorPicture(true).finally(() => surveyEnsureFloor());" in body


def test_a_robot_check_under_a_name_renamed_twice_checks_the_floor(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    assert house.rename("Ground", "Main")[0] == 200
    assert house.rename("Main", "Attic")[0] == 200
    assert house.hass.data[bps._RENAMED_FLOORS] == {"ground": "Attic", "main": "Attic"}
    house.robot.data["enabled"] = True
    report = run(house.robot.async_check("Ground", "test"))
    assert report is not None and report["floor"] == "Attic"
    # Renamed back: nothing to follow.
    assert house.rename("Attic", "Ground")[0] == 200
    assert "ground" not in house.hass.data[bps._RENAMED_FLOORS]


def test_a_kept_picture_reopens_its_floor_after_the_survey_tab_dropped_its_preview(tmp_path):
    _node, js = _keep_harness(r"""
  reply = { ok: true, status: 200, json: async () => ({ floor: "Ground", file: "Ground.jpg", removed: [] }) };
  onSend = () => { floorPicturePreview = null; };      // the survey tab opened meanwhile
  await keepFloorPicture();
  out.r = { cancels, reloads, toasts };
""")
    out = _node(tmp_path, js)["r"]
    assert out == {"cancels": [], "reloads": [["Ground", False, True]], "toasts": ['"Ground" has its new picture.']}
    # Another floor open, and the list can't be read: the picture was still saved.
    _node, js = _keep_harness(r"""
  reply = { ok: true, status: 200, json: async () => ({ floor: "Ground", file: "Ground.jpg", removed: [] }) };
  onSend = () => { SelMapName = "Upstairs"; floorPicturePreview = null; };
  getSavedMaps = async () => { throw new TypeError("Failed to fetch"); };
  await keepFloorPicture();
  out.r = { toasts, saving: floorPictureSaving };
""".replace("getSavedMaps = async", "getSavedMapsThrows = async"))
    js = js.replace("const getSavedMaps = async () => { reloads.push([\"list\"]); };",
                    "let getSavedMapsThrows = null;\nconst getSavedMaps = async () => { if (getSavedMapsThrows) return getSavedMapsThrows(); reloads.push([\"list\"]); };")
    out = _node(tmp_path, js)["r"]
    assert out == {"toasts": ['"Ground" has its new picture.'], "saving": False}


def test_history_drops_a_deleted_floors_points_and_merges_two_spellings():
    hist = H.PositionHistory()
    now = time.time()
    for i, floor in enumerate(["Main", "Ground", "ground ", "Main", "Up", "Ground"]):
        hist.record("tag", now - 60 + i * 10, float(i), float(i), floor, 50.0 + i)
    track = hist.tracks["tag"]
    assert len(track.t) >= 5
    before = [(round(track.x[j]), track.floors[track.f[j]]) for j in range(len(track.t))]
    hist.rename_floor("Ground", "Main")
    after = [(round(track.x[j]), track.floors[track.f[j]]) for j in range(len(track.t))]
    # The deleted Main's points are gone, every spelling of Ground is one "Main".
    assert after == [(x, "Up" if f == "Up" else "Main") for x, f in before if fe.norm(f) != "main"]
    assert [n for n in track.floors if not n.startswith("\x00")].count("Main") == 1
    assert track.floors.index("Main") in set(track.f)
    # A case-only rename drops nothing.
    hist.rename_floor("Main", "MAIN")
    assert len(track.t) == len(after) and "MAIN" in track.floors


def test_history_on_disk_drops_a_deleted_floors_rows(tmp_path):
    d = str(tmp_path / "hist")
    H.append_segments(d, {"20261230": [json.dumps({"e": "a", "t": 1.0, "x": 0, "y": 0, "f": "Main"}),
                                       json.dumps({"e": "a", "t": 2.0, "x": 1, "y": 1, "f": "Ground"}),
                                       json.dumps({"e": "a", "t": 3.0, "x": 2, "y": 2, "f": "Up"})]})
    assert H.rename_floor_segments(d, "Ground", "Main") == (2, [])
    assert [(r["t"], r["f"]) for r in H.read_segments(d, ["20261230"])] == [(2.0, "Main"), (3.0, "Up")]
    assert H.rename_floor_segments(d, "Main", "MAIN") == (1, [])
    assert [(r["t"], r["f"]) for r in H.read_segments(d, ["20261230"])] == [(2.0, "MAIN"), (3.0, "Up")]


def test_the_surveys_dropped_runs_take_their_recordings_with_them(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    mgr = house.mgr
    mgr.data["runs"].append({"id": "20261201-101500", "floor": "Main"})
    raw = mgr._raw_path("20261201-101500")
    os.makedirs(os.path.dirname(raw), exist_ok=True)
    with open(raw, "w") as fh:
        fh.write("{}")
    mine = mgr._raw_path("20261202-101500")
    mgr.data["runs"].append({"id": "20261202-101500", "floor": "Upstairs"})
    with open(mine, "w") as fh:
        fh.write("{}")
    assert house.rename("Upstairs", "Main")[0] == 200
    assert not os.path.exists(raw) and os.path.exists(mine)


def test_history_rename_drops_the_deleted_floors_queued_rows():
    hist = H.PositionHistory()
    now = time.time()
    for i, floor in enumerate(["Main", "Ground", "Up"]):
        hist.record("tag", now - 60 + i * 10, float(i), float(i), floor, 50.0)
    hist.rename_floor("Ground", "Main")
    queued = [json.loads(line) for _day, _e, line in hist._pending]
    assert [(r["x"], r["f"]) for r in queued] == [(1.0, "Main"), (2.0, "Up")]


def test_a_track_retiring_floors_breaks_its_line_and_forgets_a_dropped_last_point():
    track = H._Track()
    # Floors 0 (kept), 1 (a deleted floor's), 2 (a second spelling of 0).
    track.floors[:] = ["Main", "\x01", "main "]
    track.scales[:] = [50.0, 60.0, 50.0]
    for i, fi in enumerate([0, 1, 1, 0, 2, 1]):
        track.append(float(i), float(i), float(i), fi, 0)
    track.retire_floors({1: None}, {2: 0})
    assert list(track.t) == [0.0, 3.0, 4.0] and list(track.f) == [0, 0, 0]
    # The device wasn't on this floor while the points that went were
    # recorded: the one after them is a dropout (no line, no room across).
    assert list(track.gap) == [0, H.GAP_DROPOUT, 0]
    # The last point kept was on the floor that went: forgotten, the next one starts a line.
    assert track.last_kept is None and track.force_gap is True
    assert track.floors[1].startswith("\x00") and track.floors[2].startswith("\x00")
    # A last point on a merged spelling points at the entry kept.
    other = H._Track()
    other.floors[:] = ["Main", "main "]
    other.scales[:] = [50.0, 50.0]
    other.append(1.0, 1.0, 1.0, 1, 0)
    other.retire_floors({}, {1: 0})
    assert other.last_kept[3] == 0 and other.force_gap is False


def test_a_kept_picture_never_drops_another_new_picture_on_its_floor(tmp_path):
    _node, js = _keep_harness(r"""
  reply = { ok: true, status: 200, json: async () => ({ floor: "Ground", file: "Ground.jpg", removed: [] }) };
  onSend = () => { floorPicturePreview = { file: { name: "c.png" }, url: "blob:c", floor: "Ground" }; };
  await keepFloorPicture();
  out.r = { cancels, reloads, preview: floorPicturePreview && floorPicturePreview.url };
""")
    out = _node(tmp_path, js)["r"]
    assert out == {"cancels": [], "reloads": [["list"]], "preview": "blob:c"}


def test_a_deleted_floors_history_goes_but_points_recorded_during_the_rename_stay():
    hist = H.PositionHistory()
    now = time.time()
    hist.record("tag", now - 100, 1.0, 1.0, "Main", 40.0)      # a floor deleted since
    hist.record("tag", now - 90, 2.0, 2.0, "Upstairs", 60.0)
    hist.record("tag", now - 80, 3.0, 3.0, "Main", 40.0)       # ... and back to it
    hist.record("tag", now - 70, 4.0, 4.0, "Upstairs", 60.0)
    before = now - 60                                           # the layout says "Main" from here
    hist.record("tag", now - 50, 5.0, 5.0, "Main", 60.0)       # the renamed floor, under its new name
    hist.rename_floor("Upstairs", "Main", before)
    track = hist.tracks["tag"]
    assert [(track.x[j], track.floors[track.f[j]]) for j in range(len(track.t))] == [
        (2.0, "Main"), (4.0, "Main"), (5.0, "Main")]
    assert len({track.f[j] for j in range(len(track.t))}) == 1
    assert track.gap[1] == H.GAP_DROPOUT                        # the point after a stretch that went
    queued = [json.loads(line) for _d, _e, line in hist._pending]
    assert [(r["x"], r["f"]) for r in queued] == [(2.0, "Main"), (4.0, "Main"), (5.0, "Main")]


def test_the_disk_keeps_rows_recorded_during_the_rename_and_marks_a_dropout(tmp_path):
    d = str(tmp_path / "hist")
    H.append_segments(d, {
        "20261229": [json.dumps({"e": "a", "t": 1.0, "x": 0, "y": 0, "f": "Up"}),
                     json.dumps({"e": "a", "t": 2.0, "x": 0, "y": 0, "f": "Main"})],
        "20261230": [json.dumps({"e": "b", "t": 3.0, "x": 0, "y": 0, "f": "Up", "g": 1}),
                     json.dumps({"e": "a", "t": 4.0, "x": 0, "y": 0, "f": "Up", "g": 1}),
                     json.dumps({"e": "a", "t": 9.0, "x": 0, "y": 0, "f": "Main"})]})
    assert H.rename_floor_segments(d, "Up", "Main", 5.0) == (4, [])
    rows = H.read_segments(d, ["20261229", "20261230"])
    assert [(r["e"], r["t"], r["f"], r.get("g")) for r in rows] == [
        ("a", 1.0, "Main", None), ("b", 3.0, "Main", 1), ("a", 4.0, "Main", 2), ("a", 9.0, "Main", None)]


def test_the_renamed_floors_points_recorded_while_it_ran_survive_the_rename(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    real = house.robot.async_rename_floor

    async def tracking_meanwhile(old, new):
        house.hist.record("phone", time.time(), 3.0, 3.0, new, 80.0)    # a pass published under the new name
        return await real(old, new)
    monkeypatch.setattr(house.robot, "async_rename_floor", tracking_meanwhile)
    assert house.rename("Ground", "Main")[0] == 200
    track = house.hist.tracks["phone"]
    assert [track.floors[track.f[j]] for j in range(len(track.t))] == ["Upstairs", "Main"]
    queued = [json.loads(line) for _d, e, line in house.hist._pending if e == "phone"]
    assert [r["f"] for r in queued][-1] == "Main"


def test_the_panel_never_draws_a_deleted_floors_points_on_the_renamed_floor(tmp_path):
    _fn, _node, base = _js_helpers()
    js = base + _fn("floorEditRenameLocal") + r"""
const tracePointsByDevice = new Map([["tag", [{ floor: "Attic" }, { floor: "Ground" }]]]);
const historyState = { data: { floors: ["attic ", "Ground"] } };
const historyLoad = async () => {};
let finalcords = { floor: [{ name: "Ground" }] }, SelMapName = "Ground";
const mapname = { value: "Ground" };
floorEditRenameLocal("Ground", "Attic", 1);
const one = { trace: tracePointsByDevice.get("tag").map(p => p.floor), hist: historyState.data.floors.slice() };
floorEditRenameLocal("Attic", "ATTIC", 2);          // a change of case retires nothing
console.log(JSON.stringify({ one, two: historyState.data.floors }));
"""
    out = _node(tmp_path, js)
    assert out["one"] == {"trace": ["\u0000retired", "Attic"], "hist": ["\u0000retired", "Attic"]}
    assert out["two"] == ["\u0000retired", "ATTIC"]


def test_a_row_recorded_just_after_the_rename_is_never_counted_before_it():
    # Rows keep their time to 0.01 s: 1000.0041 is written 1000.0.
    assert not H._older({"t": round(1000.0041, 2)}, 1000.004)
    assert H._older({"t": 999.99}, 1000.004) and H._older({"x": 1}, 1000.004) and H._older({"t": 5}, None)


def test_rows_on_disk_recorded_while_the_rename_ran_stay(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    real = house.robot.async_rename_floor

    async def flushed_meanwhile(old, new):
        # A flush wrote a row the tracking loop recorded under the new name.
        H.append_segments(house.hdir, {H.day_key(time.time()): [
            json.dumps({"e": "phone", "t": round(time.time(), 2), "x": 3, "y": 3, "f": new})]})
        return await real(old, new)
    monkeypatch.setattr(house.robot, "async_rename_floor", flushed_meanwhile)
    assert house.rename("Ground", "Main")[0] == 200
    rows = H.read_segments(house.hdir, H.list_day_keys(house.hdir))
    assert [r["x"] for r in rows if r.get("e") == "phone" and r.get("f") == "Main"] == [3]



def test_the_tools_wait_until_the_floor_is_open_again_with_its_new_picture(tmp_path):
    _node, js = _keep_harness(r"""
  reply = { ok: true, status: 200, json: async () => ({ floor: "Ground", file: "Ground.jpg", removed: [] }) };
  await keepFloorPicture();
  out.r = { reloads, saving: floorPictureSaving, updated: updates > 0 };
""")
    # Still "on its way" while the floor is opened again; free once it is.
    assert _node(tmp_path, js)["r"] == {"reloads": [["Ground", False, True]], "saving": False, "updated": True}


def test_only_trace_points_from_before_the_rename_can_be_a_deleted_floors(tmp_path):
    _fn, _node, base = _js_helpers()
    js = base + _fn("floorEditRenameLocal") + r"""
const a = { floor: "Main" }, b = { floor: "Ground" }, c = { floor: "Main" }, d = { floor: "Main" };
const tracePointsByDevice = new Map([["tag", [a, b, c]], ["new", [d]]]);
const marks = new Map([["tag", b]]);                  // c came after the rename started, "new" had none
let loads = 0;
const historyLoad = async () => { loads++; };
const historyState = { data: { floors: ["Main", "Ground"] } };
let finalcords = { floor: [{ name: "Ground" }] }, SelMapName = "Ground";
const mapname = { value: "Ground" };
floorEditRenameLocal("Ground", "Main", 1, marks);
await Promise.resolve(); await Promise.resolve();
const one = { trace: [a, b, c, d].map(p => p.floor), loads };
historyState.data.floors = ["Main"];
floorEditRenameLocal("Main", "MAIN", 2, new Map());   // a change of case: nothing retired, nothing re-read
await Promise.resolve(); await Promise.resolve();
console.log(JSON.stringify({ one, loads }));
"""
    out = _node(tmp_path, "(async () => {" + js + "})();")
    assert out["one"] == {"trace": ["\u0000retired", "Main", "Main", "Main"], "loads": 1}
    assert out["loads"] == 1


def test_the_history_bar_never_names_the_deleted_floor_marker():
    assert 'parts.push(`on ${floorName.startsWith("\\u0000") ? "a deleted floor" : floorName} \u2014 not this floor`);' in SCRIPT


def test_a_queued_row_after_dropped_rows_is_a_dropout():
    hist = H.PositionHistory()
    now = time.time()
    hist.record("tag", now - 40, 0.0, 0.0, "Up", 50.0)
    hist.record("tag", now - 30, 1.0, 1.0, "Main", 40.0)     # a floor deleted since
    hist.record("tag", now - 20, 2.0, 2.0, "Up", 50.0)
    hist.record("tag", now - 10, 3.0, 3.0, "Ground", 60.0)
    hist.rename_floor("Ground", "Main", now - 5)
    queued = [json.loads(line) for _d, _e, line in hist._pending]
    assert [(r["x"], r.get("g")) for r in queued] == [(0.0, 1), (2.0, 2), (3.0, 1)]
    # Rows that went on disk: the tracker's first queued row.
    hist.mark_next_dropout({"tag", "other"})
    assert json.loads(hist._pending[0][2])["g"] == 2
    assert [json.loads(line).get("g") for _d, _e, line in hist._pending[1:]] == [2, 1]


def test_rows_gone_at_the_end_of_the_disk_mark_the_next_queued_row(tmp_path, monkeypatch):
    house = House(tmp_path, monkeypatch)
    now = time.time()
    H.append_segments(house.hdir, {H.day_key(now - 30): [
        json.dumps({"e": "phone", "t": round(now - 30, 2), "x": 7, "y": 7, "f": "Main"})]})   # a deleted floor's
    assert house.rename("Upstairs", "Main")[0] == 200
    rows = [json.loads(line) for _d, e, line in house.hist._pending if e == "phone"]
    assert rows and rows[0].get("g") == H.GAP_DROPOUT
    # A day that couldn't be rewritten changes no gap.
    d = str(tmp_path / "h2")
    H.append_segments(d, {"20261229": [json.dumps({"e": "a", "t": 1.0, "x": 0, "y": 0, "f": "Main"})]})
    real_replace = H.os.replace
    monkeypatch.setattr(H.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("busy")))
    cuts = set()
    assert H.rename_floor_segments(d, "Up", "Main", None, cuts) == (0, ["20261229"]) and cuts == set()
    monkeypatch.setattr(H.os, "replace", real_replace)
    assert H.rename_floor_segments(d, "Up", "Main", None, cuts) == (1, []) and cuts == {"a"}


def test_a_day_that_could_not_be_written_changes_no_gap(tmp_path, monkeypatch):
    d = str(tmp_path / "h3")
    H.append_segments(d, {"20261229": [json.dumps({"e": "a", "t": 1.0, "x": 0, "y": 0, "f": "Main"}),
                                       json.dumps({"e": "b", "t": 2.0, "x": 0, "y": 0, "f": "Up"})]})
    os.mkdir(H.segment_path(d, "20261230") + ".tmp")        # a day whose temp file can't be opened
    H.append_segments(d, {"20261230": [json.dumps({"e": "c", "t": 3.0, "x": 0, "y": 0, "f": "Main"})]})

    class Full(io.StringIO):
        def write(self, text):
            raise OSError("disk full")
    real_open = open
    monkeypatch.setattr(H, "open", lambda path, mode="r", **kw: Full() if "w" in mode and path.endswith("29.jsonl.tmp")
                        else real_open(path, mode, **kw), raising=False)
    cuts = set()
    # The first day's "Main" row went before the write failed: the day is kept as it was.
    assert H.rename_floor_segments(d, "Up", "Main", None, cuts) == (0, ["20261229", "20261230"]) and cuts == set()
