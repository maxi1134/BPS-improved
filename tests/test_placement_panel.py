"""Run the panel's receiver-placement card under node, instead of grepping it.

The real block of script.js (from its "Receiver placement" marker to the tab
switching) runs with the DOM, fetch and localStorage stubbed. Skipped when node
is not installed.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import bps

SCRIPT = (Path(bps.__file__).parent / "frontend" / "script.js").read_text(encoding="utf-8")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _block():
    start = SCRIPT.index("    // --- Receiver placement (Receiver Calibration tab, issue #81)")
    end = SCRIPT.index("    // Tab switching: show one panel at a time.")
    block = SCRIPT[start:end]
    # The tick debounce, shortened so the tests do not wait for it.
    assert "const PL_TICK_DELAY_MS = 700;" in block
    return block.replace("const PL_TICK_DELAY_MS = 700;", "const PL_TICK_DELAY_MS = 30;")


def _helper(name):
    m = re.search(r"\n    const %s = .*?;\n" % name, SCRIPT, re.S)
    assert m, name
    return m.group(0)


def _function(name):
    m = re.search(r"\n( *)function %s\(.*?\n\1\}\n" % name, SCRIPT, re.S)
    assert m, name
    return m.group(0)


PRELUDE = r"""
const els = {};
// A 2D context that accepts every call: the tests read the DOM text, not pixels.
const ctx2d = new Proxy({}, {
    get: (t, k) => (k in t ? t[k] : (k === "measureText" ? () => ({ width: 10 }) : () => {})),
    set: (t, k, v) => { t[k] = v; return true; },
});
function el(id) {
    if (!els[id]) els[id] = {
        id, textContent: "", innerHTML: "", style: {}, disabled: false, value: "",
        checked: true, listeners: {}, options: [], width: 0, height: 0,
        addEventListener(type, fn) { this.listeners[type] = fn; },
        getContext() { return ctx2d; },
    };
    return els[id];
}
// Floor images load at once unless a test holds one back with imgGates[url].
const imgGates = {};
// The panel's logged-in fetch of a floor plan (fetchFloorImage): it records
// the file asked for and hands back a blob: URL, or null for a file in
// failImages.
const imageFetches = [];
const failImages = new Set();
const revoked = [];
async function fetchFloorImage(name) {
    imageFetches.push(name);
    return failImages.has(name) ? null : `blob:${name}`;
}
URL.revokeObjectURL = (u) => { revoked.push(u); };
const brokenImages = new Set();     // blob: URLs whose picture won't decode
class Image {
    set src(u) {
        const go = () => {
            if (brokenImages.has(u)) { this.onerror(); return; }
            this.naturalWidth = 2000; this.naturalHeight = 1000; this.onload();
        };
        if (imgGates[u]) imgGates[u].then(go); else setTimeout(go, 0);
    }
}
let inputs = [];
const document = {
    getElementById: el,
    querySelectorAll: (sel) => sel.startsWith("#plTrackers") ? inputs : [],
};
const store = {};
const localStorage = {
    getItem: k => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
};
const requests = [];
const signals = [];
let respond = () => new Response(JSON.stringify(REPORT), { status: 200 });
const BPS_DENIED_HEADER = "X-BPS-Access";
function bpsDenied(res) {
    return !!res && res.status === 403 && res.headers.get(BPS_DENIED_HEADER) === "denied";
}
async function bpsFetch(url, opts = {}) {
    requests.push(url);
    signals.push(opts.signal || null);
    return respond(url, opts);
}
function removeExtension(f) { return f.replace(/\.[^/.]+$/, ""); }
const mapSelector = { options: [] };
let SelMapName = "";
// The calibration tab's {floor: "robot"} for corrections the robot survey set.
let calibInUseSource = null;
const mapname = { value: "" };
"""


def _run(tmp_path, report, body):
    js = ("const REPORT = %s;\n" % json.dumps(report) + PRELUDE
          + _helper("sameFloorName") + _helper("escHtml") + _function("selectedFloorResult") + _block()
          + "\n(async () => { try {\n" + body
          + "\n} catch (e) { console.log(JSON.stringify({error: String(e && e.stack || e)})); } })();\n")
    f = tmp_path / "h.js"
    f.write_text(js, encoding="utf-8")
    p = subprocess.run([NODE, str(f)], capture_output=True, text=True, timeout=60)
    lines = p.stdout.strip().splitlines()
    assert lines, p.stderr
    out = json.loads(lines[-1])
    assert "error" not in out, (out, p.stderr)
    return out


EMPTY = {"model": {"a": 0.6, "b": 0, "pairs": 0, "calibrated": False},
         "trackers": [], "floors": [], "history": {"enabled": True, "max_age_h": 6}}


def test_the_saved_choice_decides_the_query(tmp_path):
    out = _run(tmp_path, EMPTY, r"""
        const key = "bpsPlacementTrackers";
        await plRun();
        store[key] = JSON.stringify({off: ["robot", "car"], on: []}); await plRun();
        store[key] = JSON.stringify({off: [], on: ["tag_unfiltered"]}); await plRun();
        store[key] = JSON.stringify({off: ["robot"], on: ["tag_unfiltered", 5]}); await plRun();
        store[key] = "not json"; await plRun();
        store[key] = JSON.stringify(["robot"]); await plRun();
        console.log(JSON.stringify({requests, status: el("plStatus").textContent,
                                    disabled: el("plRun").disabled}));
    """)
    assert out["requests"] == [
        "/api/bps/placement",                       # no choice: the server's default
        "/api/bps/placement?exclude=robot%2Ccar",
        "/api/bps/placement?include=tag_unfiltered",
        "/api/bps/placement?exclude=robot&include=tag_unfiltered",
        "/api/bps/placement",                       # garbage in storage: the default
        "/api/bps/placement",
    ]
    assert out["status"] == "No floors to analyze yet." and out["disabled"] is False


TRACKERS = [
    {"entity": "tag", "hours": 3, "height": 0.1, "used": True, "twin_of": None},
    {"entity": "tag_unfiltered", "hours": 3, "height": 0.1, "used": False, "twin_of": "tag"},
    {"entity": "robot", "hours": 9, "height": 0.1, "used": True, "twin_of": None}]


def test_a_tick_changes_only_that_trackers_choice(tmp_path):
    out = _run(tmp_path, dict(EMPTY, trackers=TRACKERS), r"""
        const key = "bpsPlacementTrackers";
        // "car" was unticked last week and is not in the history right now.
        store[key] = JSON.stringify({off: ["car"], on: []});
        await plRun();
        const tick = (ent, checked) => el("plTrackers").listeners.change(
            {target: {matches: () => true, checked, dataset: {plTracker: ent}}});
        const saved = [];
        tick("robot", false); saved.push(JSON.parse(store[key]));
        tick("tag_unfiltered", true); saved.push(JSON.parse(store[key]));
        tick("tag_unfiltered", false); saved.push(JSON.parse(store[key]));
        tick("robot", true); tick("robot", false); saved.push(JSON.parse(store[key]));
        await new Promise(r => setTimeout(r, 80));
        console.log(JSON.stringify({requests, saved}));
    """)
    assert out["saved"] == [
        {"off": ["car", "robot"], "on": []},
        {"off": ["car", "robot"], "on": ["tag_unfiltered"]},
        {"off": ["car", "robot"], "on": []},          # a twin unticked is its default
        {"off": ["car", "robot"], "on": []},
    ]
    # Five ticks in a row run one analysis, with every choice in it.
    assert out["requests"] == ["/api/bps/placement?exclude=car",
                               "/api/bps/placement?exclude=car%2Crobot"]


def test_a_newer_run_aborts_the_older_request(tmp_path):
    out = _run(tmp_path, EMPTY, r"""
        let release;
        const slow = new Promise(r => { release = r; });
        respond = () => slow.then(() => new Response(JSON.stringify(REPORT), {status: 200}));
        const first = plRun();
        respond = () => new Response(JSON.stringify(REPORT), {status: 200});
        await plRun();
        release(); await first;
        console.log(JSON.stringify({aborted: signals.map(x => x && x.aborted),
                                    status: el("plStatus").textContent}));
    """)
    assert out["aborted"] == [True, False]
    assert out["status"] == "No floors to analyze yet."


def _floor(name, zone):
    return {"name": name, "ok": True, "tracked_s": 0, "tracked_h": 0, "heights": [],
            "grid": {"x0": 0, "y0": 0, "step": 25, "nx": 1, "ny": 1, "err": [1.0], "in_zone": [1]},
            "zones": [{"zone": zone, "err_m": 1.0, "near_receivers": 1, "avg_dist_m": 2.0,
                       "dwell_h": 0, "visits": 0, "flaps": 0}],
            "zone_rings": [{"name": zone, "ring": [[0, 0], [25, 0], [25, 25]]}],
            "receivers": [{"name": "r", "x": 5, "y": 5, "offline": False}],
            "picks": [], "bounces": []}


TWO_FLOORS = dict(EMPTY, floors=[_floor("Home", "Kitchen"), _floor("Garage", "Bench")])


def test_toggling_the_map_options_leaves_the_status_alone(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        el("plShowZones").listeners.change();
        const before = el("plStatus").textContent;
        let release;
        const slow = new Promise(r => { release = r; });
        respond = () => slow.then(() => new Response(JSON.stringify(REPORT), {status: 200}));
        const run = plRun();
        el("plShowZones").listeners.change();
        await new Promise(r => setTimeout(r, 10));
        const during = el("plStatus").textContent;
        release(); await run;
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({before, during, after: el("plStatus").textContent}));
    """)
    assert out["before"] == ""                  # nothing analyzed yet: no claim
    assert out["during"].startswith("Analyzing")
    assert out["after"].startswith("No receiver calibration yet")


