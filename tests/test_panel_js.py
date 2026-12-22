"""Run the panel's own refusal handling under node, instead of grepping it.

Slices of the real script.js (the auth block through bpsFetch, the view-only
notice, the ref-power trim) run with fetch, window and the DOM stubbed. Skipped
when node is not installed.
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


def _fn(name):
    m = re.search(r"\n( *)(?:async )?function %s\(.*?\n\1\}\n" % name, SCRIPT, re.S)
    assert m, name
    return m.group(0)


def _between(start_marker, end_fn):
    start = SCRIPT.index(start_marker)
    m = re.search(r"\n( *)(?:async )?function %s\(.*?\n\1\}\n" % end_fn, SCRIPT, re.S)
    assert m and m.end() > start, end_fn
    return SCRIPT[start:m.end()]


def _auth_block():
    return _between("    let bpsAuthToken = null;", "bpsFetch")


def _node(tmp_path, js):
    f = tmp_path / "h.js"
    f.write_text(js, encoding="utf-8")
    p = subprocess.run([NODE, str(f)], capture_output=True, text=True, timeout=60)
    lines = p.stdout.strip().splitlines()
    assert lines, p.stderr
    out = json.loads(lines[-1])
    assert "error" not in out, (out, p.stderr)
    return out


PRELUDE = r"""
globalThis.setTimeout = (fn) => { Promise.resolve().then(fn); return 0; };
let now = 1_000_000; Date.now = () => now;
const window = { addEventListener() {}, parent: null, location: { origin: "http://x" } };
const marked = () => new Response('{"error":"no"}', { status: 403, headers: { "X-BPS-Access": "denied" } });
const plain403 = () => new Response("", { status: 403 });
const ok = () => new Response("{}", { status: 200 });
"""


def test_a_refusal_is_not_a_dead_login(tmp_path):
    js = PRELUDE + r"""
let queue = []; let sent = 0;
globalThis.fetch = async () => { sent += 1; return queue.shift(); };
(async () => {
  __AUTH__
  bpsAuthToken = "tok"; _settleToken();
  const out = {};
  out.denied_marked = bpsDenied(marked());
  out.denied_plain403 = bpsDenied(plain403());
  out.denied_401_marked = bpsDenied(new Response("", { status: 401, headers: { "X-BPS-Access": "denied" } }));
  out.denied_200_marked = bpsDenied(new Response("", { status: 200, headers: { "X-BPS-Access": "denied" } }));
  out.denied_other_value = bpsDenied(new Response("", { status: 403, headers: { "X-BPS-Access": "nope" } }));
  // Seven refusals in a row: every one still reaches the server.
  for (let i = 0; i < 7; i++) { queue.push(marked()); await bpsFetch("/w"); now += 1; }
  out.sent_after_7_marked = sent;
  out.fails_after_marked = _authFails;
  // A real dead login (unmarked 403s) still backs off and then stops sending.
  sent = 0;
  for (let i = 0; i < 5; i++) { queue.push(plain403()); await bpsFetch("/w"); now += 400000; }
  queue.push(ok());
  out.stuck_status = (await bpsFetch("/w")).status;
  out.sent_unmarked = sent;
  // A refusal after real failures proves the token works: failure state clears.
  queue = []; bpsAuthToken = "tok2"; _authFails = 0; _authBackoff = 0; _authFailUntil = 0; _authDeadToken = null;
  for (let i = 0; i < 4; i++) { queue.push(plain403()); await bpsFetch("/w"); now += 400000; }
  queue.push(marked()); await bpsFetch("/w");
  out.fails_after_mixed = _authFails;
  out.backoff_after_mixed = _authBackoff;
  console.log(JSON.stringify(out));
})().catch((e) => { console.log(JSON.stringify({ error: String(e && e.stack || e) })); });
""".replace("__AUTH__", _auth_block())
    assert _node(tmp_path, js) == {
        "denied_marked": True,
        "denied_plain403": False,
        "denied_401_marked": False,
        "denied_200_marked": False,
        "denied_other_value": False,
        "sent_after_7_marked": 7,
        "fails_after_marked": 0,
        "stuck_status": 503,
        "sent_unmarked": 5,
        "fails_after_mixed": 0,
        "backoff_after_mixed": 0,
    }


def test_view_only_notice(tmp_path):
    js = PRELUDE + r"""
