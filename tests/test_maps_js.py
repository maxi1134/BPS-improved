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
def _fn(name):
    m = re.search(r"\n( *)(?:async )?function %s\(.*?\n\1\}\n" % name, SCRIPT, re.S)
    assert m, name
    return m.group(0)


def _listener(start_marker):
    start = SCRIPT.index(start_marker)
    end = SCRIPT.index("\n    });\n", start) + len("\n    });\n")
    return SCRIPT[start:end]


def _floor_state():
    # The panel declares these at the top of its closure, next to img.
    m = re.search(r"\n    let floorImageSeq = 0;\n    let floorObjectUrl = null;\n.*?"
                  r"\n    let floorImageLoadedSeq = -1;\n", SCRIPT, re.S)
    assert m, "floor image state declarations"
    return m.group(0)


def _save_state():
    m = re.search(r"\n    let saveInFlight = false;\n", SCRIPT)
    assert m, "save state declaration"
    return m.group(0)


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
  return new Promise((resolve, reject) => pending.push({ url, opts, resolve, reject }));
}
const png = () => new Response(new Blob(["png"], { type: "image/png" }), { status: 200 });
const tick = () => new Promise((r) => setTimeout(r, 0));
// Like a browser's <img>: setting src starts a load that ends in ONE load or
// error event, sent to whichever handler is set when it ends. Setting src
// again first aborts the earlier load, which then sends no event at all. An
// empty src, or a blob: URL already revoked, ends in error.
let autoLoad = true;
const img = {
  sets: [], _src: "<none>", _load: null, onload: null, onerror: null, naturalWidth: 0,
  set src(v) {
    this._src = v; this.sets.push(v);
    const end = () => {
      if (this._load !== end) return;            // aborted by a newer src
      this._load = null;
      this.revokedAtLoad = revoked.includes(v);
      if (!v || this.revokedAtLoad) { this.naturalWidth = 0; this.onerror && this.onerror(); return; }
      this.naturalWidth = this.width = 400; this.height = 300;
      this.onload && this.onload();
    };
    this._load = end;
    if (autoLoad) setTimeout(end, 0);
  },
  get src() { return this._src; },
  finishLoad() { if (this._load) this._load(); },
};
const canvas = { getContext: () => ({}) };
const messdiv = { innerHTML: "" };
const button = () => ({ className: "", innerHTML: "", disabled: false, removed: 0, setAttribute() {},
                        remove() { this.removed += 1; }, addEventListener() {} });
