"""Only Home Assistant administrators may change BPS (access.py).

Reading stays open to every logged-in user (the panel and the map card are for
everyone). Every route that changes something refuses anyone else with a 403
marked X-BPS-Access: denied, before it reads the request body, so a refused
request changes nothing.
"""
import asyncio
import copy
import io
import json
import re
from pathlib import Path

import pytest

import bps
from bps import access, calibration
from conftest import ADMIN, NON_ADMIN, make_hass


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


ROOT = Path(bps.__file__).parent
SCRIPT = (ROOT / "frontend" / "script.js").read_text(encoding="utf-8")


class _Upload:
    def __init__(self, filename, data=b"img"):
        self.filename = filename
        self.file = io.BytesIO(data)


class _Req:
    """aiohttp-request stand-in: .app, .query, .get("hass_user"), body readers."""

    def __init__(self, hass, user=ADMIN, form=None, body=None, query=None):
        self.app = {"hass": hass}
        self.query = query or {}
        self._user = user
        self._form = form
        self._body = body

    def get(self, key, default=None):
        return self._user if key == "hass_user" else default

    async def post(self):
        return self._form

    async def json(self):
        return self._body


class _Untouchable(_Req):
    """A request whose body must never be read: the admin check comes first.

    Reads are counted, not just refused: a handler that reads inside
    `except Exception` would swallow the error and still look fine.
    """

    body_reads = 0

    async def post(self):
        self.body_reads += 1
        raise AssertionError("request body read before the admin check")

    async def json(self):
        self.body_reads += 1
        raise AssertionError("request body read before the admin check")


# Every route that changes BPS, by (view class, method).
WRITE_ROUTES = {
    ("BPSSaveAPIText", "post"),
    ("BPSAdjustZonesAPI", "post"),
    ("BPSUploadTrackerIconAPI", "post"),
    ("BPSTrackerTuneAPI", "post"),
    ("BPSHistoryAPI", "post"),
    ("BPSCalibrationAPI", "post"),
    ("BPSRenameFloorAPI", "post"),
    ("BPSFloorPictureAPI", "post"),
}
# Routes that only read, but are still for administrators: the placement
# advice summarises everyone's week and costs the executor a moment per call.
ADMIN_READ_ROUTES = {
    ("BPSPlacementAPI", "get"),
}
ADMIN_ROUTES = WRITE_ROUTES | ADMIN_READ_ROUTES
# Every route anyone logged in may use. Adding a route means deciding which
# list it belongs on.
OPEN_ROUTES = {
    ("BPSFrontendView", "get"),
    ("BPSReadAPIText", "get"),
    ("BPSReceiverStatusAPI", "get"),
    ("BPSScannerLinkingAPI", "get"),
    ("BPSMapsListAPI", "get"),
    ("BPSMapImageAPI", "get"),
    ("BPSTrackerIconsListAPI", "get"),
    ("BPSCordsAPI", "get"),
    ("BPSCalibrationAPI", "get"),
    ("BPSSelfTestAPI", "get"),
    ("BPSHistoryAPI", "get"),
    ("BPSSurveyAPI", "get"),
}
# Routes that decide per action. The Robot survey lets anyone Stop a run or send
# the robot home (safety), and keeps every other action for admins; that split
# is pinned below and exercised in test_survey.py's test_admin_gating.
PER_ACTION_ROUTES = {
    ("BPSSurveyAPI", "post"),
}
METHODS = ("get", "post", "put", "delete", "patch", "head", "options")


def _view_modules():
    """Every bps module whose source defines an HTTP view, imported."""
    import importlib
    mods = [bps]
    for f in sorted(ROOT.glob("*.py")):
        if f.name != "__init__.py" and "HomeAssistantView" in f.read_text(encoding="utf-8"):
            mods.append(importlib.import_module(f"bps.{f.stem}"))
    return mods


def _view_classes():
    found = {}
    for mod in _view_modules():
        for name, obj in vars(mod).items():
            if isinstance(obj, type) and isinstance(getattr(obj, "url", None), str) \
                    and hasattr(obj, "requires_auth"):
                found[name] = obj
    return found


def _view(hass, name):
    cls = _view_classes()[name]
    try:
        return cls(hass)
    except TypeError:
        return cls()


# --------------------------------------------------------------------------- #
# The route inventory
# --------------------------------------------------------------------------- #
def test_every_view_is_inventoried():
    # Built from the view classes themselves, not from register_view call text:
    # a registration wrapped over two lines or passed in a variable is still
    # a live route.
    classes = _view_classes()
    routes = {(n, m) for n, c in classes.items() for m in METHODS if m in vars(c)}
    listed = ADMIN_ROUTES | OPEN_ROUTES | PER_ACTION_ROUTES
    assert routes == listed, routes ^ listed
    src = (ROOT / "__init__.py").read_text(encoding="utf-8")
    registered = set(re.findall(r"register_view\(\s*(\w+)\(", src))
    assert registered == set(classes), registered ^ set(classes)


