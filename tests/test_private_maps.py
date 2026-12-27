"""Floor plans are private (2.2.4, port of upstream Hogster/BPS#58).

They used to live in config/www/bps_maps, which Home Assistant serves to anyone
at /local/bps_maps/<file> without a login. They now live in config/bps_maps and
reach the panel and the card only through the authenticated
/api/bps/map/<file> view. Every boot moves images left in the old folder.
"""
import asyncio
import io
import json
import logging
import os
import types
from pathlib import Path

import pytest

import bps
from bps import storage as st
from conftest import ADMIN, NON_ADMIN, make_hass


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _Req:
    def __init__(self, hass, user=ADMIN, form=None):
        self.app = {"hass": hass}
        self.query = {}
        self._user = user
        self._form = form

    def get(self, key, default=None):
        return self._user if key == "hass_user" else default

    async def post(self):
        return self._form


class _Upload:
    def __init__(self, filename, data=b"img"):
        self.filename = filename
        self.file = io.BytesIO(data)


def _private(tmp_path):
    d = tmp_path / "bps_maps"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _public(tmp_path):
    d = tmp_path / "www" / "bps_maps"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _get(hass, name, user=ADMIN):
    return run(bps.BPSMapImageAPI().get(_Req(hass, user=user), name))


# --------------------------------------------------------------------------- #
# Where the images live
# --------------------------------------------------------------------------- #
def test_maps_dir_is_outside_www(tmp_path):
    hass = make_hass(tmp_path)
    assert st.maps_dir(hass) == tmp_path / "bps_maps"
    assert st.legacy_maps_dir(hass) == tmp_path / "www" / "bps_maps"
    assert "www" not in st.maps_dir(hass).relative_to(tmp_path).parts


def test_upload_and_remove_use_the_private_folder(tmp_path):
    hass = make_hass(tmp_path)
    public = _public(tmp_path)
    (public / "Old.png").write_bytes(b"public")
    private = _private(tmp_path)
    (private / "Old.png").write_bytes(b"private")
    form = {
        "coordinates": json.dumps({"floor": [{"name": "Ground"}]}),
        "new_floor": "true",
        "file": _Upload("Ground.png", b"PNG"),
    }
    resp = run(bps.BPSSaveAPIText().post(_Req(hass, form=form)))
    assert resp.status == 200
    assert (private / "Ground.png").read_bytes() == b"PNG"
    assert not (public / "Ground.png").exists()

    form = {"coordinates": json.dumps({"floor": []}), "remove": "Old.png"}
    resp = run(bps.BPSSaveAPIText().post(_Req(hass, form=form)))
    assert resp.status == 200
    assert not (private / "Old.png").exists()
    assert (public / "Old.png").read_bytes() == b"public"   # www is no longer ours to edit


def test_map_list_reads_the_private_folder(tmp_path):
    hass = make_hass(tmp_path)
    (_private(tmp_path) / "Ground.png").write_bytes(b"x")
    (_public(tmp_path) / "Attic.png").write_bytes(b"x")
    resp = run(bps.BPSMapsListAPI().get(_Req(hass, user=NON_ADMIN)))
    assert resp.status == 200
    assert resp.json_body == ["Ground.png"]


def test_setup_creates_the_private_folder_and_registers_the_view(tmp_path, monkeypatch, caplog):
    # Drive the real initialize_bps with its long-running parts stubbed: it
    # must create config/bps_maps (not www/bps_maps), register the map view
    # and run the migration before the layout loads.
    hass = make_hass(tmp_path)
    hass.is_running = True
    views, made, order = [], [], []
    hass.http = types.SimpleNamespace(register_view=views.append)
    hass.bus = types.SimpleNamespace(async_listen_once=lambda *a, **k: None,
                                     async_listen=lambda *a, **k: (lambda: None))
    hass.async_create_task = lambda coro: coro.close()

    async def makedirs(path, exist_ok=False):
        made.append(Path(path))

    async def nothing(*a, **k):
        return None

    async def migrate(h):
        order.append("migrate")

    async def load(h):
        order.append("load")

    monkeypatch.setattr(bps.aiofiles.os, "makedirs", makedirs)
    monkeypatch.setattr(bps, "migrate_legacy", migrate)
    monkeypatch.setattr(bps, "load_bps_data", load)
    for name in ("restore_position_history", "async_restore_calibration_state",
                 "async_start_auto_if_enabled", "update_tracked_entities", "async_setup_survey"):
        monkeypatch.setattr(bps, name, nothing)
    config = types.SimpleNamespace(options={bps.OPTION_SHOW_SIDEBAR_PANEL: False})

    with caplog.at_level(logging.ERROR, logger="bps"):
        assert run(bps.async_setup(hass, config)) is True
    assert not caplog.records, [r.getMessage() for r in caplog.records]
    assert tmp_path / "bps_maps" in made
    assert tmp_path / "www" / "bps_maps" not in made
    assert any(isinstance(v, bps.BPSMapImageAPI) for v in views)
    assert order == ["migrate", "load"]