const drawAreaButton = button(), drawSubZoneButton = button(), addDeviceButton = button();
const SetScaleButton = button(), adjustZonesButton = button(), adjustSubZonesButton = button();
const saveButton = button(), deleteButton = button();
let clearHandler = null;
const clearCanvasButton = Object.assign(button(), { addEventListener(t, fn) { clearHandler = fn; } });
const mapbuttondiv = { appended: 0, appendChild() { this.appended += 1; } };
const mapname = { value: "" };
const mapSelector = { selectedIndex: 3, remove(i) { this.options.splice(i, 1); } };
const view = { zoom: 2, x: 1, y: 1 };
const ctx = { setTransform() {}, clearRect() {} };
const document = { getElementById: () => null };
let SelMapName = "", imgfilename = "", new_floor = true, zonePoints = [1];
let selectedVertex = 1, draggingZone = true, editTarget = 1, stoptrackstat = false;
let drawn = 0, sized = 0;
const removeListeners = () => {}, buttonreset = () => {}, cancelAdjust = () => {};
// Floor edit (issue #134): no new picture is on show in these tests.
const cancelFloorPicture = () => {}, floorEditUpdate = () => {};
let floorRenaming = false, floorPicturePreview = null, floorPictureSaving = false;
const historyAfterFloorChange = () => {}, renderEntityTree = () => {};
const checkCanvasImage = () => true;
const drawElements = () => { drawn += 1; };
const setupImageSize = () => { sized += 1; };
const removeExtension = (n) => n.replace(/\.[^/.]+$/, "");
// Like a file <input>: clearing its value drops the chosen file.
let changeHandler = null;
const upload = {
  files: [], _value: "x",
  set value(v) { this._value = v; if (v === "") this.files = []; },
  get value() { return this._value; },
  addEventListener(type, fn) { if (type === "change") changeHandler = fn; },
};
"""

# The floors both Delete Floor and the real savedata work on.
FLOOR_DATA = r"""
let removefile = false;
const finalcords = { floor: [{ name: "Attic" }, { name: "Basement" }] };
const sameFloorName = (a, b) => String(a).toLowerCase() === String(b).toLowerCase();
mapSelector.options = [{ value: "Attic.png" }, { value: "Basement.png" }];
let toasts = [], cleared = 0;
const bpsToast = (t) => { toasts.push(t); }, getSavedMaps = async () => {};   // async, as the panel's
ctx.clearRect = () => { cleared += 1; };
"""

# The real savedata and Save Floor Plan handler. Every save_text request
# waits in `pending` like a download; saves() lists them and form() reads
# what one sent.
SAVE_STUBS = r"""
let saveHandler = null;
saveButton.addEventListener = (t, fn) => { saveHandler = fn; };
let myScaleVal = 1, tmpfinalcords = null, scannerLinkingLoading = false;
const bpsDenied = () => false, BPS_DENIED_TEXT = "denied";
const pollCalibration = () => {}, loadScannerLinking = () => {};
const ok = () => new Response("{}", { status: 200 });
const saves = () => pending.filter((p) => p.url === "/api/bps/save_text");
const form = (p) => {
  const f = p.opts.body.get("file");
  return { newFloor: p.opts.body.get("new_floor"), remove: p.opts.body.get("remove"),
           file: f ? f.name : null,
           floors: JSON.parse(p.opts.body.get("coordinates")).floor.map((x) => x.name) };
};
const pick = (file) => { upload.files = [new File(["png"], file, { type: "image/png" })];
                         changeHandler({ target: upload }); };
"""


def _panel(tmp_path, body, with_upload=False, with_clear=False, with_delete=False,
           with_save=False):
    js = PANEL_PRELUDE
    if with_upload:
        js += r"""
let readers = [];
class FileReader {
  constructor() { readers.push(this); }
  readAsDataURL(file) { this.result = "data:image/png;base64," + file.name; }
}
"""
    if with_delete or with_save:
        js += FLOOR_DATA
    if with_delete and not with_save:
        js += r"""
let saved = [], holdSave = null;
const savedata = async () => {
  saved.push({ file: imgfilename, remove: removefile });
  if (holdSave) await holdSave;
  return true;
};
"""
    if with_save:
        js += SAVE_STUBS
    if with_delete:
        js += r"""
let deleteHandler = null, confirmGate = null;
deleteButton.addEventListener = (t, fn) => { deleteHandler = fn; };
const bpsConfirm = async () => { if (confirmGate) await confirmGate; return true; };
"""
    js += "(async () => { try {\n"
    js += _floor_state()
    js += _save_state()
    js += _between("    // Floor images are served only to logged-in users, from", "selectExistingMap")
    js += _fn("setupCanvasWithImage")
    js += _fn("mapReady")
    if with_upload:
        js += _listener("    upload.addEventListener('change', event => {")
    if with_clear:
        js += _listener("    clearCanvasButton.addEventListener('click', () => {")
    if with_delete:
        js += _listener('    deleteButton.addEventListener("click", async function () {')
    if with_save:
        js += _fn("savedata")
        js += _listener("    saveButton.addEventListener('click', async () => {")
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
  revokedAtLoad: img.revokedAtLoad, sized, buttons: mapbuttondiv.appended,
  name: SelMapName, file: imgfilename, newFloor: new_floor, drawn,
}));
""")
    assert out == {
        "sent": ["/api/bps/map/Main%20floor%20%232.png"],
        "imgIsBlob": True, "created": 1, "imgIsCreated": True,
        "revokedAfterLoad": True, "revokedAtLoad": False, "sized": 1, "buttons": 7,
        "name": "Main floor #2", "file": "Main floor #2.png", "newFloor": False, "drawn": 1,
    }