def test_a_failed_rerun_still_draws_the_floor_that_was_picked(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        mapSelector.options = [{value: "Home.png"}, {value: "Garage.png"}];
        await plRun();
        await new Promise(r => setTimeout(r, 10));
        const home = el("plZones").innerHTML;
        let release;
        imgGates["blob:Garage.png"] = new Promise(r => { release = r; });
        el("plFloor").value = "Garage";
        el("plFloor").listeners.change();          // waits for Garage's image
        respond = () => new Response("x", {status: 500});
        await plRun();                             // ...while a re-run fails
        release();
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({home, garage: el("plZones").innerHTML,
                                    status: el("plStatus").textContent}));
    """)
    assert "Kitchen" in out["home"]
    assert "Bench" in out["garage"] and "Kitchen" not in out["garage"]
    assert out["status"] == "The analysis failed. See the Home Assistant log."


def test_a_refusal_says_admins_only_and_a_failure_says_so(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        respond = () => new Response('{"error":"no"}', {status: 403, headers: {"X-BPS-Access": "denied"}});
        await plRun();
        const denied = el("plStatus").textContent;
        respond = () => new Response("x", {status: 500});
        await plRun();
        console.log(JSON.stringify({denied, failed: el("plStatus").textContent,
                                    disabled: el("plRun").disabled}));
    """)
    assert out["denied"] == "Only Home Assistant administrators can run the placement analysis."
    assert out["failed"] == "The analysis failed. See the Home Assistant log."
    assert out["disabled"] is False


