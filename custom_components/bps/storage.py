"""Persistent storage for BPS layout + calibration state (and the robot survey's).

The floor/zone/receiver layout and the calibration state used to live as flat
files in ``www/bps_maps`` (``bpsdata.txt`` / ``bps_calibration_state.json``),
written with ``open(path, "w")`` — which truncates to zero *before* writing, so
an interrupted write left a 0-byte file and wiped the config (issue #104).
Being under ``www/`` also made them readable unauthenticated via ``/local/``.

Both now live in Home Assistant's ``Store`` (``config/.storage/``):
``Store.async_save`` writes atomically (temp file + ``os.replace`` — the live
file is never truncated), and ``.storage`` is not web-served. This module is
the single owner of that data and imports nothing from the rest of the package
(so both ``__init__`` and ``calibration`` can import it without a cycle).

The floor-plan images followed in 2.2.4: they moved from ``www/bps_maps`` to
``config/bps_maps``, which Home Assistant does not serve, and reach the panel
and the card only through the authenticated ``/api/bps/map/<file>`` view.
"""
import asyncio
import copy
import filecmp
import json
import logging
import os
import shutil
from pathlib import Path

import aiofiles
import aiofiles.os
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

DOMAIN = "bps"
STORAGE_VERSION = 1
STORAGE_KEY_LAYOUT = "bps"                       # -> config/.storage/bps
STORAGE_KEY_CALIB = "bps_calibration_state"      # -> config/.storage/bps_calibration_state
STORAGE_KEY_SURVEY = "bps_survey"                # -> config/.storage/bps_survey

# Serializes read-modify-write sequences on the layout across every writer
# (panel save + calibration). Lives here so both importers share one lock
# without an import cycle (was previously defined in calibration.py).
BPS_FILE_LOCK = asyncio.Lock()


# Floor-plan images. They used to sit in ``www/bps_maps`` next to the old flat
# files, and Home Assistant serves everything under ``www`` to anyone at
# ``/local/`` without logging in: a picture of the inside of the home, under a
# guessable floor name. They now live outside ``www``.
MAPS_DIRNAME = "bps_maps"                        # -> config/bps_maps
LEGACY_MAPS_SUBPATH = "www/bps_maps"             # served at /local/bps_maps
MAP_IMAGE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".jfif", ".jpe", ".gif", ".webp", ".bmp", ".svg", ".avif",
})


def maps_dir(hass) -> Path:
    """Where floor-plan images live: ``config/bps_maps`` (not web-served)."""
    return Path(hass.config.path(MAPS_DIRNAME))


def legacy_maps_dir(hass) -> Path:
    """The old, public ``config/www/bps_maps``."""
    return Path(hass.config.path(LEGACY_MAPS_SUBPATH))


def _legacy_layout_path(hass) -> Path:
    return legacy_maps_dir(hass) / "bpsdata.txt"


def _legacy_calib_path(hass) -> Path:
    return legacy_maps_dir(hass) / "bps_calibration_state.json"


def _bucket(hass) -> dict:
    return hass.data.setdefault(DOMAIN, {})


def _layout_store(hass) -> Store:
    bucket = _bucket(hass)
    store = bucket.get("_layout_store")
    if store is None:
        store = bucket["_layout_store"] = Store(hass, STORAGE_VERSION, STORAGE_KEY_LAYOUT)
    return store


def _calib_store(hass) -> Store:
    bucket = _bucket(hass)
    store = bucket.get("_calib_store")
    if store is None:
        store = bucket["_calib_store"] = Store(hass, STORAGE_VERSION, STORAGE_KEY_CALIB)
    return store


def _survey_store(hass) -> Store:
    bucket = _bucket(hass)
    store = bucket.get("_survey_store")
    if store is None:
        store = bucket["_survey_store"] = Store(hass, STORAGE_VERSION, STORAGE_KEY_SURVEY)
    return store


# --- Layout (bpsdata) --------------------------------------------------------