def test_the_map_waits_for_the_picked_floors_own_picture(tmp_path):
    # The floor switches at once, but img keeps the last floor's picture until
    # the new one is in: a click in that gap (a robot survey pin) would land
    # on the wrong picture, so the map isn't ready until then.
    out = _panel(tmp_path, r"""
const states = [];
const p1 = selectExistingMap("Attic.png"); await tick();
states.push(mapReady());                       // nothing loaded yet
pending[0].resolve(png()); await p1;
states.push(mapReady());                       // Attic is in
const p2 = selectExistingMap("Basement.png"); await tick();
states.push([mapReady(), SelMapName, img.naturalWidth > 0]);   // Attic still shown
pending[1].resolve(png()); await p2;
states.push(mapReady());                       // Basement is in
const reading = changeHandler({ target: { files: [{ name: "Cellar.png" }] } });
states.push([mapReady(), SelMapName]);         // an upload still being read
readers[0].onload(); await tick(); await tick();
states.push(mapReady());                       // the upload is in
// A pick lands while the previous picture is still decoding: that picture
// arrives late, and must not make the new floor look ready.
autoLoad = false;
const p4 = selectExistingMap("Attic.png"); await tick();
pending[2].resolve(png()); await tick(); await tick();   // Attic decoding
const p5 = selectExistingMap("Basement.png"); await tick();
img.finishLoad(); await p4;                    // Attic's late load
states.push([mapReady(), SelMapName]);
pending[3].resolve(png()); await tick(); await tick();
img.finishLoad(); await p5;
states.push(mapReady());                       // Basement's own picture
clearHandler();
states.push(mapReady());                       // cleared
console.log(JSON.stringify({ states }));
""", with_upload=True, with_clear=True)
    assert out["states"] == [False, True, [False, "Basement", True], True,
                             [False, "Cellar"], True, [False, "Basement"], True, False]


def test_panel_switches_floor_at_once_not_when_the_picture_arrives(tmp_path):
    # Delete Floor and calibration Reset read the selected floor before and
    # after a confirm dialog: a download finishing in between must not change
    # which floor that is.
    out = _panel(tmp_path, r"""
SelMapName = "Basement"; imgfilename = "Basement.png"; mapname.value = "Basement";
new_floor = true;                  // an unsaved upload is pending
const p = selectExistingMap("Attic.png");
const during = { name: SelMapName, file: imgfilename, field: mapname.value, newFloor: new_floor };
await tick();
pending[0].resolve(png());
await p;
console.log(JSON.stringify({ during, after: { name: SelMapName, file: imgfilename, newFloor: new_floor } }));
""")
    # new_floor drops with the switch: a Save during the download would
    # otherwise upload the pending image under Attic's name, over Attic's map.
    assert out == {"during": {"name": "Attic", "file": "Attic.png", "field": "Attic", "newFloor": False},
                   "after": {"name": "Attic", "file": "Attic.png", "newFloor": False}}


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
console.log(JSON.stringify({ src: img.src, created: created.length, sized,
                             told: messdiv.innerHTML.includes("Could not load the floor image"),
                             name: SelMapName, drawn }));
""")
    # An empty src fires the image's error event, so the real onerror reports
    # it and the promise settles (the caller carries on).
    assert out == {"src": "", "created": 0, "sized": 0, "told": True, "name": "Gone", "drawn": 1}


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
  atticRevoked: revoked.includes(created[1]), sized, drawn,
}));
""")
    assert out == {"name": "Basement", "sets": 1, "imgIsBasement": True,
                   "atticRevoked": True, "sized": 1, "drawn": 1}


