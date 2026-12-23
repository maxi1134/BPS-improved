"""Reset must be visible: the API says which corrections are in use, and the
panel shows that next to the last solve's report, which outlives a reset."""
import asyncio
import json
import re

import pytest

import bps
from bps import calibration
from conftest import ADMIN, make_hass
from test_panel_js import NODE, PRELUDE, SCRIPT, _node

RESULT = {
    "floor": "Home", "solved_at": "2026-12-21T00:26:23+00:00", "pairs_used": 6,
    "bidirectional_pairs": 3, "error_factor_before": 1.5, "error_factor_after": 1.2,
    "receivers": {"a": 0.8, "b": 1.25, "c": 1.0}, "matrix": [], "low_confidence": [],
    "missing_unmatched": [], "missing_no_data": [],
}


class _Req:
    def __init__(self, hass, body=None):
        self.app = {"hass": hass}
        self._body = body

    def get(self, key, default=None):
        return ADMIN if key == "hass_user" else default

    def __getitem__(self, key):
        return ADMIN

    async def json(self):
        return self._body


def _layout():
    return {"floor": [
        {"name": "Home", "scale": 50, "receivers": [{"entity_id": s} for s in "abc"]},
        {"name": "Up", "scale": 50, "receivers": [{"entity_id": "a", "correction": 1.1}]},
    ]}


def test_api_reports_corrections_in_use_through_apply_and_reset(tmp_path):
    hass = make_hass(tmp_path)
    api = calibration.BPSCalibrationAPI()

    async def main():
        await bps.save_bps_data(hass, _layout())
        cal = calibration.get_calibration_state(hass)
        cal["results"]["Home"] = dict(RESULT)

        async def call(body=None):
            res = await (api.post(_Req(hass, body)) if body else api.get(_Req(hass)))
            assert res.status == 200
            return res.json_body

        # Solved, not applied.
        assert (await call())["in_use"] == {"Home": {}, "Up": {"a": 1.1}}
        res = await call({"action": "apply", "floor": "Home"})
        assert res["applied"] == 3
        assert res["in_use"] == {"Home": RESULT["receivers"], "Up": {"a": 1.1}}
        # Reset empties that floor only; the report stays.
        res = await call({"action": "reset", "floor": "Home"})
        assert res["reset"] == 3
        assert res["in_use"] == {"Home": {}, "Up": {"a": 1.1}}
        assert res["results"]["Home"]["receivers"] == RESULT["receivers"]
        assert all("correction" not in r for r in bps.get_bps_data(hass)["floor"][0]["receivers"])
        assert (await call({"action": "reset", "floor": "Home"}))["reset"] == 0
    asyncio.run(main())


@pytest.mark.parametrize("layout", [
    None, [], {}, {"floor": None}, {"floor": ["x", {"name": None}]},
])
def test_in_use_survives_an_odd_layout(tmp_path, layout):
    hass = make_hass(tmp_path)
    if layout is not None:
        hass.data["bps"] = {"layout": layout}
    assert calibration._corrections_in_use(hass) == {}


def test_in_use_skips_what_tracking_ignores(tmp_path):
    hass = make_hass(tmp_path)
    hass.data["bps"] = {"layout": {"floor": [
        {"name": "F", "receivers": ["x", {"entity_id": "a", "correction": 0},
                                    {"entity_id": "b", "correction": "1"},
                                    {"entity_id": "c", "correction": 2}]},
        {"name": "G", "receivers": None}]}}
    assert calibration._corrections_in_use(hass) == {"F": {"c": 2}, "G": {}}


PANEL = PRELUDE + r"""
const handlers = {};
const els = {};
const document = { getElementById: (id) => els[id] || (els[id] = {
  id, style: {}, value: "", textContent: "", innerHTML: "", checked: false,
  addEventListener(ev, fn) { handlers[id + ":" + ev] = fn; } }) };
globalThis.setInterval = () => 1; globalThis.clearInterval = () => {};
const RESULT = __RESULT__;
let mode = "off", inUse = { Home: { ...RESULT.receivers } };
const reply = (extra) => ({ state: "idle", mode, results: { Home: RESULT }, pair_counts: {},
  error: null, last_solved_at: null, hold: null, ...(inUse ? { in_use: inUse } : {}), ...extra });
async function bpsFetch(url, opts) {
  const action = opts && JSON.parse(opts.body).action;
  let extra = {};
  if (action === "reset") { extra.reset = Object.keys(inUse.Home).length; inUse = { Home: {} }; }
  if (action === "apply") { inUse = { Home: { ...RESULT.receivers } }; extra.applied = 3; }
  return new Response(JSON.stringify(reply(extra)), { status: 200 });
}
const toasts = []; const bpsToast = (m) => toasts.push(m); const bpsConfirm = async () => true;
let fetched = 0; const fetchBPSData = async () => { fetched += 1; };
const mapname = { value: "Home" }, mapSelector = document.getElementById("mapSelector");
const finalcords = { floor: [{ name: "Home", receivers: [{ entity_id: "a" }, { entity_id: "b" }, { entity_id: "c" }] }] };
const savebuttondiv = { contains: () => false }, saveButton = {}, recDistToggle = { checked: false };
const sameFloorName = (a, b) => String(a).toLowerCase() === String(b).toLowerCase();
const surveyReady = false;
__ESC__
__CALIB__
const snap = () => ({ cols: (els.calibResults.innerHTML.match(/in use now/g) || []).length,
  none: (els.calibResults.innerHTML.match(/>none</g) || []).length,
  factors: (els.calibResults.innerHTML.match(/>×/g) || []).length,
  note: els.calibStatus.textContent.includes("No corrections in use on this floor") });
(async () => {
  const out = {};
  await pollCalibration(); out.applied = snap();
  await handlers["calibReset:click"](); out.reset = snap(); out.toast = toasts.pop();
  await handlers["calibReset:click"](); out.again = toasts.pop();
  await handlers["calibApply:click"](); out.reapplied = snap();
  mode = "auto"; await pollCalibration(); await handlers["calibReset:click"](); out.auto = snap();
  inUse = null; await pollCalibration(); out.old_backend = snap();
  out.fetched = fetched;
  console.log(JSON.stringify(out));
})().catch((e) => { console.log(JSON.stringify({ error: String(e && e.stack || e) })); });
"""


def _esc_html():
    m = re.search(r"\n *(?:const escHtml *=.*?;|function escHtml\(.*?\})\n", SCRIPT, re.S)
    assert m
    return m.group(0)


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_panel_shows_the_reset(tmp_path):
    start = SCRIPT.index("    const calibStart = document.getElementById('calibStart');")
    end = SCRIPT.index("    pollCalibration();\n\n    // =====", start)
    js = (PANEL.replace("__RESULT__", json.dumps(RESULT)).replace("__ESC__", _esc_html())
          .replace("__CALIB__", SCRIPT[start:end]))
    in_use = {"cols": 1, "none": 0, "factors": 6, "note": False}
    cleared = {"cols": 1, "none": 3, "factors": 3, "note": True}
    assert _node(tmp_path, js) == {
        "applied": in_use,
        "reset": cleared,
        "toast": "Corrections removed from 3 receiver(s).",
        "again": "No corrections to remove: none are in use on this floor.",
        "reapplied": in_use,
        "auto": cleared,
        # A panel ahead of the backend (no restart yet) claims nothing.
        "old_backend": {"cols": 0, "none": 0, "factors": 3, "note": False},
        "fetched": 4,
    }