# --------------------------------------------------------------------------- #
# The authenticated map view
# --------------------------------------------------------------------------- #
def test_map_view_requires_a_login_and_is_open_to_every_user():
    assert bps.BPSMapImageAPI.requires_auth is True
    assert bps.BPSMapImageAPI.url == "/api/bps/map/{filename}"
    assert not getattr(bps.BPSMapImageAPI.get, "bps_admin_only", False)


def test_map_view_serves_from_the_private_folder(tmp_path):
    hass = make_hass(tmp_path)
    (_private(tmp_path) / "first floor.png").write_bytes(b"png")
    res = _get(hass, "first floor.png", user=NON_ADMIN)
    assert res.status == 200
    assert Path(res.path) == (tmp_path / "bps_maps" / "first floor.png").resolve()
    h = res.headers
    assert h["Content-Type"] == "image/png"
    assert h["Cache-Control"] == "private, no-cache"
    assert h["X-Content-Type-Options"] == "nosniff"
    csp = [d.strip() for d in h["Content-Security-Policy"].split(";")]
    assert "default-src 'none'" in csp
    assert "sandbox" in csp


@pytest.mark.parametrize("name,ctype", [
    ("a.png", "image/png"), ("a.JPG", "image/jpeg"), ("a.jpeg", "image/jpeg"),
    ("a.jfif", "image/jpeg"), ("a.jpe", "image/jpeg"), ("a.gif", "image/gif"),
    ("a.webp", "image/webp"), ("a.bmp", "image/bmp"), ("a.svg", "image/svg+xml"),
    ("a.avif", "image/avif"),
])
def test_map_view_pins_the_image_type(tmp_path, name, ctype):
    hass = make_hass(tmp_path)
    (_private(tmp_path) / name).write_bytes(b"x")
    res = _get(hass, name)
    assert res.status == 200
    assert res.headers["Content-Type"] == ctype


def test_every_accepted_extension_has_a_pinned_type():
    assert set(bps._MAP_CONTENT_TYPES) == set(st.MAP_IMAGE_EXTS)
    assert bps._ALLOWED_MAP_EXTS == st.MAP_IMAGE_EXTS
    assert all(t.startswith("image/") for t in bps._MAP_CONTENT_TYPES.values())


def test_map_view_never_reads_outside_the_private_folder(tmp_path):
    hass = make_hass(tmp_path)
    _private(tmp_path)
    (tmp_path / "secret.png").write_bytes(b"x")
    (tmp_path / "www").mkdir()
    (tmp_path / "www" / "secret.png").write_bytes(b"x")
    # aiohttp percent-decodes {filename}, so "%2F" arrives here as "/".
    for name in ("../secret.png", "..\\secret.png", str(tmp_path / "secret.png"),
                 "../www/secret.png", "/config/secret.png"):
        res = _get(hass, name)
        assert res.status == 404, name          # collapsed to bps_maps/secret.png: absent
        assert not hasattr(res, "path"), name


@pytest.mark.parametrize("name", [
    "notes.txt", "bpsdata.txt", "bps_calibration_state.json", "page.html",
    "", ".", "..", "x.png\x00.txt", "noext",
])
def test_map_view_refuses_anything_but_an_image_name(tmp_path, name):
    hass = make_hass(tmp_path)
    private = _private(tmp_path)
    (private / "notes.txt").write_text("not a map")
    (private / "bpsdata.txt").write_text("{}")
    res = _get(hass, name)
    assert res.status == 400, name
    assert not hasattr(res, "path"), name