def test_panel_a_picture_replaced_while_loading_is_still_freed(tmp_path):
    # Attic's picture is set but still decoding when Basement's arrives: the
    # browser aborts Attic's load without any event, so Attic's own clean-up
    # never runs. Its blob must be freed anyway.
    out = _panel(tmp_path, r"""
autoLoad = false;
let atticDone = false;
const a = selectExistingMap("Attic.png").then(() => { atticDone = true; });
await tick();
pending[0].resolve(png());
await tick(); await tick();
const atticBlob = img.src;
const b = selectExistingMap("Basement.png");
await tick();
pending[1].resolve(png());
await tick(); await tick();
img.finishLoad();
await b;
await tick();
console.log(JSON.stringify({
  atticSet: atticBlob === created[0], atticDone, name: SelMapName,
  imgIsBasement: img.src === created[1],
  atticFreed: revoked.includes(created[0]), basementFreed: revoked.includes(created[1]),
  everyBlobFreed: created.every((u) => revoked.includes(u)),
}));
""")
    assert out == {"atticSet": True, "atticDone": False, "name": "Basement",
                   "imgIsBasement": True, "atticFreed": True, "basementFreed": True,
                   "everyBlobFreed": True}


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


def test_panel_an_upload_frees_the_blob_it_replaces(tmp_path):
    out = _panel(tmp_path, r"""
autoLoad = false;
const a = selectExistingMap("Attic.png");
await tick();
pending[0].resolve(png());
await tick(); await tick();       // Attic's blob is set and still decoding
changeHandler({ target: { files: [{ name: "New floor.png" }] } });
readers[0].onload();
img.finishLoad();
await tick();
console.log(JSON.stringify({ src: img.src, atticFreed: revoked.includes(created[0]) }));
""", with_upload=True)
    assert out == {"src": "data:image/png;base64,New floor.png", "atticFreed": True}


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


def test_panel_deleting_a_floor_drops_its_download(tmp_path):
    # Attic is picked, then deleted before its picture arrived: the dialog and
    # the delete both act on Attic, and its late picture is not drawn.
    out = _panel(tmp_path, r"""
const a = selectExistingMap("Attic.png");
await tick();
await deleteHandler();
pending[0].resolve(png());
await a;
await tick();
console.log(JSON.stringify({ saved, floors: finalcords.floor.map((f) => f.name),
                             sets: img.sets.length, buttons: mapbuttondiv.appended,
                             freed: revoked.includes(created[0]) }));
""", with_delete=True)
    assert out == {"saved": [{"file": "Attic.png", "remove": True}], "floors": ["Basement"],
                   "sets": 0, "buttons": 0, "freed": True}


def test_panel_a_floor_picked_while_a_delete_saves_still_loads(tmp_path):
    out = _panel(tmp_path, r"""
SelMapName = "Attic"; imgfilename = "Attic.png"; mapname.value = "Attic";
let release; holdSave = new Promise((r) => { release = r; });
const d = deleteHandler();
await tick();                      // the delete's save is on its way
const b = selectExistingMap("Basement.png");
await tick();
release();
await d;
pending[0].resolve(png());
await b;
console.log(JSON.stringify({ toasts, name: SelMapName, field: mapname.value, cleared,
                             shown: img.src === created[0], drawn,
                             floors: finalcords.floor.map((f) => f.name) }));
""", with_delete=True)
    assert out == {"toasts": ["The floor named Attic has been removed!"], "name": "Basement",
                   "field": "Basement", "cleared": 0, "shown": True, "drawn": 1,
                   "floors": ["Basement"]}


