"""The panel and the map card load floor plans with the login (2.2.4).

Floor images moved from the public /local/bps_maps to the authenticated
/api/bps/map/<file>. An <img> can't send a Bearer token, so both clients fetch
the file and draw it from a blob: URL. These run the real code under node:
slices of the panel's script.js, and the whole card file with the DOM stubbed.
Skipped when node is not installed.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import bps

FRONTEND = Path(bps.__file__).parent / "frontend"
SCRIPT = (FRONTEND / "script.js").read_text(encoding="utf-8")
CARD = (FRONTEND / "bps-map-card.js").read_text(encoding="utf-8")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _between(start_marker, end_fn):
    start = SCRIPT.index(start_marker)
    m = re.search(r"\n( *)(?:async )?function %s\(.*?\n\1\}\n" % end_fn, SCRIPT, re.S)
    assert m and m.end() > start, end_fn
    return SCRIPT[start:m.end()]


def _upload_handler():
    start = SCRIPT.index("    upload.addEventListener('change', event => {")
    end = SCRIPT.index("\n    });\n", start) + len("\n    });\n")
    return SCRIPT[start:end]


def _node(tmp_path, js):
    f = tmp_path / "h.js"
    f.write_text(js, encoding="utf-8")
    p = subprocess.run([NODE, str(f)], capture_output=True, text=True, timeout=60)
    lines = p.stdout.strip().splitlines()
    assert lines, p.stderr
    out = json.loads(lines[-1])
    assert "error" not in out, (out, p.stderr)
    return out


# --------------------------------------------------------------------------- #
# Panel (script.js)
# --------------------------------------------------------------------------- #
PANEL_PRELUDE = r"""
console.error = () => {};
let created = [], revoked = [];
const realCreate = URL.createObjectURL.bind(URL), realRevoke = URL.revokeObjectURL.bind(URL);
URL.createObjectURL = (b) => { const u = realCreate(b); created.push(u); return u; };
URL.revokeObjectURL = (u) => { revoked.push(u); realRevoke(u); };
// Every fetch waits for the test to answer it, so their order can be chosen.
const pending = [];
const sent = [];
async function bpsFetch(url, opts) {
  sent.push(url);
  return new Promise((resolve, reject) => pending.push({ url, resolve, reject }));
}
const png = () => new Response(new Blob(["png"], { type: "image/png" }), { status: 200 });
const tick = () => new Promise((r) => setTimeout(r, 0));
const img = { _src: "<none>", sets: [], set src(v) { this._src = v; this.sets.push(v); }, get src() { return this._src; } };
const canvas = {};
const mapname = { value: "" };
let SelMapName = "", imgfilename = "", new_floor = true, zonePoints = [1];
let selectedVertex = 1, draggingZone = true, editTarget = 1, stoptrackstat = false;
let drawn = 0, setups = [];
const removeListeners = () => {}, buttonreset = () => {}, cancelAdjust = () => {};
const historyAfterFloorChange = () => {};
const drawElements = () => { drawn += 1; };
const removeExtension = (n) => n.replace(/\.[^/.]+$/, "");
// The real one resolves on the image's load OR error event.
async function setupCanvasWithImage(image) {
  setups.push({ src: image.src, revokedBefore: revoked.includes(image.src) });
  await tick();
}
"""


def _panel(tmp_path, body, with_upload=False):
    js = PANEL_PRELUDE
    if with_upload:
        js += r"""
let changeHandler = null, readers = [];
const upload = { addEventListener(type, fn) { if (type === "change") changeHandler = fn; } };
class FileReader {
  constructor() { readers.push(this); }
  readAsDataURL(file) { this.result = "data:image/png;base64," + file.name; }
}
"""
    js += "(async () => { try {\n"
    js += _between("    // Floor images are served only to logged-in users, from", "selectExistingMap")
    if with_upload:
        js += _upload_handler()
    js += body
    js += "\n} catch (e) { console.log(JSON.stringify({ error: String(e && e.stack || e) })); } })();\n"
    return _node(tmp_path, js)


def test_panel_fetches_the_floor_with_the_login_and_draws_a_blob(tmp_path):
    out = _panel(tmp_path, r"""
