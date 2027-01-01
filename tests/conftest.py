"""Test bootstrap: stub the Home Assistant runtime so the real `bps` package
imports without a full HA install.

The BPS backend pulls in a handful of `homeassistant.*` modules (plus aiofiles,
aiohttp, voluptuous, watchdog) purely for type/registration plumbing that the
unit tests never exercise. We install lightweight fakes for those in
`sys.modules` BEFORE anything imports `bps`, then let the genuinely numeric
dependencies (numpy, scipy, shapely) load for real — the positioning and
geometry maths under test run against the actual libraries.
"""
import json
import os
import sys
import types
from pathlib import Path

import pytest


def _module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


class _FakeDistanceConverter:
    VALID_UNITS = {"m", "ft"}

    @staticmethod
    def convert(value, from_unit, to_unit):
        # Only feet->metres is exercised by the tests.
        return value * 0.3048 if from_unit == "ft" else value


# --- Functional-enough aiofiles / aiohttp.web fakes -------------------------- #
# The save/read handlers do real file I/O and build aiohttp responses; back
# those with a tiny synchronous-under-the-hood async shim so tests can exercise
# the actual handler flow (e.g. the write-after-validate ordering, audit #2).
class _AsyncFile:
    def __init__(self, path, mode):
        self._f = open(path, mode)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self._f.close()

    async def read(self):
        return self._f.read()

    async def write(self, data):
        return self._f.write(data)


def _aiofiles_open(path, mode="r", *a, **k):
    return _AsyncFile(path, mode)


async def _aiofiles_makedirs(*a, **k):
    return None


async def _aiofiles_remove(path):
    os.remove(path)


# --- Fake homeassistant.helpers.storage.Store -------------------------------
# Backed by a per-`hass` dict so a "restart" (fresh cache, same hass) still
# loads what was saved. Records save calls so tests can assert async_save is
# used (never async_delay_save) and that only complete dicts are persisted.
class _FakeStore:
    def __init__(self, hass, version, key):
        self._hass = hass
        self._key = key
        if not hasattr(hass, "_store_backing"):
            hass._store_backing = {}
            hass._store_saves = []
            hass._store_delay_saves = []

    async def async_load(self):
        import copy as _copy
        # Simulate a corrupt/unreadable store file (HA raises HomeAssistantError).
        if self._key in getattr(self._hass, "_store_raise_on_load", ()):
            raise ValueError(f"corrupt store {self._key}")
        return _copy.deepcopy(self._hass._store_backing.get(self._key))

    async def async_save(self, data):
        # Round-trip through JSON like real HA Store, so a non-JSON-serializable
        # value (e.g. a numpy scalar or set) fails the test as it would in prod.
        self._hass._store_saves.append((self._key, data))
        self._hass._store_backing[self._key] = json.loads(json.dumps(data))

    async def async_delay_save(self, data_func, delay=None):
        self._hass._store_delay_saves.append(self._key)


class _Response:
    def __init__(self, status=200, text="", headers=None, body=None, content_type=None, **k):
        self.status = status
        self.body_text = text
        self.body = body
        self.content_type = content_type
        self.headers = dict(headers or {})


class _FileResponse(_Response):
    """aiohttp.web.FileResponse stand-in: remembers the path it would send."""

    def __init__(self, path, chunk_size=256 * 1024, status=200, reason=None, headers=None):
        super().__init__(status=status, headers=headers)
        self.path = path


def _json_response(data=None, status=200, headers=None):
    r = _Response(status=status, headers=headers)
    r.json_body = data
    return r