def test_panel_clear_canvas_while_the_picture_decodes(tmp_path):
    out = _panel(tmp_path, r"""
autoLoad = false;
const a = selectExistingMap("Attic.png");
await tick();
pending[0].resolve(png());
await tick(); await tick();        // Attic's picture is set and decoding
clearHandler();
img.finishLoad();
await a;
console.log(JSON.stringify({ name: SelMapName, sized, drawn, told: messdiv.innerHTML }));
""", with_clear=True)
    assert out == {"name": "", "sized": 0, "drawn": 0, "told": ""}


def test_panel_no_error_message_for_a_floor_cleared_before_it_failed(tmp_path):
    out = _panel(tmp_path, r"""
autoLoad = false;
const a = selectExistingMap("Gone.png");
await tick();
pending[0].resolve(new Response("", { status: 404 }));
await tick(); await tick();        // the empty src's error event is pending
clearHandler();
img.finishLoad();
await a;
console.log(JSON.stringify({ told: messdiv.innerHTML, drawn }));
""", with_clear=True)
    assert out == {"told": "", "drawn": 0}


def test_panel_an_upload_while_the_picture_decodes_keeps_its_new_floor(tmp_path):
    out = _panel(tmp_path, r"""
autoLoad = false;
const a = selectExistingMap("Attic.png");
await tick();
pending[0].resolve(png());
await tick(); await tick();        // Attic's picture is set and decoding
changeHandler({ target: { files: [{ name: "New floor.png" }] } });
img.finishLoad();                  // Attic's decode ends before the file is read
await a;
const afterAttic = { newFloor: new_floor, sized, drawn };
readers[0].onload();
img.finishLoad();
await tick();
console.log(JSON.stringify({ afterAttic, name: SelMapName, newFloor: new_floor,
                             src: img.src, sized }));
""", with_upload=True)
    assert out == {"afterAttic": {"newFloor": True, "sized": 0, "drawn": 0},
                   "name": "New floor", "newFloor": True,
                   "src": "data:image/png;base64,New floor.png", "sized": 1}


def test_panel_an_upload_still_decoding_never_paints_under_a_picked_floor(tmp_path):
    out = _panel(tmp_path, r"""
autoLoad = false;
changeHandler({ target: { files: [{ name: "New plan.png" }] } });
readers[0].onload();              // the upload's picture is set and decoding
const a = selectExistingMap("Attic.png");
img.finishLoad();                  // the upload's decode ends during Attic's download
await tick(); await tick();
const during = { sized, drawn, told: messdiv.innerHTML };
pending[0].resolve(png());
await tick(); await tick();
img.finishLoad();
await a;
console.log(JSON.stringify({ during, name: SelMapName, sized, drawn,
                             shown: img.src === created[0], newFloor: new_floor }));
""", with_upload=True)
    assert out == {"during": {"sized": 0, "drawn": 0, "told": ""}, "name": "Attic",
                   "sized": 1, "drawn": 1, "shown": True, "newFloor": False}


def test_panel_clear_canvas_drops_a_floor_still_downloading(tmp_path):
    out = _panel(tmp_path, r"""
const a = selectExistingMap("Attic.png");
await tick();
clearHandler();
pending[0].resolve(png());        // the cleared floor's download lands afterwards
await a;
await tick();
console.log(JSON.stringify({ name: SelMapName, field: mapname.value, sets: img.sets.length,
                             buttons: mapbuttondiv.appended, drawn,
                             freed: revoked.includes(created[0]) }));
""", with_clear=True)
    assert out == {"name": "", "field": "", "sets": 0, "buttons": 0, "drawn": 0, "freed": True}