def test_a_slow_answer_does_not_overwrite_a_newer_one(tmp_path):
    out = _run(tmp_path, EMPTY, r"""
        let release;
        const slow = new Promise(r => { release = r; });
        const old = JSON.parse(JSON.stringify(REPORT)); old.model.pairs = 1;
        respond = () => slow.then(() => new Response(JSON.stringify(old), {status: 200}));
        const first = plRun();
        respond = () => new Response(JSON.stringify(REPORT), {status: 200});
        await plRun();
        release(); await first;
        console.log(JSON.stringify({pairs: plData.model.pairs, disabled: el("plRun").disabled}));
    """)
    assert out == {"pairs": 0, "disabled": False}


def test_tracker_names_are_escaped(tmp_path):
    report = dict(EMPTY, trackers=[
        {"entity": '<img src=x onerror=alert(1)>"', "hours": 1, "height": 1, "used": True,
         "twin_of": None}])
    out = _run(tmp_path, report, r"""
        await plRun();
        console.log(JSON.stringify({html: el("plTrackers").innerHTML}));
    """)
    assert "<img" not in out["html"] and "&lt;img" in out["html"]
    assert 'data-pl-tracker="&lt;img src=x onerror=alert(1)&gt;&quot;"' in out["html"]


def test_the_heat_map_fetches_the_floor_plan_with_the_login(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        mapSelector.options = [{value: "Home.png"}, {value: "Garage.png"}];
        await plRun();
        await new Promise(r => setTimeout(r, 10));
        el("plFloor").value = "Garage";
        el("plFloor").listeners.change();
        await new Promise(r => setTimeout(r, 10));
        el("plFloor").value = "Home";
        el("plFloor").listeners.change();       // drawn from the cache
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({fetched: imageFetches, revoked, requests,
                                    zones: el("plZones").innerHTML}));
    """)
    # By file name through fetchFloorImage, once per floor, and each blob: URL
    # is freed once its picture has loaded.
    assert out["fetched"] == ["Home.png", "Garage.png"]
    assert out["revoked"] == ["blob:Home.png", "blob:Garage.png"]
    assert not any("bps_maps" in u or "/api/bps/map/" in u for u in out["requests"])
    assert "Kitchen" in out["zones"]


def test_a_floor_plan_that_cannot_be_fetched_still_draws_the_floor(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        mapSelector.options = [{value: "Home.png"}, {value: "Garage.png"}];
        failImages.add("Home.png");
        await plRun();
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({fetched: imageFetches, revoked, zones: el("plZones").innerHTML}));
    """)
    assert out["fetched"] == ["Home.png"]
    assert out["revoked"] == []
    assert "Kitchen" in out["zones"]