def get_bps_data(hass):
    """The cached layout for READ-ONLY consumers.

    Defaults to ``[]`` on a fresh install, matching the old empty-file
    behaviour (a populated layout is a dict; consumers guard with isinstance).
    """
    return _bucket(hass).get("layout", [])


def get_bps_data_for_edit(hass):
    """A deep copy of the layout for read-modify-write callers (calibration).

    Returns ``None`` when there is no layout yet — matching the old
    ``_read_coords`` contract — so callers must never mutate the live cache
    the tracking loop reads.
    """
    data = get_bps_data(hass)
    return copy.deepcopy(data) if isinstance(data, dict) else None


async def load_bps_data(hass):
    """Load the layout from the store into the in-memory cache (at setup).

    A corrupt/unreadable store must not abort setup — the old flat-file reader
    tolerated bad JSON and ran with an empty layout, so keep that resilience.
    """
    try:
        data = await _layout_store(hass).async_load()
    except Exception as e:
        _LOGGER.error("Could not load layout from storage; starting empty: %s", e)
        data = None
    _bucket(hass)["layout"] = data if data is not None else []
    return _bucket(hass)["layout"]


async def save_bps_data(hass, data) -> None:
    """Persist the layout dict atomically, THEN refresh the cache.

    Uses ``async_save`` (immediate atomic write), never ``async_delay_save`` —
    a debounced write could still be lost on a crash inside the delay window.
    Persist first so a raising write leaves the cache matching what survives a
    restart rather than running ahead of disk.
    """
    await _layout_store(hass).async_save(data)
    _bucket(hass)["layout"] = data


# --- Calibration state -------------------------------------------------------

async def load_calib_state(hass):
    """The persisted calibration state, or None on first run / if unreadable."""
    try:
        return await _calib_store(hass).async_load()
    except Exception as e:
        _LOGGER.warning("Could not load calibration state; starting cold: %s", e)
        return None


async def save_calib_state(hass, payload) -> None:
    await _calib_store(hass).async_save(payload)


# --- Robot survey (settings, registration, plan, run summaries) ---------------
# Kept out of the layout on purpose: the layout is deep-copied per tracker on
# every tracking tick, and a stale panel save writes it back verbatim, which
# would silently drop anything the survey stored there.

async def load_survey(hass):
    """The persisted survey state, or None on first run / if unreadable."""
    try:
        return await _survey_store(hass).async_load()
    except Exception as e:
        _LOGGER.warning("Could not load the robot survey state; starting empty: %s", e)
        return None


async def save_survey(hass, payload) -> None:
    # A snapshot, not the live dict: HA serialises the data in the executor,
    # while the survey keeps updating its state on the event loop.
    await _survey_store(hass).async_save(copy.deepcopy(payload))


# --- One-time migration of the old flat files -------------------------------

async def _read_legacy(path: Path):
    """Read a legacy file. Returns (content, existed)."""
    try:
        async with aiofiles.open(path, "r") as f:
            return await f.read(), True
    except FileNotFoundError:
        return None, False
    except OSError as e:
        _LOGGER.warning("Could not read legacy file %s: %s", path, e)
        return None, True  # exists but unreadable — don't delete it


async def _remove_legacy(path: Path) -> None:
    if not path.exists():
        return
    try:
        await aiofiles.os.remove(path)
        _LOGGER.info("Removed legacy file %s (data now lives in .storage)", path.name)
    except OSError as e:
        _LOGGER.error(
            "Could not remove legacy %s — it stays readable via /local until "
            "removed by hand: %s", path.name, e)