def test_every_write_route_is_admin_only_and_no_open_one_is():
    classes = _view_classes()
    for name, method in ADMIN_ROUTES:
        assert getattr(getattr(classes[name], method), "bps_admin_only", False), (name, method)
        assert classes[name].requires_auth is True, name
    for name, method in OPEN_ROUTES | PER_ACTION_ROUTES:
        assert not getattr(getattr(classes[name], method), "bps_admin_only", False), (name, method)
    for name, _ in PER_ACTION_ROUTES:
        assert classes[name].requires_auth is True, name


def test_survey_only_lets_anyone_stop_or_send_home():
    from bps import survey
    assert survey.ANYONE_ACTIONS == ("stop", "home")
    assert set(survey.ANYONE_ACTIONS) < set(survey.ACTIONS)
    assert survey.is_admin is access.is_admin   # one admin test for every route


# --------------------------------------------------------------------------- #
# is_admin / denied
# --------------------------------------------------------------------------- #
class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


@pytest.mark.parametrize("user,expected", [
    (ADMIN, True),
    (NON_ADMIN, False),
    (None, False),              # no user on the request at all
    (_Obj(), False),            # a user object without the flag
    (_Obj(is_admin="yes"), False),
    (_Obj(is_admin=1), False),  # only a real True counts
])
def test_is_admin(user, expected):
    assert access.is_admin(_Req(make_hass(), user=user)) is expected


def test_denied_is_a_marked_403():
    resp = access.denied()
    assert resp.status == 403
    assert resp.headers == {access.DENIED_HEADER: "denied"}
    assert resp.json_body == {"error": access.DENIED_TEXT}


# --------------------------------------------------------------------------- #
# Refused requests change nothing
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("user", [NON_ADMIN, None], ids=["non-admin", "no-user"])
@pytest.mark.parametrize("name,method", sorted(ADMIN_ROUTES))
def test_write_routes_refuse_non_admins_before_reading_the_body(tmp_path, name, method, user):
    hass = make_hass(tmp_path)
    layout = {"floor": [], "tracker_ref_offsets": {"x": 1.0}}
    run(bps.save_bps_data(hass, layout))
    hass._store_saves.clear()
    cal_before = copy.deepcopy({k: v for k, v in calibration.get_calibration_state(hass).items()
                                if k != "task"})
    view = _view(hass, name)
    req = _Untouchable(hass, user=user)
    resp = run(getattr(view, method)(req))
    assert req.body_reads == 0
    assert resp.status == 403
    assert resp.headers.get(access.DENIED_HEADER) == "denied"
    assert resp.json_body == {"error": access.DENIED_TEXT}
    # Nothing was written anywhere.
    assert hass._store_saves == []
    assert bps.get_bps_data(hass) == layout
    assert not (tmp_path / "www").exists()
    cal_after = {k: v for k, v in calibration.get_calibration_state(hass).items() if k != "task"}
    assert cal_after == cal_before


def test_history_clear_refused_keeps_the_record(tmp_path):
    hass = make_hass(tmp_path)
    hass.data["bps"] = {"layout": {}}
    hist = bps.get_position_history(hass)
    hist.record("sensor.tag", 1_000_000.0, 1.0, 2.0, "F", 50.0)
    before = list(hist.entities())
    resp = run(bps.BPSHistoryAPI(hass).post(
        _Req(hass, user=NON_ADMIN, body={"action": "clear"})))
    assert resp.status == 403
    assert list(hist.entities()) == before == ["sensor.tag"]


def test_calibration_reset_refused_keeps_corrections(tmp_path, monkeypatch):
    hass = make_hass(tmp_path)
    called = []

    async def _reset(*a, **k):
        called.append(a)
        return []

    monkeypatch.setattr(calibration, "reset_corrections", _reset)
    resp = run(calibration.BPSCalibrationAPI().post(
        _Req(hass, user=NON_ADMIN, body={"action": "reset", "floor": "F"})))
    assert resp.status == 403 and called == []


# --------------------------------------------------------------------------- #
# Admins still get through
# --------------------------------------------------------------------------- #
def test_admin_save_still_saves(tmp_path):
    hass = make_hass(tmp_path)
    layout = {"floor": [{"name": "F", "scale": 50, "zones": [], "receivers": []}]}
    form = {"coordinates": json.dumps(layout)}
    resp = run(bps.BPSSaveAPIText().post(_Req(hass, user=ADMIN, form=form)))
    assert resp.status == 200
    assert hass._store_backing["bps"] == layout