def test_a_floor_plan_that_will_not_decode_is_freed_and_the_floor_still_draws(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        mapSelector.options = [{value: "Home.png"}, {value: "Garage.png"}];
        brokenImages.add("blob:Home.png");
        await plRun();
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({revoked, zones: el("plZones").innerHTML}));
    """)
    assert out["revoked"] == ["blob:Home.png"]
    assert "Kitchen" in out["zones"]


def test_a_floor_without_a_picture_fetches_nothing(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        mapSelector.options = [{value: "Garage.png"}];   // Home has no picture
        await plRun();
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({fetched: imageFetches, zones: el("plZones").innerHTML}));
    """)
    assert out["fetched"] == []
    assert "Kitchen" in out["zones"]


def test_no_panel_code_points_at_the_old_public_folder():
    # Floor plans left www/bps_maps in 2.2.4; /local/bps_maps serves nothing now.
    assert "/local/bps_maps" not in SCRIPT


def test_a_robots_tag_is_marked_and_a_tick_counts_it(tmp_path):
    trackers = [{"entity": "phone", "hours": 3, "height": 1.2, "used": True, "twin_of": None, "robot": False},
                {"entity": "ro_tag", "hours": 9, "height": 0.1, "used": False, "twin_of": None, "robot": True}]
    out = _run(tmp_path, dict(EMPTY, trackers=trackers), r"""
        const key = "bpsPlacementTrackers";
        await plRun();
        const html = el("plTrackers").innerHTML;
        const tick = (ent, checked) => el("plTrackers").listeners.change(
            {target: {matches: () => true, checked, dataset: {plTracker: ent}}});
        const saved = [];
        tick("ro_tag", true); saved.push(JSON.parse(store[key]));
        await new Promise(r => setTimeout(r, 80));
        tick("ro_tag", false); saved.push(JSON.parse(store[key]));
        console.log(JSON.stringify({html, saved, requests}));
    """)
    # (node prints UTF-8 and the harness reads the locale's codec, so the
    # labels are checked without their middle dots)
    labels = {lab.split('data-pl-tracker="')[1].split('"')[0]: lab
              for lab in out["html"].split("<label")[1:]}
    assert labels["ro_tag"].endswith("robot's tag</span></label>")
    assert "robot's tag" not in labels["phone"] and "checked" in labels["phone"]
    assert "checked" not in labels["ro_tag"]
    # Like a twin: ticked is remembered in "on", unticked is its default.
    assert out["saved"] == [{"off": [], "on": ["ro_tag"]}, {"off": [], "on": []}]
    assert out["requests"][1] == "/api/bps/placement?include=ro_tag"