const BPS_DENIED_TEXT = "Only Home Assistant administrators can change BPS.";
const nodes = {}; let inserts = 0;
function adopt(el) { inserts += 1; nodes[el.id] = el; el.remove = () => { delete nodes[el.id]; }; }
const tabs = { parentNode: { insertBefore(el, ref) { adopt(el); } }, nextSibling: null };
const document = {
  getElementById: (id) => nodes[id] || null,
  createElement: () => ({ attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } }),
  querySelector: (sel) => sel === ".bps-tabs" ? tabs : null,
  body: { prepend(el) { adopt(el); } },
};
__VIEWONLY__
const out = {};
bpsShowViewOnly(true);
const el = document.getElementById("bpsViewOnly");
out.on = !!el; out.cls = el && el.className; out.role = el && el.attrs.role; out.text = el && el.textContent;
bpsShowViewOnly(true);
out.inserts_after_two = inserts;
bpsShowViewOnly(false);
out.off = document.getElementById("bpsViewOnly") === null;
bpsShowViewOnly(false);
out.off_twice_ok = true;
console.log(JSON.stringify(out));
""".replace("__VIEWONLY__", _fn("bpsShowViewOnly"))
    assert _node(tmp_path, js) == {
        "on": True,
        "cls": "bps-viewonly",
        "role": "status",
        "text": "View only. Only Home Assistant administrators can change BPS."
                " You can still look at the map, the history and the diagnostics.",
        "inserts_after_two": 1,
        "off": True,
        "off_twice_ok": True,
    }


TRIM_HARNESS = PRELUDE + r"""
// Each request waits until the test releases it, so steps can pile up.
let pending = []; let replies = [];
globalThis.fetch = (url, opts) => new Promise((res) => pending.push({ body: JSON.parse(opts.body), res }));
async function settle() {
  for (let i = 0; i < 200; i++) {
    await new Promise((r) => Promise.resolve().then(r));
    if (pending.length) { const p = pending.shift(); p.res(replies.shift()()); }
  }
}
(async () => {
  __AUTH__
  const REF_TRIM_MAX_DB = 20, REF_TRIM_PATH_LOSS = 2.0;
  let finalcords = { floor: [] };
  let activeDevice = "dev";
  const trackerRefTrimInput = { value: "" };
  const refTrimHint = { textContent: "" };
  const toasts = [];
  function bpsToast(m) { toasts.push(m); }
  __TRIM__
  bpsAuthToken = "tok"; _settleToken();
  const out = {};
  async function scenario(name, start, steps, answers) {
    if (start) finalcords.tracker_ref_offsets = { dev: start }; else delete finalcords.tracker_ref_offsets;
    syncRefTrimUI("dev");
    toasts.length = 0; replies = answers.map((a) => a === "ok" ? ok : a === "denied" ? marked : plain403);
    for (const d of steps) stepRefTrim(d);
    await settle();
    out[name] = { trim: trackerRefTrimFor("dev"), input: trackerRefTrimInput.value, toasts: [...toasts] };
  }
  await scenario("two_refused", 0, [1, 1], ["denied", "denied"]);
  await scenario("three_refused_from_2", 2, [1, 1, 1], ["denied", "denied", "denied"]);
  await scenario("ok_then_refused", 0, [1, 1], ["ok", "denied"]);
  await scenario("both_ok", 0, [1, 1], ["ok", "ok"]);
  await scenario("one_failed", 0, [-1], ["plain"]);
  console.log(JSON.stringify(out));
})().catch((e) => { console.log(JSON.stringify({ error: String(e && e.stack || e) })); });
"""


def test_refused_trim_steps_roll_back_to_what_the_server_holds(tmp_path):
    trim = _between("    function ensureTrackerRefOffsetsStore()", "stepRefTrim")
    js = TRIM_HARNESS.replace("__AUTH__", _auth_block()).replace("__TRIM__", trim)
    denied = "Only Home Assistant administrators can change BPS."
    assert _node(tmp_path, js) == {
        # Two quick steps, both refused: back to 0, not to the first step's +1.
        "two_refused": {"trim": 0, "input": "", "toasts": [denied]},
        "three_refused_from_2": {"trim": 2, "input": "2", "toasts": [denied]},
        # The first step was stored, the second refused: the server holds +1.
        "ok_then_refused": {"trim": 1, "input": "1", "toasts": [denied]},
        "both_ok": {"trim": 2, "input": "2", "toasts": []},
        "one_failed": {"trim": 0, "input": "", "toasts": ["Could not apply the ref power trim."]},
    }