const p = selectExistingMap("Main floor #2.png");
await tick();
pending[0].resolve(png());
await p;
console.log(JSON.stringify({
  sent, imgIsBlob: img.src.startsWith("blob:"), created: created.length,
  imgIsCreated: img.src === created[0], revokedAfterLoad: revoked.includes(created[0]),
  revokedBeforeLoad: setups[0].revokedBefore,
  name: SelMapName, file: imgfilename, newFloor: new_floor, drawn,
}));
""")
    assert out == {
        "sent": ["/api/bps/map/Main%20floor%20%232.png"],
        "imgIsBlob": True, "created": 1, "imgIsCreated": True,
        "revokedAfterLoad": True, "revokedBeforeLoad": False,
        "name": "Main floor #2", "file": "Main floor #2.png", "newFloor": False, "drawn": 1,
    }


def test_panel_never_puts_the_api_url_in_an_img(tmp_path):
    # A plain <img> on /api/bps/map would go out without the token: a 401
    # that counts towards Home Assistant's IP ban.
    out = _panel(tmp_path, r"""
for (const answer of [png, () => new Response("", { status: 404 }), null]) {
  const p = selectExistingMap("F.png");
  await tick();
  if (answer) pending.shift().resolve(answer()); else pending.shift().reject(new TypeError("offline"));
  await p;
}
console.log(JSON.stringify({ sets: img.sets.map((s) => s.startsWith("blob:") ? "blob" : s) }));
""")
    assert out == {"sets": ["blob", "", ""]}


def test_panel_failed_download_takes_the_error_path(tmp_path):
    out = _panel(tmp_path, r"""
const p = selectExistingMap("Gone.png");
await tick();
pending[0].resolve(new Response("", { status: 404 }));
await p;
console.log(JSON.stringify({ src: img.src, created: created.length, setups: setups.length,
                             name: SelMapName }));
""")
    # An empty src fires the image's error event; setupCanvasWithImage still
    # runs so its onerror reports it (and the promise settles).
    assert out == {"src": "", "created": 0, "setups": 1, "name": "Gone"}


def test_panel_a_slow_floor_never_lands_on_a_newer_pick(tmp_path):
    out = _panel(tmp_path, r"""
const a = selectExistingMap("Attic.png");
await tick();
const b = selectExistingMap("Basement.png");
await tick();
pending[1].resolve(png());        // Basement answers first
await b;
pending[0].resolve(png());        // then the older Attic download lands
await a;
await tick();
console.log(JSON.stringify({
  name: SelMapName, sets: img.sets.length, imgIsBasement: img.src === created[0],
  atticRevoked: revoked.includes(created[1]), setups: setups.length, drawn,
}));
""")
    assert out == {"name": "Basement", "sets": 1, "imgIsBasement": True,
                   "atticRevoked": True, "setups": 1, "drawn": 1}


def test_panel_an_uploaded_image_wins_over_a_floor_still_downloading(tmp_path):
    out = _panel(tmp_path, r"""
const a = selectExistingMap("Attic.png");
await tick();
changeHandler({ target: { files: [{ name: "New floor.png" }] } });
pending[0].resolve(png());        // the Attic download lands after the upload
await a;
readers[0].onload();
await tick();
console.log(JSON.stringify({ name: SelMapName, src: img.src, sets: img.sets.length,
                             atticRevoked: revoked.includes(created[0]), newFloor: new_floor }));
""", with_upload=True)
    assert out == {"name": "New floor", "src": "data:image/png;base64,New floor.png",
                   "sets": 1, "atticRevoked": True, "newFloor": True}


def test_panel_a_floor_picked_after_an_upload_wins_over_its_late_read(tmp_path):
    out = _panel(tmp_path, r"""
changeHandler({ target: { files: [{ name: "New floor.png" }] } });
const b = selectExistingMap("Basement.png");
await tick();
pending[0].resolve(png());
await b;
readers[0].onload();              // the file read finishes after the pick
await tick();
console.log(JSON.stringify({ name: SelMapName, srcIsBlob: img.src.startsWith("blob:"),
                             sets: img.sets.length, newFloor: new_floor }));