def test_map_view_ignores_the_old_public_folder(tmp_path):
    hass = make_hass(tmp_path)
    _private(tmp_path)
    (_public(tmp_path) / "home.png").write_bytes(b"x")
    assert _get(hass, "home.png").status == 404


def test_map_view_refuses_a_link_out_of_the_folder(tmp_path):
    hass = make_hass(tmp_path)
    private = _private(tmp_path)
    (tmp_path / "outside.png").write_bytes(b"x")
    try:
        (private / "inside.png").symlink_to(tmp_path / "outside.png")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available here")
    assert _get(hass, "inside.png").status == 400


def test_map_view_404s_a_folder_named_like_an_image(tmp_path):
    hass = make_hass(tmp_path)
    (_private(tmp_path) / "dir.png").mkdir()
    assert _get(hass, "dir.png").status == 404


# --------------------------------------------------------------------------- #
# Moving the images out of www (every boot)
# --------------------------------------------------------------------------- #
def test_images_move_out_of_www(tmp_path):
    hass = make_hass(tmp_path)
    old = _public(tmp_path)
    (old / "Home.png").write_bytes(b"png")
    (old / "Upstairs.SVG").write_bytes(b"<svg/>")
    run(st.migrate_legacy(hass))
    new = st.maps_dir(hass)
    assert (new / "Home.png").read_bytes() == b"png"
    assert (new / "Upstairs.SVG").read_bytes() == b"<svg/>"
    assert not old.exists()                           # the empty old folder is gone
    assert (tmp_path / "www").is_dir()                # www itself is not ours


def test_layout_file_and_images_both_leave_www_in_one_boot(tmp_path):
    hass = make_hass(tmp_path)
    old = _public(tmp_path)
    (old / "bpsdata.txt").write_text(json.dumps({"floor": [{"name": "Home"}]}))
    (old / "Home.png").write_bytes(b"png")
    run(st.migrate_legacy(hass))
    assert hass._store_backing["bps"] == {"floor": [{"name": "Home"}]}
    assert (st.maps_dir(hass) / "Home.png").exists()
    assert not old.exists()


def test_migration_never_overwrites_a_different_image(tmp_path, caplog):
    hass = make_hass(tmp_path)
    old = _public(tmp_path)
    (old / "Home.png").write_bytes(b"old")
    new = _private(tmp_path)
    (new / "Home.png").write_bytes(b"new")
    with caplog.at_level(logging.WARNING, logger=st.__name__):
        run(st.migrate_legacy(hass))
    assert (new / "Home.png").read_bytes() == b"new"
    assert (old / "Home.png").read_bytes() == b"old"   # left for the user to decide
    assert any("Home.png" in r.getMessage() and r.levelno == logging.WARNING
               for r in caplog.records)


def test_migration_drops_a_public_copy_identical_to_the_private_one(tmp_path):
    hass = make_hass(tmp_path)
    old = _public(tmp_path)
    (old / "Home.png").write_bytes(b"same")
    new = _private(tmp_path)
    (new / "Home.png").write_bytes(b"same")
    assert st.migrate_legacy_map_images(old, new) == ["Home.png"]
    assert (new / "Home.png").read_bytes() == b"same"
    assert not old.exists()


def test_migration_leaves_non_images_and_is_idempotent(tmp_path):
    hass = make_hass(tmp_path)
    old = _public(tmp_path)
    (old / "Home.png").write_bytes(b"png")
    (old / "notes.txt").write_text("keep me")
    (old / "sub.png").mkdir()                          # a folder, even named like an image
    run(st.migrate_legacy(hass))
    run(st.migrate_legacy(hass))                       # second boot: nothing to do, no error
    assert (st.maps_dir(hass) / "Home.png").read_bytes() == b"png"
    assert (old / "notes.txt").read_text() == "keep me"
    assert (old / "sub.png").is_dir()
    assert not (old / "Home.png").exists()
    assert not (st.maps_dir(hass) / "sub.png").exists()