def test_overlapping_renders_share_one_download(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        mapSelector.options = [{value: "Home.png"}, {value: "Garage.png"}];
        let release;
        imgGates["blob:Home.png"] = new Promise(r => { release = r; });
        await plRun();                          // its render waits for the picture
        el("plShowZones").listeners.change();   // two more renders meanwhile
        el("plShowPicks").listeners.change();
        await new Promise(r => setTimeout(r, 10));
        release();
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({fetched: imageFetches, revoked, zones: el("plZones").innerHTML}));
    """)
    assert out["fetched"] == ["Home.png"]
    assert out["revoked"] == ["blob:Home.png"]
    assert "Kitchen" in out["zones"]


def test_a_failed_download_is_tried_again_by_the_next_render(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        mapSelector.options = [{value: "Home.png"}, {value: "Garage.png"}];
        failImages.add("Home.png");
        await plRun();
        await new Promise(r => setTimeout(r, 10));
        failImages.delete("Home.png");
        el("plShowZones").listeners.change();
        await new Promise(r => setTimeout(r, 10));
        el("plShowZones").listeners.change();   // now from the cache
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({fetched: imageFetches, revoked}));
    """)
    assert out["fetched"] == ["Home.png", "Home.png"]
    assert out["revoked"] == ["blob:Home.png"]


def test_a_floor_the_robot_calibrated_is_not_called_uncalibrated(tmp_path):
    out = _run(tmp_path, TWO_FLOORS, r"""
        calibInUseSource = {home: "robot"};     // floor names match loosely
        await plRun();
        await new Promise(r => setTimeout(r, 10));
        const home = el("plStatus").textContent;
        el("plFloor").value = "Garage";
        el("plFloor").listeners.change();
        await new Promise(r => setTimeout(r, 10));
        const garage = el("plStatus").textContent;
        console.log(JSON.stringify({home, garage}));
    """)
    assert out["home"].startswith("The corrections in use on this floor came from the robot survey")
    assert "No receiver calibration yet" not in out["home"]
    assert out["garage"].startswith("No receiver calibration yet")


def test_a_few_pairs_say_so_rather_than_blame_the_robot(tmp_path):
    # A joint solve (auto calibration on, the robot's stops added) on a house
    # with few receivers: pairs exist, too few for the noise fit.
    report = dict(TWO_FLOORS, model={"a": 0.6, "b": 0, "pairs": 5, "calibrated": False})
    out = _run(tmp_path, report, r"""
        calibInUseSource = {Home: "robot"};
        await plRun();
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({status: el("plStatus").textContent}));
    """)
    assert out["status"].startswith("The calibration has 5 receiver pairs, too few to fit a noise model")
    assert "robot survey" not in out["status"]


def test_pairs_from_auto_calibration_still_win_over_the_robot_note(tmp_path):
    report = dict(TWO_FLOORS, model={"a": 0.6, "b": 0, "pairs": 12, "calibrated": True})
    out = _run(tmp_path, report, r"""
        calibInUseSource = {Home: "robot"};
        await plRun();
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({status: el("plStatus").textContent}));
    """)
    assert out["status"].startswith("Noise model fitted on 12 receiver pairs")