""", with_upload=True)
    assert out == {"name": "Basement", "srcIsBlob": True, "sets": 1, "newFloor": False}


# --------------------------------------------------------------------------- #
# Map card (bps-map-card.js)
# --------------------------------------------------------------------------- #
CARD_PRELUDE = r"""
console.error = () => {};
class HTMLElement {}
const customElements = { define() {} };
const window = { customCards: [], setInterval() { return 0; }, clearInterval() {} };
let created = [], revoked = [], images = [], fetches = [];
const realCreate = URL.createObjectURL.bind(URL), realRevoke = URL.revokeObjectURL.bind(URL);
URL.createObjectURL = (b) => { const u = realCreate(b); created.push(u); return u; };
URL.revokeObjectURL = (u) => { revoked.push(u); realRevoke(u); };
let imageFails = false;
globalThis.Image = class {
  set src(v) {
    this._src = v; images.push(this);
    setTimeout(() => {
      if (imageFails) { this.onerror && this.onerror(); return; }
      this.naturalWidth = 400; this.naturalHeight = 300;
      this.revokedAtLoad = revoked.includes(v);
      this.onload && this.onload();
    }, 0);
  }
  get src() { return this._src; }
};
let answer = () => new Response(new Blob(["png"], { type: "image/png" }), { status: 200 });
let onFetch = () => {};
globalThis.fetch = async (url, opts) => {
  fetches.push({ url, auth: opts && opts.headers && opts.headers.Authorization });
  onFetch();
  return answer(url);
};
"""


def _card(tmp_path, body):
    js = CARD_PRELUDE + CARD + r"""
function makeCard(config) {
  const c = Object.create(BpsMapCard.prototype);
  c._config = Object.assign({ floor: "Main", entities: ["sensor.x"], image: "", map_file: "" }, config);
  c._runGeneration = 1;
  c._hass = { auth: { accessToken: "tok", expired: false } };
  c._baseImage = null;
  return c;
}
(async () => { try {
""" + body + r"""
} catch (e) { console.log(JSON.stringify({ error: String(e && e.stack || e) })); } })();
"""
    return _node(tmp_path, js)


def test_card_maps_old_public_urls_and_names_to_the_api(tmp_path):
    out = _card(tmp_path, r"""
const cases = [
  ["image", "/local/bps_maps/Main%20floor.png"],
  ["image", "/local/bps_maps/Main floor.png?v=3#x"],
  ["image", "http://homeassistant.local:8123/local/bps_maps/Up.webp"],
  ["image", "https://example.org/api/bps/map/Up.webp"],
  ["image", "/api/bps/map/A%20b.png"],
  ["image", "https://example.org/plan.png"],
  ["image", "/local/other/plan.png"],
  ["image", "/local/bps_maps/"],
  ["image", "/local/bps_maps/sub/x.png"],
  ["image", "data:image/png;base64,AAAA"],
  ["image", "file:///local/bps_maps/x.png"],
  ["map_file", "first floor.png"],
  ["map_file", "first%20floor.png"],
  ["map_file", "100%.png"],
  ["map_file", "a/../b.png"],
];
const out = {};
for (const [key, value] of cases) out[key + " " + value] = await makeCard({ [key]: value })._resolveMapUrl("Main");
console.log(JSON.stringify({ out, fetches: fetches.length }));
""")
    assert out["fetches"] == 0       # an explicit image / map_file needs no listing
    assert out["out"] == {
        "image /local/bps_maps/Main%20floor.png": "/api/bps/map/Main%20floor.png",
        "image /local/bps_maps/Main floor.png?v=3#x": "/api/bps/map/Main%20floor.png",
        "image http://homeassistant.local:8123/local/bps_maps/Up.webp": "/api/bps/map/Up.webp",
        "image https://example.org/api/bps/map/Up.webp": "/api/bps/map/Up.webp",
        "image /api/bps/map/A%20b.png": "/api/bps/map/A%20b.png",
        "image https://example.org/plan.png": "https://example.org/plan.png",
        "image /local/other/plan.png": "/local/other/plan.png",
        "image /local/bps_maps/": "/local/bps_maps/",
        "image /local/bps_maps/sub/x.png": "/local/bps_maps/sub/x.png",
        "image data:image/png;base64,AAAA": "data:image/png;base64,AAAA",
        "image file:///local/bps_maps/x.png": "file:///local/bps_maps/x.png",
        "map_file first floor.png": "/api/bps/map/first%20floor.png",
        "map_file first%20floor.png": "/api/bps/map/first%20floor.png",
        "map_file 100%.png": "/api/bps/map/100%25.png",
        "map_file a/../b.png": "/api/bps/map/a%2F..%2Fb.png",
    }


def test_card_finds_the_floor_image_by_name_through_the_api(tmp_path):
    out = _card(tmp_path, r"""