def _install_homeassistant_stubs():
    aiofiles_mod = _module("aiofiles", open=_aiofiles_open)
    # `import aiofiles.os` reads `.os` off the parent; attach it explicitly.
    aiofiles_mod.os = _module("aiofiles.os", makedirs=_aiofiles_makedirs, remove=_aiofiles_remove)
    _module("homeassistant.helpers.storage", Store=_FakeStore)
    _module("aiohttp", web=types.SimpleNamespace(
        Response=_Response, json_response=_json_response, FileResponse=_FileResponse,
        HTTPRequestEntityTooLarge=type("HTTPRequestEntityTooLarge", (Exception,), {}),
    ))
    _module("homeassistant")
    components = _module("homeassistant.components")
    _module("homeassistant.components.http", HomeAssistantView=object)

    class _SensorEntity:
        """Just enough of SensorEntity for sensor.py's classes to construct."""

    _module(
        "homeassistant.components.sensor",
        SensorEntity=_SensorEntity,
        SensorStateClass=types.SimpleNamespace(MEASUREMENT="measurement"),
    )
    # DeviceInfo is a TypedDict in HA: a plain dict at runtime.
    _module("homeassistant.helpers.entity", DeviceInfo=dict)

    async def _async_register_panel(*a, **k):
        return None

    panel_custom = _module("homeassistant.components.panel_custom",
                           async_register_panel=_async_register_panel)
    # `from homeassistant.components import panel_custom` reads the attribute
    # off the parent package, so expose it there too.
    components.panel_custom = panel_custom
    _module(
        "homeassistant.components.frontend",
        async_register_built_in_panel=lambda *a, **k: None,
        async_remove_panel=lambda *a, **k: None,
    )
    helpers = _module("homeassistant.helpers")
    # `from homeassistant.helpers.storage import Store` — expose the submodule
    # on its parent (as done for panel_custom above).
    helpers.storage = sys.modules["homeassistant.helpers.storage"]
    _module("homeassistant.helpers.event", async_track_state_change_event=lambda *a, **k: None)

    class _HomeAssistantError(Exception):
        pass

    class _Unauthorized(_HomeAssistantError):
        pass
    _module("homeassistant.exceptions", HomeAssistantError=_HomeAssistantError,
            Unauthorized=_Unauthorized)

    def _register_admin_service(hass, domain, service, service_func, schema=None):
        """Stand-in for helpers.service.async_register_admin_service: the
        handler lands in hass.data["_admin_services"] for the tests to call,
        behind HA's check: a call made for a user (call.context.user_id, a
        key of hass.data["_users"]) must be an administrator's; one made for
        no user (an automation's) goes through."""
        async def admin_only(call):
            user_id = getattr(call.context, "user_id", None)
            if user_id is not None:
                user = hass.data.get("_users", {}).get(user_id)
                if user is None or not user.is_admin:
                    raise _Unauthorized(f"{domain}.{service} is for administrators")
            return await service_func(call)
        hass.data.setdefault("_admin_services", {})[(domain, service)] = admin_only
    helpers.service = _module("homeassistant.helpers.service",
                              async_register_admin_service=_register_admin_service)
    _module("homeassistant.helpers.template", Template=object)

    class _Context:
        """Stand-in for core.Context: who a service call is made for."""

        def __init__(self, user_id=None, parent_id=None, id=None):
            self.user_id = user_id
            self.parent_id = parent_id
            self.id = id

    class _HassJob:
        """Stand-in for core.HassJob: just carries the target."""

        def __init__(self, target, name=None, **kw):
            self.target = target
            self.name = name

    _module("homeassistant.core", HomeAssistant=object, callback=lambda f: f,
            Context=_Context, HassJob=_HassJob)
    _module("homeassistant.helpers.entity_registry")
    class _DeviceEntry:
        """Stand-in for dr.DeviceEntry; tests build devices from it."""

    _module("homeassistant.helpers.device_registry", DeviceEntry=_DeviceEntry)
    # The running core's version: sensor.py picks via_device_id or via_device
    # from it. Tests that care patch sensor.VIA_DEVICE_ID_SUPPORTED instead.
    _module("homeassistant.const", UnitOfLength=types.SimpleNamespace(METERS="m"),
            MAJOR_VERSION=2026, MINOR_VERSION=10)
    import datetime as _datetime
    # dt_util.now() is HA's local time; the host's is close enough for tests.
    util_dt = _module("homeassistant.util.dt", now=lambda: _datetime.datetime.now())
    _module("homeassistant.util", slugify=lambda s: s, dt=util_dt)
    _module("homeassistant.util.unit_conversion", DistanceConverter=_FakeDistanceConverter)
    _module(
        "voluptuous",
        Schema=lambda *a, **k: None, Required=lambda *a, **k: None,
        Optional=lambda *a, **k: None, Coerce=lambda *a, **k: None,
        All=lambda *a, **k: None, Length=lambda *a, **k: None, Range=lambda *a, **k: None,
    )
    # NOTE: no watchdog stub — the integration no longer imports it (the file
    # watcher was removed when the layout moved to the Store). If a stray import
    # comes back, the suite will fail loudly here.


_install_homeassistant_stubs()
# custom_components/ on the path so `import bps` resolves to the integration.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components"))


def make_hass(config_dir=None):
    """A minimal fake Home Assistant for storage/handler tests.

    Carries `.data`, a `.config.path()` rooted at config_dir (or cwd), and the
    per-hass Store backing the fake Store reads/writes.
    """
    root = Path(config_dir) if config_dir else Path(".")
    hass = types.SimpleNamespace()
    hass.data = {}
    hass.config = types.SimpleNamespace(path=lambda *p: str(root.joinpath(*p)))
    hass._store_backing = {}
    hass._store_saves = []
    hass._store_delay_saves = []
    hass._store_raise_on_load = set()   # store keys whose async_load should raise

    async def _executor(func, *args):
        # Run inline: the tests are single-threaded and only need the awaitable
        # contract, not real off-loop execution.
        return func(*args)

    hass.async_add_executor_job = _executor

    def _register_service(domain, service, service_func, schema=None):
        """Stand-in for hass.services.async_register: anyone's service."""
        hass.data.setdefault("_services", {})[(domain, service)] = service_func
    hass.services = types.SimpleNamespace(async_register=_register_service)
    return hass


# Stand-ins for request["hass_user"] (access.py checks only .is_admin).
ADMIN = types.SimpleNamespace(is_admin=True)
NON_ADMIN = types.SimpleNamespace(is_admin=False)


@pytest.fixture
def hass(tmp_path):
    return make_hass(tmp_path)