def test_admin_tune_still_applies(tmp_path):
    hass = make_hass(tmp_path)
    run(bps.save_bps_data(hass, {"floor": []}))
    resp = run(bps.BPSTrackerTuneAPI().post(
        _Req(hass, user=ADMIN, body={"entity": "tag", "ref_offset_db": 2.0})))
    assert resp.status == 200
    assert bps.get_bps_data(hass)["tracker_ref_offsets"] == {"tag": 2.0}


def test_non_admin_save_is_refused_and_layout_kept(tmp_path):
    hass = make_hass(tmp_path)
    run(bps.save_bps_data(hass, {"floor": [{"name": "Old"}]}))
    hass._store_saves.clear()
    form = {"coordinates": json.dumps({"floor": []}), "remove": "Old.png"}
    (tmp_path / "bps_maps").mkdir(parents=True)
    (tmp_path / "bps_maps" / "Old.png").write_bytes(b"x")
    resp = run(bps.BPSSaveAPIText().post(_Req(hass, user=NON_ADMIN, form=form)))
    assert resp.status == 403
    assert hass._store_saves == []
    assert bps.get_bps_data(hass) == {"floor": [{"name": "Old"}]}
    assert (tmp_path / "bps_maps" / "Old.png").exists()


# --------------------------------------------------------------------------- #
# Reading stays open
# --------------------------------------------------------------------------- #
def test_non_admins_can_still_read(tmp_path):
    hass = make_hass(tmp_path)
    hass.data["bps"] = {"layout": {}}
    icons = tmp_path / "www" / "bps_icons"
    icons.mkdir(parents=True)
    (icons / "a.png").write_bytes(b"x")
    req = _Req(hass, user=NON_ADMIN)
    assert run(bps.BPSTrackerIconsListAPI().get(req)).status == 200
    assert run(bps.BPSHistoryAPI(hass).get(req)).status == 200
    assert run(calibration.BPSCalibrationAPI().get(req)).status == 200


@pytest.mark.parametrize("user,expected", [(ADMIN, True), (NON_ADMIN, False)])
def test_read_text_tells_the_panel(tmp_path, monkeypatch, user, expected):
    hass = make_hass(tmp_path)
    monkeypatch.setattr(bps, "_bermuda_distance_sensor_ids", lambda h: set())
    monkeypatch.setattr(bps, "_scanner_diagnostics", lambda h, c: {})
    resp = run(bps.BPSReadAPIText().get(_Req(hass, user=user)))
    assert resp.status == 200
    assert resp.json_body["is_admin"] is expected


# --------------------------------------------------------------------------- #
# Tracker icons: images only, 5 MB at most
# --------------------------------------------------------------------------- #
def _icons_dir(tmp_path):
    # The test stub of aiofiles.os.makedirs does nothing; the real one makes it.
    d = tmp_path / "www" / "bps_icons"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _upload(hass, filename, data=b"img", user=ADMIN):
    return run(bps.BPSUploadTrackerIconAPI().post(
        _Req(hass, user=user, form={"icon": _Upload(filename, data)})))


@pytest.mark.parametrize("filename", [
    "page.html", "page.htm", "x.svg.html", "noext", ".png", "x.js", "x.php",
    "x.xhtml", "x.png.", "x.png ", "..",
])
def test_icon_upload_refuses_non_images(tmp_path, filename):
    hass = make_hass(tmp_path)
    icons = _icons_dir(tmp_path)
    resp = _upload(hass, filename)
    assert resp.status == 400, filename
    assert list(icons.iterdir()) == []


@pytest.mark.parametrize("filename,stored", [
    ("me.PNG", "me.PNG"), ("a.jpg", "a.jpg"), ("a.jpeg", "a.jpeg"), ("a.jfif", "a.jfif"), ("a.jpe", "a.jpe"),
    ("a.webp", "a.webp"), ("a.svg", "a.svg"), ("../../evil.png", "evil.png"),
    ("my icon.png", "my_icon.png"),
])
def test_icon_upload_accepts_images(tmp_path, filename, stored):
    hass = make_hass(tmp_path)
    _icons_dir(tmp_path)
    resp = _upload(hass, filename, b"pixels")
    assert resp.status == 200, filename
    assert resp.json_body == {"icon_url": f"/local/bps_icons/{stored}", "icon_name": stored}
    assert (tmp_path / "www" / "bps_icons" / stored).read_bytes() == b"pixels"


def test_icon_upload_size_cap(tmp_path):
    hass = make_hass(tmp_path)
    _icons_dir(tmp_path)
    cap = bps.MAX_ICON_UPLOAD_BYTES
    assert cap == 5 * 1024 * 1024
    assert _upload(hass, "big.png", b"x" * (cap + 1)).status == 413
    assert not (tmp_path / "www" / "bps_icons" / "big.png").exists()
    assert _upload(hass, "edge.png", b"x" * cap).status == 200