def test_migration_picks_up_an_image_restored_later(tmp_path):
    hass = make_hass(tmp_path)
    run(st.migrate_legacy(hass))
    old = _public(tmp_path)
    (old / "Restored.webp").write_bytes(b"w")         # e.g. an old backup restored
    run(st.migrate_legacy(hass))
    assert (st.maps_dir(hass) / "Restored.webp").read_bytes() == b"w"
    assert not old.exists()


def test_fresh_install_creates_only_the_private_folder(tmp_path):
    hass = make_hass(tmp_path)
    run(st.migrate_legacy(hass))
    assert st.maps_dir(hass).is_dir()
    assert not (tmp_path / "www" / "bps_maps").exists()


def test_one_stuck_image_does_not_keep_the_others_public(tmp_path, monkeypatch, caplog):
    old = _public(tmp_path)
    new = tmp_path / "bps_maps"
    for n in ("A.png", "B.png", "C.png"):
        (old / n).write_bytes(n.encode())
    real = st._move_file

    def flaky(src, dest):
        if src.name == "B.png":
            raise PermissionError("in use")
        real(src, dest)

    monkeypatch.setattr(st, "_move_file", flaky)
    with caplog.at_level(logging.ERROR, logger=st.__name__):
        moved = st.migrate_legacy_map_images(old, new)
    assert moved == ["A.png", "C.png"]
    assert (new / "A.png").exists() and (new / "C.png").exists()
    assert (old / "B.png").exists()
    assert any("B.png" in r.getMessage() for r in caplog.records)


def test_a_failed_move_never_aborts_setup(tmp_path, monkeypatch):
    hass = make_hass(tmp_path)
    (_public(tmp_path) / "Home.png").write_bytes(b"x")

    def boom(*a):
        raise OSError("read-only config")

    monkeypatch.setattr(st, "migrate_legacy_map_images", boom)
    run(st.migrate_legacy(hass))                       # must not raise


def test_move_across_filesystems_copies_then_renames(tmp_path, monkeypatch):
    old = _public(tmp_path)
    new = _private(tmp_path)
    (old / "Home.png").write_bytes(b"png")
    real_replace = os.replace
    calls = []

    def replace(src, dst):
        calls.append((Path(src).name, Path(dst).name))
        if Path(src).parent == old:                  # the direct rename: EXDEV
            raise OSError(18, "Invalid cross-device link")
        real_replace(src, dst)

    monkeypatch.setattr(st.os, "replace", replace)
    assert st.migrate_legacy_map_images(old, new) == ["Home.png"]
    assert (new / "Home.png").read_bytes() == b"png"
    assert sorted(p.name for p in new.iterdir()) == ["Home.png"]   # no temp file left
    assert calls[-1] == (".Home.png.bps-moving", "Home.png")       # renamed into place
    assert not old.exists()


def test_an_interrupted_copy_leaves_no_half_image(tmp_path, monkeypatch):
    old = _public(tmp_path)
    new = _private(tmp_path)
    (old / "Home.png").write_bytes(b"png" * 1000)

    def replace(src, dst):
        raise OSError(18, "Invalid cross-device link")

    def copy2(src, dst):
        Path(dst).write_bytes(b"pn")                 # half written, then the disk fills
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(st.os, "replace", replace)
    monkeypatch.setattr(st.shutil, "copy2", copy2)
    assert st.migrate_legacy_map_images(old, new) == []
    assert list(new.iterdir()) == []                  # neither the temp nor a partial image
    assert (old / "Home.png").read_bytes() == b"png" * 1000

    # Next boot, with the disk fine again, it moves normally.
    monkeypatch.undo()
    assert st.migrate_legacy_map_images(old, new) == ["Home.png"]
    assert (new / "Home.png").read_bytes() == b"png" * 1000


def test_a_linked_image_is_left_in_place(tmp_path):
    old = _public(tmp_path)
    new = tmp_path / "bps_maps"
    (tmp_path / "real.png").write_bytes(b"x")
    try:
        (old / "Home.png").symlink_to(tmp_path / "real.png")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available here")
    assert st.migrate_legacy_map_images(old, new) == []
    assert (old / "Home.png").is_symlink()
    assert not (new / "Home.png").exists()