answer = () => new Response(JSON.stringify(["Attic.png", "main floor.jpg"]), { status: 200 });
const url = await makeCard({})._resolveMapUrl("Main Floor");
console.log(JSON.stringify({ url, fetches }));
""")
    assert out == {"url": "/api/bps/map/main%20floor.jpg",
                   "fetches": [{"url": "/api/bps/maps", "auth": "Bearer tok"}]}


def test_card_loads_an_api_image_with_the_login_as_a_blob(tmp_path):
    out = _card(tmp_path, r"""
const c = makeCard({});
await c._loadFloorImage("/api/bps/map/Main.png", 1);
console.log(JSON.stringify({
  fetches, images: images.map((i) => i._src.startsWith("blob:") ? "blob" : i._src),
  base: c._baseImage === images[0], w: c._imgNaturalW,
  revokedAfter: revoked.includes(created[0]), revokedAtLoad: images[0].revokedAtLoad,
}));
""")
    assert out == {
        "fetches": [{"url": "/api/bps/map/Main.png", "auth": "Bearer tok"}],
        "images": ["blob"], "base": True, "w": 400,
        "revokedAfter": True, "revokedAtLoad": False,
    }


def test_card_loads_any_other_image_directly(tmp_path):
    out = _card(tmp_path, r"""
const c = makeCard({});
await c._loadFloorImage("https://example.org/plan.png", 1);
console.log(JSON.stringify({ fetches: fetches.length, src: images[0]._src, base: c._baseImage === images[0] }));
""")
    assert out == {"fetches": 0, "src": "https://example.org/plan.png", "base": True}


def test_card_reports_a_refused_image_and_draws_nothing(tmp_path):
    out = _card(tmp_path, r"""
answer = () => new Response("", { status: 404 });
const c = makeCard({});
let msg = null;
try { await c._loadFloorImage("/api/bps/map/Gone.png", 1); } catch (e) { msg = e.message; }
console.log(JSON.stringify({ msg, images: images.length, created: created.length, base: c._baseImage }));
""")
    assert out == {"msg": "Could not load floor image (404): /api/bps/map/Gone.png",
                   "images": 0, "created": 0, "base": None}


def test_card_without_a_login_sends_nothing(tmp_path):
    out = _card(tmp_path, r"""
const c = makeCard({});
c._hass = { auth: null };
let msg = null;
try { await c._loadFloorImage("/api/bps/map/Main.png", 1); } catch (e) { msg = e.message; }
console.log(JSON.stringify({ msg, fetches: fetches.length, images: images.length }));
""")
    assert out == {"msg": "BPS auth not ready (no token / backing off)", "fetches": 0, "images": 0}


def test_card_drops_an_image_from_an_older_configuration(tmp_path):
    out = _card(tmp_path, r"""
const c = makeCard({});
onFetch = () => { c._runGeneration += 1; };   // reconfigured while downloading
await c._loadFloorImage("/api/bps/map/Old.png", 1);
console.log(JSON.stringify({ images: images.length, created: created.length, base: c._baseImage }));
""")
    assert out == {"images": 0, "created": 0, "base": None}


def test_card_frees_the_blob_when_the_image_will_not_decode(tmp_path):
    out = _card(tmp_path, r"""
imageFails = true;
const c = makeCard({});
let msg = null;
try { await c._loadFloorImage("/api/bps/map/Broken.png", 1); } catch (e) { msg = e.message; }
console.log(JSON.stringify({ msg, revoked: revoked.length === 1 && revoked[0] === created[0],
                             base: c._baseImage }));
""")
    assert out == {"msg": "Could not load floor image: /api/bps/map/Broken.png",
                   "revoked": True, "base": None}


def test_card_and_editor_name_the_new_folder():
    assert "filename in www/bps_maps" not in CARD
    assert "Map file (optional, filename in config/bps_maps)" in CARD
    assert "No map files found in config/bps_maps." in CARD
    assert "`/local/bps_maps/${" not in CARD and "`/local/bps_maps/${" not in SCRIPT