async def migrate_legacy(hass) -> None:
    """Move the old ``www/bps_maps`` files into the store, once.

    Idempotent: only runs while the store is still empty. For each file:
    a blank/whitespace file (the issue-#104 artifact — no recoverable data) is
    deleted; a corrupt-but-non-empty file is LEFT in place (may be
    hand-recoverable); a valid file is saved to the store, verified, and only
    then deleted — closing the ``/local/`` exposure. The map images are then
    moved out of ``www/bps_maps`` too, every boot (see
    ``migrate_legacy_map_images``).
    """
    await _migrate_one(
        _layout_store(hass), _legacy_layout_path(hass), "layout",
        lambda parsed: isinstance(parsed, (dict, list)),
    )
    await _migrate_one(
        _calib_store(hass), _legacy_calib_path(hass), "calibration state",
        lambda parsed: isinstance(parsed, dict),
    )
    try:
        await hass.async_add_executor_job(
            migrate_legacy_map_images, legacy_maps_dir(hass), maps_dir(hass))
    except Exception as e:  # never abort setup over a file move
        _LOGGER.error("Could not move the floor-plan images out of www/bps_maps: %s", e)


def migrate_legacy_map_images(legacy: Path, target: Path) -> list:
    """Move floor-plan images from ``www/bps_maps`` to ``config/bps_maps``.

    Runs every boot and is idempotent, so an image restored from an old backup
    or dropped into the old folder by hand is moved too. Only image files are
    moved; anything else in the old folder is not ours to touch, so it stays
    (and is named in a warning, since it is still public).

    A name that already exists in the new folder is never overwritten. When
    both copies hold the same bytes the public one is simply deleted; when
    they differ the public one is left where it is and logged, since only the
    user can say which is right. A symlink is left too (moved, it would point
    outside the private folder and the map view would refuse it). The old
    folder is removed once it is empty. Returns the names that left ``www``.

    When both paths are the same folder (one linked to the other, or one host
    folder mounted at both), nothing is touched: every "public copy" would be
    the private file itself, and deleting it would lose the floor plan.
    Blocking: call it from an executor.
    """
    target.mkdir(parents=True, exist_ok=True)
    if not legacy.is_dir():
        return []
    if _same_folder(legacy, target):
        _LOGGER.warning(
            "www/bps_maps and config/%s are the same folder (a link or a shared "
            "mount), so the floor plans in it are still public at /local/bps_maps. "
            "BPS left them alone; remove the link to make them private.",
            MAPS_DIRNAME)
        return []
    moved = []
    left = []
    for f in sorted(legacy.iterdir()):
        if f.suffix.lower() not in MAP_IMAGE_EXTS:
            if f.name not in _LEGACY_DATA_FILES and f.is_file():
                left.append(f.name)
            continue
        if f.is_symlink():
            _LOGGER.warning(
                "www/bps_maps/%s is a link, so BPS left it there and it is still "
                "public at /local/bps_maps. Put the image itself in config/%s.",
                f.name, MAPS_DIRNAME)
            continue
        if not f.is_file():
            continue
        try:
            if _move_map_image(f, target / f.name):
                moved.append(f.name)
        except OSError as e:
            # One stuck file must not keep the others public.
            _LOGGER.error("Could not move map image %s out of www/bps_maps: %s", f.name, e)
    if left:
        # Not images BPS knows, so not moved; but anything here is public.
        _LOGGER.warning(
            "www/bps_maps still holds %s, which BPS doesn't treat as floor plans. "
            "Anything in that folder is public at /local/bps_maps.",
            ", ".join(left))
    if not legacy.is_symlink() and not _is_junction(legacy):
        try:
            legacy.rmdir()  # only succeeds once it is empty
        except OSError:
            pass
    return moved


# The old flat files _migrate_one handles (a corrupt one is left for recovery).
_LEGACY_DATA_FILES = frozenset({"bpsdata.txt", "bps_calibration_state.json"})


def _same_folder(a: Path, b: Path) -> bool:
    """True when a and b are one folder: linked, junctioned or bind-mounted.

    Compares the folders' identity (device + inode), which sees through a bind
    mount where comparing resolved paths would not.
    """
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _maybe_one_file_on_two_mounts(a: Path, b: Path) -> bool:
    """True when a and b may be one file seen through two mounts.

    Two mounts of one NFS/CIFS share report different devices, so samefile()
    says no, but the server's file id, size and change time all match. A hard
    link (same device) is two names, so deleting one of them is safe.
    """
    sa, sb = os.stat(a), os.stat(b)
    return (sa.st_dev != sb.st_dev and sa.st_ino != 0 and sa.st_ino == sb.st_ino
            and sa.st_size == sb.st_size and sa.st_mtime_ns == sb.st_mtime_ns)