def test_a_linked_image_is_left_in_place_even_where_links_cannot_be_made(tmp_path, monkeypatch):
    # Same rule as above, run on any OS: is_symlink() is faked for one file.
    old = _public(tmp_path)
    new = tmp_path / "bps_maps"
    (old / "Home.png").write_bytes(b"x")
    (old / "Other.png").write_bytes(b"y")
    real = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink",
                        lambda self: self.name == "Home.png" and self.parent == old or real(self))
    assert st.migrate_legacy_map_images(old, new) == ["Other.png"]
    assert (old / "Home.png").exists()
    assert not (new / "Home.png").exists()


# --------------------------------------------------------------------------- #
# Linked or shared folders (review finding: the "identical copy" delete)
# --------------------------------------------------------------------------- #
def _alias_dir(link, target):
    """Make `link` the same folder as `target`: a junction on Windows, else a symlink."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_a_www_folder_linked_to_the_private_one_loses_nothing(tmp_path, caplog):
    # Someone who wants /local/bps_maps back links www/bps_maps to
    # config/bps_maps. Every "public copy" is then the private file itself.
    hass = make_hass(tmp_path)
    private = _private(tmp_path)
    (private / "Main floor.png").write_bytes(b"png")
    (private / "Second.jpg").write_bytes(b"jpg")
    try:
        _alias_dir(tmp_path / "www" / "bps_maps", private)
    except (OSError, NotImplementedError, ImportError):
        pytest.skip("folder links not available here")
    with caplog.at_level(logging.WARNING, logger=st.__name__):
        run(st.migrate_legacy(hass))
        run(st.migrate_legacy(hass))
    assert (private / "Main floor.png").read_bytes() == b"png"
    assert (private / "Second.jpg").read_bytes() == b"jpg"
    assert (tmp_path / "www" / "bps_maps").exists()      # the user's link is kept
    assert any("same folder" in r.getMessage() for r in caplog.records)


def test_the_same_folder_check_wins_over_identical_copies(tmp_path, monkeypatch):
    # The rule above on any OS: two folders reported as one are left alone,
    # even where the "identical copy" rule would otherwise delete.
    old = _public(tmp_path)
    new = _private(tmp_path)
    (old / "Home.png").write_bytes(b"same")
    (new / "Home.png").write_bytes(b"same")
    monkeypatch.setattr(st, "_same_folder", lambda a, b: True)
    assert st.migrate_legacy_map_images(old, new) == []
    assert (old / "Home.png").exists() and (new / "Home.png").exists()


def test_same_folder_sees_through_links_but_not_lookalikes(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    b = tmp_path / "b"
    b.mkdir()
    assert st._same_folder(a, a)
    assert not st._same_folder(a, b)
    assert not st._same_folder(a, tmp_path / "missing")
    try:
        _alias_dir(tmp_path / "alias", a)
    except (OSError, NotImplementedError, ImportError):
        pytest.skip("folder links not available here")
    assert st._same_folder(tmp_path / "alias", a)


def test_same_folder_still_sees_a_shared_mount(tmp_path, monkeypatch):
    # A bind mount shows one folder at two paths that resolve() can't tell
    # apart from two folders; the file identity still can.
    a = tmp_path / "a"
    a.mkdir()
    try:
        _alias_dir(tmp_path / "alias", a)
    except (OSError, NotImplementedError, ImportError):
        pytest.skip("folder links not available here")
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self)
    assert st._same_folder(tmp_path / "alias", a)
    assert not st._same_folder(tmp_path, a)


def test_a_hard_linked_public_copy_is_dropped_and_the_private_one_kept(tmp_path):
    old = _public(tmp_path)
    new = _private(tmp_path)
    (new / "Home.png").write_bytes(b"png")
    try:
        os.link(new / "Home.png", old / "Home.png")
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("hard links not available here")
    assert st.migrate_legacy_map_images(old, new) == ["Home.png"]
    assert (new / "Home.png").read_bytes() == b"png"
    assert not old.exists()


def test_a_www_folder_linked_elsewhere_is_emptied_but_the_link_kept(tmp_path):
    hass = make_hass(tmp_path)
    elsewhere = tmp_path / "nas" / "maps"
    elsewhere.mkdir(parents=True)
    (elsewhere / "Home.png").write_bytes(b"png")
    try:
        _alias_dir(tmp_path / "www" / "bps_maps", elsewhere)
    except (OSError, NotImplementedError, ImportError):
        pytest.skip("folder links not available here")
    run(st.migrate_legacy(hass))
    assert (st.maps_dir(hass) / "Home.png").read_bytes() == b"png"   # public no more
    assert list(elsewhere.iterdir()) == []
    assert (tmp_path / "www" / "bps_maps").exists()                  # not ours to remove
    assert elsewhere.is_dir()


def test_leftover_public_files_are_named_in_the_log(tmp_path, caplog):
    hass = make_hass(tmp_path)
    old = _public(tmp_path)
    (old / "Basement.tif").write_bytes(b"tif")       # an old upload under an odd extension
    (old / "bpsdata.txt").write_text("{not json")    # corrupt layout, kept for recovery
    (old / "Home.png").write_bytes(b"png")
    with caplog.at_level(logging.WARNING, logger=st.__name__):
        run(st.migrate_legacy(hass))
    warned = [r.getMessage() for r in caplog.records if "doesn't treat as floor plans" in r.getMessage()]
    assert len(warned) == 1
    assert "Basement.tif" in warned[0] and "bpsdata.txt" not in warned[0]
    assert (old / "Basement.tif").exists()
    assert (st.maps_dir(hass) / "Home.png").exists()


def test_map_view_resolves_paths_off_the_event_loop(tmp_path, monkeypatch):
    hass = make_hass(tmp_path)
    (_private(tmp_path) / "Home.png").write_bytes(b"x")
    state = {"in_executor": False, "checked": 0}

    async def executor(func, *args):
        state["in_executor"] = True
        try:
            return func(*args)
        finally:
            state["in_executor"] = False

    real = bps._safe_maps_child

    def guarded(*a, **k):
        assert state["in_executor"], "path resolution ran on the event loop"
        state["checked"] += 1
        return real(*a, **k)

    hass.async_add_executor_job = executor
    monkeypatch.setattr(bps, "_safe_maps_child", guarded)
    assert _get(hass, "Home.png").status == 200
    assert _get(hass, "Gone.png").status == 404
    assert _get(hass, "x.txt").status == 400
    assert state["checked"] == 3


def test_one_share_mounted_twice_loses_nothing(tmp_path, monkeypatch, caplog):
    # Two mounts of one NFS/CIFS share report two devices, so the folders
    # don't look like one; each file still has the server's one file id.
    old = _public(tmp_path)
    new = _private(tmp_path)
    (old / "Home.png").write_bytes(b"same")
    (new / "Home.png").write_bytes(b"same")
    monkeypatch.setattr(st, "_maybe_one_file_on_two_mounts", lambda a, b: True)
    with caplog.at_level(logging.WARNING, logger=st.__name__):
        assert st.migrate_legacy_map_images(old, new) == []
    assert (old / "Home.png").exists() and (new / "Home.png").exists()
    msgs = [r.getMessage() for r in caplog.records if "Home.png" in r.getMessage()]
    assert len(msgs) == 1
    # The advice must not be "remove the www copy": that would delete both.
    assert "unmount" in msgs[0] and "until you remove it" not in msgs[0]


@pytest.mark.parametrize("a,b,expected", [
    ((1, 42, 10, 7), (2, 42, 10, 7), True),    # two devices, one file id: one share, two mounts
    ((1, 42, 10, 7), (1, 42, 10, 7), False),   # same device: a hard link, two names
    ((1, 42, 10, 7), (2, 43, 10, 7), False),   # different files
    ((1, 0, 10, 7), (2, 0, 10, 7), False),     # no file ids on this filesystem
    ((1, 42, 10, 7), (2, 42, 11, 7), False),   # same id, different size
    ((1, 42, 10, 7), (2, 42, 10, 8), False),   # same id, different change time
])
def test_one_file_on_two_mounts_is_told_apart(monkeypatch, a, b, expected):
    stats = {"a": a, "b": b}

    def fake_stat(path):
        dev, ino, size, mtime = stats[str(path)]
        return types.SimpleNamespace(st_dev=dev, st_ino=ino, st_size=size, st_mtime_ns=mtime)

    monkeypatch.setattr(st.os, "stat", fake_stat)
    assert st._maybe_one_file_on_two_mounts("a", "b") is expected
