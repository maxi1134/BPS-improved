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
    return SCRIPT[start:end]


def _helper(name):
    m = re.search(r"\n    const %s = .*?;\n" % name, SCRIPT, re.S)
    assert m, name
    return m.group(0)


PRELUDE = r"""
const els = {};
function el(id) {
    if (!els[id]) els[id] = {
        id, textContent: "", innerHTML: "", style: {}, disabled: false, value: "",
        checked: true, listeners: {}, options: [],
        addEventListener(type, fn) { this.listeners[type] = fn; },
        getContext() { return null; },
    };
    return els[id];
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
let respond = () => new Response(JSON.stringify(REPORT), { status: 200 });
const BPS_DENIED_HEADER = "X-BPS-Access";
function bpsDenied(res) {
    return !!res && res.status === 403 && res.headers.get(BPS_DENIED_HEADER) === "denied";
}
async function bpsFetch(url) { requests.push(url); return respond(url); }
function removeExtension(f) { return f.replace(/\.[^/.]+$/, ""); }
const mapSelector = { options: [] };
let SelMapName = "";
"""


def _run(tmp_path, report, body):
    js = ("const REPORT = %s;\n" % json.dumps(report) + PRELUDE
          + _helper("sameFloorName") + _helper("escHtml") + _block()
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
        await plRun();
        store.bpsPlacementExclude = "[]"; await plRun();
        store.bpsPlacementExclude = JSON.stringify(["robot", "tag_unfiltered"]); await plRun();
        store.bpsPlacementExclude = "not json"; await plRun();
        store.bpsPlacementExclude = JSON.stringify({a: 1}); await plRun();
        console.log(JSON.stringify({requests, status: el("plStatus").textContent,
                                    disabled: el("plRun").disabled}));
    """)
    assert out["requests"] == [
        "/api/bps/placement",                       # never chosen: the server's default
        "/api/bps/placement?exclude=",              # chosen to count everyone
        "/api/bps/placement?exclude=robot%2Ctag_unfiltered",
        "/api/bps/placement",                       # garbage in storage: the default
        "/api/bps/placement",
    ]
    assert out["status"] == "No floors to analyze yet." and out["disabled"] is False


def test_unticking_a_tracker_saves_the_unticked_ones_and_reruns(tmp_path):
    report = dict(EMPTY, trackers=[
        {"entity": "tag", "hours": 3, "height": 0.1, "used": True, "twin_of": None},
        {"entity": "robot", "hours": 9, "height": 0.1, "used": True, "twin_of": None}])
    out = _run(tmp_path, report, r"""
        await plRun();
        inputs = [{checked: true, dataset: {plTracker: "tag"}},
                  {checked: false, dataset: {plTracker: "robot"}}];
        el("plTrackers").listeners.change({target: {matches: () => true}});
        await new Promise(r => setTimeout(r, 10));
        console.log(JSON.stringify({requests, saved: store.bpsPlacementExclude}));
    """)
    assert out["saved"] == '["robot"]'
    assert out["requests"][-1] == "/api/bps/placement?exclude=robot"


def test_a_refusal_says_admins_only_and_a_failure_says_so(tmp_path):
    out = _run(tmp_path, EMPTY, r"""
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