def test_icon_upload_refused_for_non_admin(tmp_path):
    hass = make_hass(tmp_path)
    resp = _upload(hass, "me.png", user=NON_ADMIN)
    assert resp.status == 403
    assert not (tmp_path / "www").exists()


def test_icon_list_shows_only_images(tmp_path):
    hass = make_hass(tmp_path)
    icons = tmp_path / "www" / "bps_icons"
    icons.mkdir(parents=True)
    for n in ("a.png", "b.html", "c.jfif", "d.SVG", "e.txt"):
        (icons / n).write_bytes(b"x")
    got = run(bps.BPSTrackerIconsListAPI().get(_Req(hass, user=NON_ADMIN))).json_body
    labels = sorted(i["label"] for i in got if i["value"].startswith("/local/"))
    assert labels == ["a.png", "c.jfif", "d.SVG"]


# --------------------------------------------------------------------------- #
# The panel: a refusal is not a dead login, and it says why
# --------------------------------------------------------------------------- #
def _fn(name):
    m = re.search(r"\n( *)(?:async )?function %s\(.*?\n\1\}\n" % name, SCRIPT, re.S)
    assert m, name
    return m.group(0)


def test_panel_marker_matches_the_server():
    assert f'const BPS_DENIED_HEADER = "{access.DENIED_HEADER}";' in SCRIPT
    assert f'const BPS_DENIED_TEXT = "{access.DENIED_TEXT}";' in SCRIPT
    denied = _fn("bpsDenied")
    assert "res.status === 403" in denied and '=== "denied"' in denied


def test_panel_does_not_treat_a_refusal_as_a_dead_login():
    fetch_fn = _fn("bpsFetch")
    assert "if (res.status === 401 || (res.status === 403 && !bpsDenied(res))) {" in fetch_fn
    assert "if (res.status === 401 || res.status === 403) {" not in fetch_fn


CALL_SITE_DENIALS = {
    "/api/bps/tracker_tune": [
        "denied = bpsDenied(res);",
        'bpsToast(denied ? BPS_DENIED_TEXT : "Could not apply the ref power trim.");',
    ],
    "/api/bps/history": [
        'bpsToast(bpsDenied(res) ? BPS_DENIED_TEXT : "Could not clear the history.");',
    ],
    "/api/bps/upload_tracker_icon": [
        "if (bpsDenied(response)) { msg = BPS_DENIED_TEXT; }",
    ],
    "/api/bps/adjust_zones": [
        "summary.textContent = bpsDenied(res) ? BPS_DENIED_TEXT : 'Adjust failed.';",
    ],
    "/api/bps/save_text": [
        "bpsToast(bpsDenied(response) ? BPS_DENIED_TEXT : (why || 'Error saving data!'));",
    ],
    "/api/bps/rename_floor": [
        'bpsToast(bpsDenied(res) ? BPS_DENIED_TEXT : (data.error || "Could not rename the floor."));',
    ],
    "/api/bps/floor_picture": [
        'bpsToast(bpsDenied(res) ? BPS_DENIED_TEXT : (data.error || "Could not save the new picture."));',
    ],
}
SQUASHED = re.sub(r"\s+", " ", SCRIPT)


@pytest.mark.parametrize("url", sorted(CALL_SITE_DENIALS))
def test_every_write_call_site_explains_a_refusal(url):
    posts = [m.start() for m in re.finditer(re.escape(url) + r"['\"], \{ method: ['\"]POST", SQUASHED)]
    assert len(posts) == 1, url
    tail = SQUASHED[posts[0]:posts[0] + 1500]
    for snippet in CALL_SITE_DENIALS[url]:
        assert snippet in tail, (url, snippet)


def test_calibration_shows_the_servers_reason():
    fn = _fn("calibRequest")
    assert "throw new Error(data.error ||" in fn


def test_refused_calibration_start_keeps_the_report():
    # The report is cleared only after the start was accepted.
    start = SQUASHED.index("calibStart.addEventListener('click'")
    handler = SQUASHED[start:start + 900]
    assert handler.index("await calibRequest({ action: 'start'") < handler.index("calibResults.innerHTML = '';")


def test_panel_shows_view_only_from_read_text():
    loader = _fn("fetchBPSData")
    assert "bpsShowViewOnly(data.is_admin === false);" in loader
    notice = _fn("bpsShowViewOnly")
    assert "BPS_DENIED_TEXT" in notice
    css = (ROOT / "frontend" / "bpsstyle.css").read_text(encoding="utf-8")
    assert ".bps-viewonly {" in css