# --------------------------------------------------------------------------- #
# Saves racing Delete Floor, uploads and picks (2.2.5)
# --------------------------------------------------------------------------- #
def test_panel_save_during_a_delete_never_removes_the_picked_floor(tmp_path):
    # Delete Floor hands remove=<file> to savedata through removefile. A Save
    # pressed before the delete's save came back used to send that remove
    # again, for whichever floor was picked by then: Basement lost its picture.
    out = _panel(tmp_path, r"""
SelMapName = "Attic"; imgfilename = "Attic.png"; mapname.value = "Attic"; new_floor = false;
const d = deleteHandler();
await tick();                              // the delete's save is on its way
const during = { save: saveButton.disabled, del: deleteButton.disabled };
const b = selectExistingMap("Basement.png");
await tick();
pending.find((p) => p.url === "/api/bps/map/Basement.png").resolve(png());
await b;
const s = saveHandler();                   // an edit on Basement is saved
await tick();
const sentDuring = saves().map(form);
saves().forEach((p) => p.resolve(ok()));
await d; await s;
const after = { save: saveButton.disabled, del: deleteButton.disabled };
const s2 = saveHandler();                  // with the delete back, Save works again
await tick();
const sentAfter = saves().slice(sentDuring.length).map(form);
saves().forEach((p) => p.resolve(ok()));
await s2;
console.log(JSON.stringify({ during, sentDuring, after, sentAfter, toasts, name: SelMapName }));
""", with_delete=True, with_save=True)
    assert out == {
        "during": {"save": True, "del": True},
        "sentDuring": [{"newFloor": "false", "remove": "Attic.png", "file": None,
                        "floors": ["Basement"]}],
        "after": {"save": False, "del": False},
        "sentAfter": [{"newFloor": "false", "remove": None, "file": None, "floors": ["Basement"]}],
        "toasts": ["Still saving. Try again in a moment.",
                   "The floor named Attic has been removed!", "Saved successfully!"],
        "name": "Basement",
    }


def test_panel_delete_confirmed_while_a_save_runs_changes_nothing(tmp_path):
    # Delete is greyed out while a save runs, but Save can still be pressed
    # (keyboard) behind the open Delete dialog. Confirming then must not
    # touch the floors, the pending upload or the file input.
    out = _panel(tmp_path, r"""
mapname.value = "Attic";
pick("Attic.png");                         // a new picture for Attic, not saved yet
readers[0].onload();
await tick();
let confirm; confirmGate = new Promise((r) => { confirm = r; });
const d = deleteHandler();                 // the dialog is open...
await tick();
const s = saveHandler();                   // ...and Save is pressed behind it
await tick();
confirm();
await d;
const state = { floors: finalcords.floor.map((f) => f.name), newFloor: new_floor,
                files: upload.files.length, file: imgfilename, removefile, sent: saves().length };
saves()[0].resolve(new Response("", { status: 500 }));   // that save fails
await s;
const s2 = saveHandler();                  // the retry still carries the picture
await tick();
const retry = saves()[1] ? form(saves()[1]) : null;
saves().forEach((p) => p.resolve(ok()));
await s2;
console.log(JSON.stringify({ state, retry, toasts }));
""", with_upload=True, with_delete=True, with_save=True)
    assert out == {
        "state": {"floors": ["Attic", "Basement"], "newFloor": True, "files": 1, "file": "",
                  "removefile": False, "sent": 1},
        "retry": {"newFloor": "true", "remove": None, "file": "Attic.png",
                  "floors": ["Attic", "Basement"]},
        "toasts": ["A save is still on its way. Try Delete Floor again in a moment.",
                   "Error saving data!", "Saved successfully!"],
    }


def test_panel_an_upload_during_a_save_is_sent_by_the_next_save(tmp_path):
    # A save that comes back used to reset new_floor and take the tools away,
    # even when a new picture was uploaded while it was on its way.
    out = _panel(tmp_path, r"""
pick("Loft.png");
readers[0].onload();
await tick();
const s = saveHandler();
await tick();                              // Loft's save is on its way
pick("Loft v2.png");                       // a better picture is chosen meanwhile
readers[1].onload();
await tick();
saves()[0].resolve(ok());
await s;
const kept = { newFloor: new_floor, tools: drawAreaButton.removed };
const s2 = saveHandler();
await tick();
const second = form(saves()[1]);
saves()[1].resolve(ok());
await s2;
console.log(JSON.stringify({ first: form(saves()[0]), kept, second,
                             cleanedUp: { newFloor: new_floor, tools: drawAreaButton.removed } }));
""", with_upload=True, with_save=True)
    assert out == {
        "first": {"newFloor": "true", "remove": None, "file": "Loft.png",
                  "floors": ["Attic", "Basement"]},
        "kept": {"newFloor": True, "tools": 0},
        "second": {"newFloor": "true", "remove": None, "file": "Loft v2.png",
                   "floors": ["Attic", "Basement"]},
        # Nothing changed during the second save: it cleans up as before.
        "cleanedUp": {"newFloor": False, "tools": 1},
    }