def _is_junction(p: Path) -> bool:
    is_junction = getattr(p, "is_junction", None)  # Python 3.12+
    return bool(is_junction and is_junction())


def _move_map_image(f: Path, dest: Path) -> bool:
    """Take one image out of www; True when the public copy is gone. Blocking."""
    if dest.exists() or dest.is_symlink():
        # The two folders are known to be different (see _same_folder), so f
        # and dest are different names: deleting f can't delete dest. Unless
        # they are one network share mounted twice, which reports two devices.
        if not dest.is_symlink() and dest.is_file() and _maybe_one_file_on_two_mounts(f, dest):
            _LOGGER.warning(
                "www/bps_maps/%s and config/%s/%s look like one file on a share "
                "mounted at both places, so BPS left it alone. It is still public "
                "at /local/bps_maps: unmount the share from www/bps_maps rather "
                "than deleting the file, which would delete both.",
                f.name, MAPS_DIRNAME, f.name)
            return False
        if (not dest.is_symlink() and dest.is_file()
                and filecmp.cmp(f, dest, shallow=False)):
            f.unlink()  # the same picture is already private: drop the public copy
            _LOGGER.info("Removed the public copy of map image %s (already in config/%s)",
                         f.name, MAPS_DIRNAME)
            return True
        _LOGGER.warning(
            "Map image %s is in both www/bps_maps and config/%s and the two "
            "differ. BPS uses the one in config/%s; the www copy is still "
            "public at /local/bps_maps until you remove it.",
            f.name, MAPS_DIRNAME, MAPS_DIRNAME)
        return False
    _move_file(f, dest)
    _LOGGER.info("Moved map image %s out of www/bps_maps (no longer public)", f.name)
    return True


def _move_file(src: Path, dest: Path) -> None:
    """Move src to dest (dest must not exist). Blocking."""
    try:
        os.replace(src, dest)
        return
    except OSError:
        pass
    # Another filesystem (www mounted elsewhere): copy under a temporary name
    # and rename into place, so an interrupted copy can never leave a
    # half-written image under the real name; then drop the original.
    tmp = dest.with_name(f".{dest.name}.bps-moving")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()
    src.unlink()


async def _migrate_one(store: Store, legacy: Path, label: str, is_valid) -> None:
    try:
        existing = await store.async_load()
    except Exception as e:
        # Corrupt/unreadable store: don't migrate over it (may be recoverable)
        # and don't touch the legacy file — just don't crash setup.
        _LOGGER.warning("Could not read %s store; leaving legacy file: %s", label, e)
        return
    if existing is not None:
        # Store already owns the data. Retry the cleanup every boot so a
        # previously-failed delete (or a legacy file restored from a backup)
        # can't linger /local-exposed forever.
        await _remove_legacy(legacy)
        return
    content, existed = await _read_legacy(legacy)
    if not existed or content is None:
        return  # fresh install, or unreadable — leave it
    if not content.strip():
        # 0-byte / whitespace: the data-loss artifact, nothing to recover.
        await _remove_legacy(legacy)
        return
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        _LOGGER.warning(
            "Legacy %s file %s is not valid JSON; leaving it in place for "
            "manual recovery and starting empty", label, legacy.name)
        return
    if not is_valid(parsed):
        _LOGGER.warning("Legacy %s file %s has unexpected shape; leaving it", label, legacy.name)
        return
    await store.async_save(parsed)
    if await store.async_load() is None:
        _LOGGER.error("Migrating %s to storage failed to verify; keeping %s", label, legacy.name)
        return
    _LOGGER.info("Migrated %s from %s into .storage", label, legacy.name)
    await _remove_legacy(legacy)