def test_panel_a_deleted_floor_is_never_painted_again(tmp_path):
    # img keeps the deleted floor's picture, and mapReady() let a zoom or a
    # redraw paint it again for as long as SelMapName still named that floor.
    out = _panel(tmp_path, r"""
const a = selectExistingMap("Attic.png");
await tick();
pending[0].resolve(png());
await a;                                   // Attic is on screen
const before = mapReady();
const d = deleteHandler();
await tick();
saves()[0].resolve(ok());
await d;
console.log(JSON.stringify({ before, ready: mapReady(), picture: img.naturalWidth > 0,
                             name: SelMapName, file: imgfilename, field: mapname.value,
                             deleteRemoved: deleteButton.removed, sent: form(saves()[0]) }));
""", with_delete=True, with_save=True)
    assert out == {"before": True, "ready": False, "picture": True, "name": "", "file": "",
                   "field": "", "deleteRemoved": 1,
                   "sent": {"newFloor": "false", "remove": "Attic.png", "file": None,
                            "floors": ["Basement"]}}


def test_panel_clear_canvas_during_an_uploads_save_drops_the_upload(tmp_path):
    # The save keeps new_floor when the floor moved on meanwhile; Clear Canvas
    # moves it on too, and left the saved picture looking unsaved (the robot
    # survey then waits on it and never shows its floor).
    out = _panel(tmp_path, r"""
pick("Loft.png");
readers[0].onload();
await tick();
const s = saveHandler();
await tick();                              // Loft's save is on its way
clearHandler();
const cleared = { newFloor: new_floor, files: upload.files.length, name: SelMapName };
saves()[0].resolve(ok());
await s;
console.log(JSON.stringify({ sent: form(saves()[0]), cleared,
                             after: { newFloor: new_floor, files: upload.files.length } }));
""", with_upload=True, with_clear=True, with_save=True)
    assert out == {
        "sent": {"newFloor": "true", "remove": None, "file": "Loft.png", "floors": ["Attic", "Basement"]},
        "cleared": {"newFloor": False, "files": 0, "name": ""},
        "after": {"newFloor": False, "files": 0},
    }


def test_panel_a_deleted_floor_leaves_the_list_at_once(tmp_path):
    # Delete Floor refreshes the floor list without waiting for it; until then
    # the deleted floor's entry could be picked again (the robot survey does,
    # once no floor is shown).
    out = _panel(tmp_path, r"""
const b = selectExistingMap("Basement.png");
await tick();
pending[0].resolve(png());
await b;
const d = deleteHandler();
await tick();
saves()[0].resolve(ok());
await d;
const listed = mapSelector.options.map((o) => o.value);
// A delete that fails leaves the list alone.
const a = selectExistingMap("Attic.png");
await tick();
pending.find((p) => p.url === "/api/bps/map/Attic.png").resolve(png());
await a;
const d2 = deleteHandler();
await tick();
saves()[1].resolve(new Response("{}", { status: 500 }));
await d2;
console.log(JSON.stringify({ listed, afterFailed: mapSelector.options.map((o) => o.value) }));
""", with_delete=True, with_save=True)
    assert out == {"listed": ["Attic.png"], "afterFailed": ["Attic.png"]}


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
