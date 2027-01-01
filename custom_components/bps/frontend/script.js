document.addEventListener('DOMContentLoaded', async () => {
    const canvas = document.getElementById('canvas');
    const ctx = canvas.getContext('2d');

    // --- API auth token (see bps-panel.js) ---------------------------------
    // The BPS panel element couriers the HA access token in via postMessage;
    // every /api/bps/* call goes through bpsFetch(), which attaches it as a
    // Bearer header (those endpoints now require auth). API calls hold until
    // the first token arrives so none fire unauthenticated — but never block
    // forever: if the app is opened outside the panel, calls proceed after a
    // short wait and 401 visibly rather than hanging.
    let bpsAuthToken = null;
    let _resolveToken = null;
    const _tokenReady = new Promise((resolve) => { _resolveToken = resolve; });
    const _settleToken = () => { if (_resolveToken) { _resolveToken(); _resolveToken = null; } };
    // Auth-failure handling: after a 401/403 we back off (5s -> 5min) AND cap
    // the number of attempts per token, so a stale/expired/revoked token can't
    // keep racking up failed-auth hits and get our IP banned by HA's http.ban.
    // A fresh token couriered in from the panel clears all of it immediately.
    let _authFailUntil = 0;
    let _authBackoff = 0;
    let _authFails = 0;
    let _authDeadToken = null;
    window.addEventListener("message", (e) => {
        if (e.origin !== window.location.origin) return;
        if (e.data && e.data.type === "bps-auth" && e.data.token) {
            const isNew = e.data.token !== bpsAuthToken;
            bpsAuthToken = e.data.token;
            if (isNew) { _authFailUntil = 0; _authBackoff = 0; _authFails = 0; _authDeadToken = null; } // fresh token: retry now
            _settleToken();
        }
    });
    if (window.parent && window.parent !== window) {
        window.parent.postMessage("bps-ready", window.location.origin);
    }
    setTimeout(_settleToken, 5000);

    // Only Home Assistant administrators may change BPS (access.py). The
    // server marks that refusal with this header so it is not mistaken for a
    // dead login: a plain 401/403 below backs off and, after 5, stops sending
    // anything at all, which would freeze the map for a non-admin user.
    const BPS_DENIED_HEADER = "X-BPS-Access";
    const BPS_DENIED_TEXT = "Only Home Assistant administrators can change BPS.";
    function bpsDenied(res) {
        return !!res && res.status === 403 && !!res.headers
            && res.headers.get(BPS_DENIED_HEADER) === "denied";
    }

    async function bpsFetch(url, opts = {}) {
        if (bpsAuthToken === null) await _tokenReady;
        // Dead token: after 5 failures on this exact token, send nothing more
        // with it until a different one is couriered in. The 503 is treated by
        // callers as "no data this cycle".
        if (bpsAuthToken && bpsAuthToken === _authDeadToken && _authFails >= 5) {
            return new Response(null, { status: 503, statusText: "BPS auth stuck" });
        }
        // Rate backoff between the allowed attempts.
        if (Date.now() < _authFailUntil) {
            return new Response(null, { status: 503, statusText: "BPS auth backoff" });
        }
        const headers = Object.assign({}, opts.headers || {});
        if (bpsAuthToken) headers["Authorization"] = "Bearer " + bpsAuthToken;
        const res = await fetch(url, Object.assign({}, opts, { headers }));
        if (res.status === 401 || (res.status === 403 && !bpsDenied(res))) {
            _authFails += 1;
            _authDeadToken = bpsAuthToken;
            _authBackoff = _authBackoff ? Math.min(_authBackoff * 2, 300000) : 5000;
            _authFailUntil = Date.now() + _authBackoff;
            // Ask the panel for a fresh token: it refreshes an expired one and
            // couriers it back, which clears this state (message handler above).
            if (window.parent && window.parent !== window) {
                window.parent.postMessage("bps-ready", window.location.origin);
            }
        } else {
            // Any other response (incl. cords' normal 404, and a 403 that only
            // says "not an administrator") proves the Bearer was accepted:
            // clear all auth-failure state.
            _authFails = 0;
            _authBackoff = 0;
            _authFailUntil = 0;
            _authDeadToken = null;
        }
        return res;
    }
    const upload = document.getElementById('upload');
    const mapSelector = document.getElementById('mapSelector');
    const entSelector = document.getElementById('entSelector');
    const trackerIconSelector = document.getElementById('trackerIconSelector');
    const trackerHeightInput = document.getElementById('trackerHeightInput');
    const trackerRefTrimInput = document.getElementById('trackerRefTrimInput');
    const refTrimDownBtn = document.getElementById('refTrimDown');
    const refTrimUpBtn = document.getElementById('refTrimUp');
    const refTrimHint = document.getElementById('refTrimHint');
    const trackerIconUpload = document.getElementById('trackerIconUpload');
    const uploadTrackerIconButton = document.getElementById('uploadTrackerIcon');
    const mapbuttondiv = document.getElementById('mapbuttondiv');
    const savebuttondiv = document.getElementById('savebuttondiv');
    const trackdiv = document.getElementById('trackdiv');
    const zonediv = document.getElementById('zonediv');
    const messdiv = document.getElementById('message');
    const saveButton = document.createElement('button');

    //Delete button
    const deleteButton = document.createElement('button');
    deleteButton.className = 'inline-flex items-center justify-center gap-2 whitespace-nowrap rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 [&amp;_svg]:pointer-events-none [&amp;_svg]:size-4 [&amp;_svg]:shrink-0 text-primary-foreground hover:bg-primary/90 h-10 px-4 py-2';
    deleteButton.style = 'background-color: red';
    deleteButton.innerHTML = `
        <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-save w-4 h-4 mr-2" data-component-name="Save"><path d="M15.2 3a2 2 0 0 1 1.4.6l3.8 3.8a2 2 0 0 1 .6 1.4V19a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"></path><path d="M17 21v-7a1 1 0 0 0-1-1H8a1 1 0 0 0-1 1v7"></path><path d="M7 3v4a1 1 0 0 0 1 1h7"></path></svg>
            Delete Floor
        `;

    const mapname = document.getElementById('mapname');
    const starttrackbtn = document.getElementById('starttrack');
    const stoptrackbtn = document.getElementById('stoptrack');
    const circleControl = document.getElementById('circleControl');
    const traceControl = document.getElementById('traceControl');
    const cancelToolBtn = document.getElementById('cancelToolBtn');
    const saveToolBtn = document.getElementById('saveToolBtn');
    const mapToolActions = document.getElementById('mapToolActions');
    const zoneColorsToggle = document.getElementById('zoneColorsToggle');
    const drawAreaButton = document.createElement('button');
    const drawSubZoneButton = document.createElement('button');
    const addDeviceButton = document.createElement('button');
    const clearCanvasButton = document.createElement('button');
    const saveReceiverButton = document.createElement('button');
    const SetScaleButton = document.createElement('button');
    const adjustZonesButton = document.createElement('button');
    const adjustSubZonesButton = document.createElement('button');
    let img = new Image();
    // Floor-image bookkeeping (see fetchFloorImage). floorImageSeq is bumped by
    // every change of floor image, so a slow download can never land on top of
    // a newer pick, an upload or Clear Canvas. floorObjectUrl is the blob: URL
    // img was last pointed at, ours to free. Declared up here, before the
    // first await, so no handler can ever reach them in their dead zone.
    let floorImageSeq = 0;
    let floorObjectUrl = null;
    // The floorImageSeq whose picture img last finished loading. Until the
    // picked floor's own picture is in, img still holds the previous one, so
    // mapReady() waits for the two to match.
    let floorImageLoadedSeq = -1;
    let tmpcords = null;
    let finalcords = {
        floor: [] // Array to manage multiple floors
      };
    let tmpfinalcords = [];
    // Active "Adjust zones" preview: {zones, subzones, changes, warnings, options,
    // snapshot} or null. While set, drawElements overlays the proposed zones as a
    // green dashed ghost; finalcords is not mutated until Apply.
    let adjustPreview = null;
    let adjustTarget = 'zones'; // 'zones' or 'subzones' — which set the open preview adjusts
    let adjustRunSeq = 0; // bumped to invalidate in-flight preview requests
    // Array to store circles
    const circles = [];
    let receiverName = "";
    let receiverOptions = []; // Receiver names known from Bermuda sensors
    let offlineReceivers = []; // scanners Bermuda hasn't heard recently (backend liveness poll)
    // Naming-mismatch diagnostics from read_text (issue #64): placed receivers
    // with no matching Bermuda sensor (each with a suggested live scanner), and
    // scanners reporting a distance that aren't placed anywhere.
    let scannerDiagnostics = { unmatched_receivers: [], unplaced_scanners: [] };
    // Receiver-linking snapshot from /api/bps/scanner_linking (issue #64): every
    // placed receiver with its Bermuda distance sensors + live states. Feeds the
    // full Debugging tab and the compact "not reporting" heads-up in the map
    // sidebar. Refreshed on load, on Refresh, and when the Debugging tab opens.
    let scannerLinkingLoading = false;
    let scannerLinkingData = null;
    let debugSubtab = "receivers"; // Debugging tab sub-view: "receivers" | "beacons"
    // A placed receiver is "offline" when its scanner's distance sensors are
    // gone (slug no longer in the reported list) OR Bermuda hasn't heard the
    // scanner recently (backend liveness). Guarded on the list being loaded so
    // nothing is flagged before the receiver data arrives.
    function isReceiverOffline(slug) {
        if (receiverOptions.length === 0) return false;
        return !receiverOptions.includes(slug) || offlineReceivers.includes(slug);
    }

    // Live-refresh the offline set from the backend so (Offline) markers update
    // without a reload. Repaints only when the set changed and we're not mid
    // draw/edit (would wipe the overlay) or mid-tracking (that loop repaints and
    // picks up the new set on its own).
    async function fetchReceiverStatus() {
        try {
            const res = await bpsFetch('/api/bps/receiver_status');
            if (!res.ok) return;
            const data = await res.json();
            const next = Array.isArray(data.offline) ? data.offline : [];
            const changed = next.length !== offlineReceivers.length
                || next.some(s => !offlineReceivers.includes(s));
            offlineReceivers = next;
            if (changed && mapReady() && !drawToolActive() && !editTarget && !pollTrackActive) {
                clearCanvas();
                drawElements();
            }
        } catch (e) { /* transient; keep the last known set */ }
    }
    setInterval(fetchReceiverStatus, 10000);
    let zoneName = "";
    // Floor names come from two places that can disagree in case/whitespace:
    // the typed floor-name field and the map file basename. Always compare
    // them normalized (the map card does the same).
    const sameFloorName = (a, b) =>
        String(a || "").trim().toLowerCase() === String(b || "").trim().toLowerCase();
    // Receiver/zone ids can be user-typed (Custom name…); never trust them in HTML.
    const escHtml = s => String(s).replace(/[&<>"']/g,
        c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    // Map viewport: zoom/pan applied as one canvas transform. All stored
    // coordinates stay in the fixed 2000px-wide world space; only rendering
    // and mouse conversion go through the view.
    const view = { zoom: 1, x: 0, y: 0 };

    function clampView() {
        view.zoom = Math.max(1, Math.min(8, view.zoom));
        view.x = Math.max(canvas.width * (1 - view.zoom), Math.min(0, view.x));
        view.y = Math.max(canvas.height * (1 - view.zoom), Math.min(0, view.y));
    }

    function worldFromEvent(event) {
        const rect = canvas.getBoundingClientRect();
        const px = (event.clientX - rect.left) * (canvas.width / rect.width);
        const py = (event.clientY - rect.top) * (canvas.height / rect.height);
        return { x: (px - view.x) / view.zoom, y: (py - view.y) / view.zoom };
    }

    function cssFromWorld(wx, wy) {
        const rect = canvas.getBoundingClientRect();
        // Floating inputs are position:absolute children of <body>; go through
        // the canvas rect (robust to the canvas's offsetParent) to viewport
        // coords, then to document coords with scroll.
        const px = (wx * view.zoom + view.x) * (rect.width / canvas.width);
        const py = (wy * view.zoom + view.y) * (rect.height / canvas.height);
        return {
            left: rect.left + window.scrollX + px,
            top: rect.top + window.scrollY + py,
        };
    }

    // A map is ready to draw/navigate only while a floor is selected; Clear
    // Canvas leaves the last image loaded but blanks SelMapName, so this stops
    // a stray wheel/pan from resurrecting the cleared floor. The floor also
    // switches before its picture arrives (fetchFloorImage), and img keeps
    // the previous floor's picture till then: a click in that gap (a survey
    // pin, say) would land on the wrong floor's picture, so it waits too.
    function mapReady() {
        return img.naturalWidth > 0 && !!SelMapName && floorImageLoadedSeq === floorImageSeq;
    }

    // Synchronously drawable images. Icons drawn via fresh Image objects and
    // async onload callbacks ghosted the canvas during drags: pending loads
    // fired after newer frames had already cleared, stamping stale positions.
    const imageCache = new Map();
    function getCachedImage(url) {
        let cached = imageCache.get(url);
        if (!cached) {
            cached = new Image();
            cached.src = url;
            cached.onload = () => {
                if (mapReady() && !drawToolActive()) redrawAll();
            };
            imageCache.set(url, cached);
        }
        return cached.complete && cached.naturalWidth > 0 ? cached : null;
    }

    function redrawAll() {
        // While a zone/sub-zone is being drawn or edited, repaint through
        // drawZonePreview so the corner handles (and the shape-in-progress)
        // survive. Otherwise a tracking-poll redraw every tick would wipe the
        // handles mid-edit — they'd flash in on "Edit" and vanish on the next
        // poll. drawZonePreview repaints the elements too; the tracker overlay
        // then goes on top so the live fix still updates while editing.
        if (drawAreaButton.dataset.active === 'true' || drawSubZoneButton.dataset.active === 'true') {
            drawZonePreview();
            drawHistoryOverlay();
            drawTrackOverlay();
            return;
        }
        clearCanvas();
        drawElements();
        drawHistoryOverlay();
        drawTrackOverlay();
    }

    // ---- In-window dialogs (replace native alert/confirm) --------------------
    // A brief, non-blocking notice for informational messages.
    function bpsToast(message) {
        let host = document.getElementById("bpsToastHost");
        if (!host) {
            host = document.createElement("div");
            host.id = "bpsToastHost";
            host.className = "bps-toast-host";
            document.body.appendChild(host);
        }
        const el = document.createElement("div");
        el.className = "bps-toast";
        el.textContent = message;
        host.appendChild(el);
        setTimeout(() => { el.classList.add("bps-toast-out"); }, 3200);
        setTimeout(() => { el.remove(); }, 3600);
    }

    // A non-admin can look at everything but change nothing (access.py), so
    // say so up front instead of letting them edit and then lose it on Save.
    function bpsShowViewOnly(on) {
        let el = document.getElementById("bpsViewOnly");
        if (!on) {
            if (el) el.remove();
            return;
        }
        if (el) return;
        el = document.createElement("div");
        el.id = "bpsViewOnly";
        el.className = "bps-viewonly";
        el.setAttribute("role", "status");
        el.textContent = "View only. " + BPS_DENIED_TEXT
            + " You can still look at the map, the history and the diagnostics.";
        const tabs = document.querySelector(".bps-tabs");
        if (tabs && tabs.parentNode) tabs.parentNode.insertBefore(el, tabs.nextSibling);
        else document.body.prepend(el);
    }

    // A modal that resolves to true (confirm) or false (cancel). Replaces the
    // native confirm() so prompting stays inside the panel window.
    function bpsConfirm(message, opts = {}) {
        const { confirmText = "Confirm", cancelText = "Cancel", danger = false } = opts;
        return new Promise(resolve => {
            const overlay = document.createElement("div");
            overlay.className = "bps-modal-overlay";
            const dialog = document.createElement("div");
            dialog.className = "bps-modal";
            const msg = document.createElement("div");
            msg.className = "bps-modal-msg";
            msg.textContent = message;
            const row = document.createElement("div");
            row.className = "bps-modal-actions";
            const cancelBtn = document.createElement("button");
            cancelBtn.type = "button";
            cancelBtn.className = "bps-btn bps-btn-outline";
            cancelBtn.textContent = cancelText;
            const okBtn = document.createElement("button");
            okBtn.type = "button";
            okBtn.className = "bps-btn " + (danger ? "bps-btn-danger" : "bps-btn-primary");
            okBtn.textContent = confirmText;
            row.appendChild(cancelBtn);
            row.appendChild(okBtn);
            dialog.appendChild(msg);
            dialog.appendChild(row);
            overlay.appendChild(dialog);
            document.body.appendChild(overlay);
            const close = (val) => {
                overlay.remove();
                document.removeEventListener("keydown", onKey);
                resolve(val);
            };
            cancelBtn.addEventListener("click", () => close(false));
            okBtn.addEventListener("click", () => close(true));
            overlay.addEventListener("click", (e) => { if (e.target === overlay) close(false); });
            function onKey(e) {
                if (e.key === "Escape") close(false);
                else if (e.key === "Enter") close(true);
            }
            document.addEventListener("keydown", onKey);
            okBtn.focus();
        });
    }

    // A modal with one text input. Resolves to the text entered, or to
    // undefined on cancel/Esc. check(text) returns "" or why it can't be
    // taken: shown under the box, and the modal stays open. Used to rename
    // a floor.
    function bpsPromptText(message, opts = {}) {
        const { initial = "", confirmText = "Save", maxLength = 0, check = () => "" } = opts;
        return new Promise(resolve => {
            const overlay = document.createElement("div");
            overlay.className = "bps-modal-overlay";
            const dialog = document.createElement("div");
            dialog.className = "bps-modal";
            const msg = document.createElement("div");
            msg.className = "bps-modal-msg";
            msg.textContent = message;
            const input = document.createElement("input");
            input.type = "text";
            input.className = "bps-modal-input";
            if (maxLength) input.maxLength = maxLength;
            input.value = String(initial);
            const why = document.createElement("div");
            why.className = "bps-modal-why";
            why.setAttribute("role", "alert");
            const row = document.createElement("div");
            row.className = "bps-modal-actions";
            const cancelBtn = document.createElement("button");
            cancelBtn.type = "button";
            cancelBtn.className = "bps-btn bps-btn-outline";
            cancelBtn.textContent = "Cancel";
            const okBtn = document.createElement("button");
            okBtn.type = "button";
            okBtn.className = "bps-btn bps-btn-primary";
            okBtn.textContent = confirmText;
            row.appendChild(cancelBtn);
            row.appendChild(okBtn);
            dialog.appendChild(msg);
            dialog.appendChild(input);
            dialog.appendChild(why);
            dialog.appendChild(row);
            overlay.appendChild(dialog);
            document.body.appendChild(overlay);
            const openedAt = Date.now();
            const close = (val) => {
                overlay.remove();
                document.removeEventListener("keydown", onKey);
                resolve(val);
            };
            const commit = () => {
                const problem = check(input.value);
                if (problem) {
                    why.textContent = problem;
                    input.focus();
                    return;                                 // keep the modal open
                }
                close(input.value);
            };
            input.addEventListener("input", () => { why.textContent = ""; });
            cancelBtn.addEventListener("click", () => close(undefined));
            okBtn.addEventListener("click", commit);
            overlay.addEventListener("click", (e) => {
                if (e.target === overlay && Date.now() - openedAt > 300) close(undefined);
            });
            function onKey(e) {
                if (e.key === "Escape") close(undefined);
                else if (e.key === "Enter" && document.activeElement !== cancelBtn) { e.preventDefault(); commit(); }
            }
            document.addEventListener("keydown", onKey);
            input.focus();
            input.select();
        });
    }

    // A modal with one numeric input. Resolves to the entered number, to null
    // when the value is cleared (empty Save), or to undefined on cancel/Esc.
    // Used for the receiver mount height.
    function bpsPromptNumber(message, opts = {}) {
        const { initial = "", placeholder = "", min = 0, max = 10, confirmText = "Save" } = opts;
        return new Promise(resolve => {
            const overlay = document.createElement("div");
            overlay.className = "bps-modal-overlay";
            const dialog = document.createElement("div");
            dialog.className = "bps-modal";
            const msg = document.createElement("div");
            msg.className = "bps-modal-msg";
            msg.textContent = message;
            const input = document.createElement("input");
            input.type = "number";
            input.className = "bps-modal-input";
            input.step = "0.1";
            input.min = String(min);
            input.max = String(max);
            input.placeholder = placeholder;
            if (initial !== "" && Number.isFinite(initial)) input.value = String(initial);
            const row = document.createElement("div");
            row.className = "bps-modal-actions";
            const cancelBtn = document.createElement("button");
            cancelBtn.type = "button";
            cancelBtn.className = "bps-btn bps-btn-outline";
            cancelBtn.textContent = "Cancel";
            const okBtn = document.createElement("button");
            okBtn.type = "button";
            okBtn.className = "bps-btn bps-btn-primary";
            okBtn.textContent = confirmText;
            row.appendChild(cancelBtn);
            row.appendChild(okBtn);
            dialog.appendChild(msg);
            dialog.appendChild(input);
            dialog.appendChild(row);
            overlay.appendChild(dialog);
            document.body.appendChild(overlay);
            const openedAt = Date.now();
            const close = (val) => {
                overlay.remove();
                document.removeEventListener("keydown", onKey);
                resolve(val);
            };
            const commit = () => {
                // Unparsable content in a number input reads back as "" but
                // sets validity.badInput — it must fail validation, not be
                // mistaken for "cleared" and silently unset the stored value.
                if (input.validity.badInput) {
                    bpsToast(`Enter a number between ${min} and ${max}.`);
                    input.focus();
                    return;                                 // keep the modal open
                }
                const raw = input.value.trim();
                if (raw === "") { close(null); return; }   // cleared = unset
                const v = parseFloat(raw);
                if (!Number.isFinite(v) || v < min || v > max) {
                    bpsToast(`Enter a number between ${min} and ${max}.`);
                    input.focus();
                    return;                                 // keep the modal open
                }
                close(v);
            };
            cancelBtn.addEventListener("click", () => close(undefined));
            okBtn.addEventListener("click", commit);
            // Backdrop click cancels — but not within the opening instant: the
            // second click of a double-click on the launcher lands on the
            // overlay and would open-and-instantly-cancel the dialog.
            overlay.addEventListener("click", (e) => {
                if (e.target === overlay && Date.now() - openedAt > 300) close(undefined);
            });
            function onKey(e) {
                if (e.key === "Escape") close(undefined);
                // Enter on the focused Cancel button must cancel, not save.
                else if (e.key === "Enter") {
                    if (document.activeElement === cancelBtn) close(undefined);
                    else commit();
                }
            }
            document.addEventListener("keydown", onKey);
            input.focus();
        });
    }

    const createZoneId = () => `zone_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    let isDrawing = false;
    let SelMapName = "";
    let new_floor = true;
    let removefile = false;
    let imgfilename = "";
    // True while a save is on its way (see savedata). Only one runs at a
    // time: Delete Floor hands its remove=<file> to savedata through
    // removefile and imgfilename, so a second save starting meanwhile could
    // send that remove for whichever floor is picked by then.
    let saveInFlight = false;
    // Multi-device tracking. `trackedDevices` holds the entity keys (no
    // "sensor." prefix) currently being tracked, in add order — that order is a
    // device's stable slot, which sets its base hue (see deviceBaseHue), so its
    // icon, distance circles, trace path, and legend swatch all share a colour.
    // `activeDevice` is the one the icon selector/upload target (the highlighted
    // legend row).
    let trackedDevices = [];
    let activeDevice = "";
    let myScaleVal = null;
    const DEFAULT_TRACKER_ICON = "/bps/person.svg";
    const GOLDEN_ANGLE = 137.508;

    function ensureTrackerIconsStore() {
        if (!finalcords.tracker_icons || typeof finalcords.tracker_icons !== "object") {
            finalcords.tracker_icons = {};
        }
    }

    function ensureTrackerHeightsStore() {
        if (!finalcords.tracker_heights || typeof finalcords.tracker_heights !== "object") {
            finalcords.tracker_heights = {};
        }
    }

    // The device's saved carry height (m), or null when unset (backend then
    // uses the global "tracker_height" override or its 1.0 m default).
    function trackerHeightFor(entKey) {
        const store = finalcords.tracker_heights;
        if (!store || typeof store !== "object") return null;
        const v = store[entKey];
        return (typeof v === "number" && v >= 0 && v <= 5) ? v : null;
    }

    // --- Per-tracker ref-power trim (issue #92) ----------------------------
    const REF_TRIM_MAX_DB = 20;
    const REF_TRIM_PATH_LOSS = 3.0;  // mirrors the backend's PATH_LOSS_EXPONENT

    function ensureTrackerRefOffsetsStore() {
        if (!finalcords.tracker_ref_offsets || typeof finalcords.tracker_ref_offsets !== "object") {
            finalcords.tracker_ref_offsets = {};
        }
    }

    // This device's trim in dB (0 when unset).
    function trackerRefTrimFor(entKey) {
        const store = finalcords.tracker_ref_offsets;
        if (!store || typeof store !== "object") return 0;
        const v = store[entKey];
        return (typeof v === "number" && Math.abs(v) <= REF_TRIM_MAX_DB) ? v : 0;
    }

    function refTrimHintText(db) {
        if (!db) return "Applies live. Negative reads nearer, positive farther.";
        const factor = Math.pow(10, db / (10 * REF_TRIM_PATH_LOSS));
        return `Distances x${factor.toFixed(3)} (${db > 0 ? "+" : ""}${db} dB). Applies live.`;
    }

    function syncRefTrimUI(entKey) {
        if (!trackerRefTrimInput) return;
        const db = entKey ? trackerRefTrimFor(entKey) : 0;
        trackerRefTrimInput.value = entKey && db ? String(db) : "";
        if (refTrimHint) refTrimHint.textContent = refTrimHintText(entKey ? db : 0);
    }

    // Push the trim to the backend so the tracking loop applies it on its next
    // tick (live feedback on the map). Also kept in finalcords so a later full
    // "Save Floor Plan" writes the same value instead of reverting it.
    // Per-DEVICE sequence + single-flight chain. Per-device so a request for one
    // tracker can't silence another's error; single-flight so rapid stepping
    // reaches the backend in order (concurrent POSTs could otherwise land out of
    // order and leave the stored trim different from the one on screen).
    const refTrimSeq = new Map();
    const refTrimChain = new Map();
    // What the backend is known to hold for each device, and how many of its
    // writes are still on their way. A refused write rolls back to the held
    // value, not to the previous on-screen step: when two quick steps are both
    // refused (every step a non-admin makes is), the first was never stored
    // either.
    const refTrimHeld = new Map();
    const refTrimInflight = new Map();

    function setRefTrimLocal(entKey, db) {
        ensureTrackerRefOffsetsStore();
        if (db) {
            finalcords.tracker_ref_offsets[entKey] = db;
        } else {
            delete finalcords.tracker_ref_offsets[entKey];
        }
    }

    function applyRefTrim(entKey, db) {
        if (!(refTrimInflight.get(entKey) > 0)) refTrimHeld.set(entKey, trackerRefTrimFor(entKey));
        refTrimInflight.set(entKey, (refTrimInflight.get(entKey) || 0) + 1);
        setRefTrimLocal(entKey, db);
        syncRefTrimUI(entKey);
        const seq = (refTrimSeq.get(entKey) || 0) + 1;
        refTrimSeq.set(entKey, seq);

        const send = async () => {
            let ok = false;
            let denied = false;
            try {
                const res = await bpsFetch("/api/bps/tracker_tune", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ entity: entKey, ref_offset_db: db }),
                });
                ok = res.ok;
                denied = bpsDenied(res);
            } catch (e) {
                ok = false;
            }
            refTrimInflight.set(entKey, refTrimInflight.get(entKey) - 1);
            if (ok) refTrimHeld.set(entKey, db);
            if (seq !== refTrimSeq.get(entKey)) return;   // a newer step for this device won
            if (!ok) {
                // Never leave the UI claiming a trim the backend rejected.
                setRefTrimLocal(entKey, refTrimHeld.get(entKey));
                if (entKey === activeDevice) syncRefTrimUI(entKey);
                bpsToast(denied ? BPS_DENIED_TEXT : "Could not apply the ref power trim.");
            }
        };
        const chained = (refTrimChain.get(entKey) || Promise.resolve()).then(send, send);
        refTrimChain.set(entKey, chained);
        return chained;
    }

    function stepRefTrim(deltaDb) {
        if (!activeDevice) {
            bpsToast("Add a device to track first.");
            return;
        }
        const next = Math.max(-REF_TRIM_MAX_DB,
                              Math.min(REF_TRIM_MAX_DB,
                                       Math.round((trackerRefTrimFor(activeDevice) + deltaDb) * 10) / 10));
        applyRefTrim(activeDevice, next);
    }

    // The icon URL a given tracked device should draw with (its saved choice,
    // else the default person glyph). Legacy bare filenames map to /bps/ paths.
    function trackerIconFor(entKey) {
        ensureTrackerIconsStore();
        const storedIcon = finalcords.tracker_icons[entKey];
        if (storedIcon === "person.svg") {
            return "/bps/person.svg";
        }
        if (storedIcon === "beacon.svg") {
            return "/bps/beacon.svg";
        }
        return storedIcon || DEFAULT_TRACKER_ICON;
    }

    function ensureIconOption(value, label = null) {
        if (!trackerIconSelector) {
            return;
        }
        if (!value) {
            return;
        }
        const existing = Array.from(trackerIconSelector.options).find(option => option.value === value);
        if (existing) {
            if (label) {
                existing.textContent = label;
            }
            return;
        }
        const option = document.createElement("option");
        option.value = value;
        option.textContent = label || value;
        trackerIconSelector.appendChild(option);
    }

    async function loadTrackerIcons() {
        if (!trackerIconSelector) {
            return;
        }
        // Keep defaults available even if API call fails.
        ensureIconOption("/bps/person.svg", "Person (default)");
        ensureIconOption("/bps/beacon.svg", "Beacon");
        try {
            const response = await bpsFetch("/api/bps/tracker_icons");
            if (!response.ok) {
                return;
            }
            const icons = await response.json();
            icons.forEach(icon => {
                if (icon && icon.value) {
                    ensureIconOption(icon.value, icon.label || icon.value);
                }
            });
        } catch (error) {
            console.error("Failed loading tracker icons:", error);
        }
    }

    // =================================================================
    // Fetch existing maps
    // =================================================================

        // The dropdown lists image filenames, but users think in floor names.
        // Show the floor's set name (matched to the file by the name<->filename
        // convention), falling back to the filename without its extension.
        function mapOptionLabel(filename) {
            const base = removeExtension(filename);
            const floor = (finalcords.floor || []).find(f => sameFloorName(f.name, base));
            return floor && floor.name ? floor.name : base;
        }

        async function getSavedMaps(){
            const mapsResponse = await bpsFetch('/api/bps/maps');
            if (!mapsResponse.ok) {
                console.error('Failed to fetch maps:', mapsResponse.statusText);
                bpsToast('Could not load maps.');
                return false;
            }
        
            const maps = await mapsResponse.json();
            mapSelector.innerHTML = '<option value="">--Please choose an option--</option>';
            maps.forEach(map => {
                const option = document.createElement('option');
                option.value = map;
                option.textContent = mapOptionLabel(map);
                mapSelector.appendChild(option);
            });
            return true;
        }
        
    
        // Once the maps are loaded, call fetchBPSData
        await loadTrackerIcons();
        let tmpsaved = await getSavedMaps();
        if (tmpsaved){
            await fetchBPSData();
        }
        // Load the linking snapshot so the sidebar's "not reporting" heads-up and
        // the Debugging tab are populated on load (both re-check on Refresh / when
        // the Debugging tab is opened).
        loadScannerLinking();


        let stoptrackstat = false;
        let pollTrackActive = false; // interval-based tracking session running
        function startTrackfunc(){
            stoptrackstat = false;
            pollTrackActive = true;
            tracePointsByDevice.clear(); // each session traces from its own start
            lastTracks.clear();
            focusedDevice = null;
            // The legend paints the isolated row differently; clearing the
            // isolation without rebuilding it leaves a row claiming to be
            // isolated when nothing is.
            if (refreshTrackLegend) refreshTrackLegend();
            starttrackbtn.style.display = "none";
            stoptrackbtn.style.display = "";
            if (circleControl) circleControl.style.display = ""; // reveal while tracking
            if (traceControl) traceControl.style.display = "";
            const interval = setInterval(async () => {
                if (stoptrackstat) {
                    clearInterval(interval);
                    pollTrackActive = false;
                    stoptrackstat = false;
                    lastTracks.clear();
                    focusedDevice = null;
                    if (refreshTrackLegend) refreshTrackLegend();
                    starttrackbtn.style.display = trackedDevices.length ? "" : "none";
                    stoptrackbtn.style.display = "none";
                    if (circleControl) circleControl.style.display = "none"; // hide when not tracking
                    if (traceControl) traceControl.style.display = "none";
                    zonediv.style.display = "none";
                    if (img.naturalWidth > 0) redrawAll();
                    return;
                }
                let apiresponse = await fetchBPSCords();
                if (!Array.isArray(apiresponse) || apiresponse.length === 0) {
                    return;
                }
                // /api/bps/cords returns every tracked device; pick out each one
                // we're following and stash its latest fix keyed by entity. The
                // list is read fresh each tick, so adding/removing a device mid-
                // session takes effect on the next poll.
                let activeResult = null, activeSame = true;
                trackedDevices.forEach(entKey => {
                    const result = apiresponse.find(item => item.ent === entKey);
                    if (!result || !Array.isArray(result.cords) || result.cords.length < 2) return;
                    const x = result.cords[0], y = result.cords[1];
                    // Record every fix for the trace-path overlay, whether or not
                    // the toggle is on: the trace must show the whole session when
                    // switched on mid-session. Points are tagged with the fix's own
                    // floor because cords are in that floor's pixel space.
                    recordTracePoint(entKey, x, y, result.floor || null);
                    // A missing floor can't be judged off-floor, so treat it as the
                    // current one (no dim/badge/switch) rather than a false warning.
                    const sameFloor = !result.floor || sameFloorName(result.floor, SelMapName);
                    lastTracks.set(entKey, {
                        x, y,
                        circles: sameFloor ? result.radii : null,
                        offFloor: !sameFloor,
                        floor: result.floor,
                    });
                    if (entKey === activeDevice) { activeResult = result; activeSame = sameFloor; }
                });
                // The single zone bar follows the active (highlighted) device,
                // falling back to the first tracked device if none is active.
                if (!activeResult && trackedDevices.length) {
                    const firstKey = trackedDevices[0];
                    activeResult = apiresponse.find(item => item.ent === firstKey) || null;
                    if (activeResult) activeSame = !activeResult.floor || sameFloorName(activeResult.floor, SelMapName);
                }
                if (img.naturalWidth > 0) redrawAll();
                if (activeResult) {
                    zonediv.style.display = "";
                    document.getElementById("zonevalue").textContent = activeResult.zone || "unknown";
                    updateFloorReadout(activeResult.floor, activeSame);
                } else {
                    zonediv.style.display = "none";
                }
            }, 500); // Run every half second
        }

        function stoptrackfunc(){
            stoptrackstat = true;
        }

        starttrackbtn.addEventListener("click", function() {
            if (trackedDevices.length === 0) {
                bpsToast("Add at least one device to track!");
                return;
            }
            startTrackfunc();
        });
        stoptrackbtn.addEventListener("click", stoptrackfunc);

        // "Switch to <floor>" (shown in the zone bar when the tracked device is
        // on another floor): load that floor's map so its fix renders correctly.
        // Tracking keeps running; the next poll tick sees the new SelMapName and
        // draws the icon + circles on-floor and clears the off-floor readout.
        const switchFloorBtn = document.getElementById("switchFloorBtn");
        if (switchFloorBtn) {
            switchFloorBtn.addEventListener("click", async () => {
                const target = switchFloorBtn.dataset.target;
                if (!target) return;
                mapSelector.value = target;
                await selectExistingMap(target);
            });
        }


    // =================================================================
    // Triliterate functionality
    // =================================================================
    // Latest fix per tracked device, keyed by entity: {x, y, circles, offFloor,
    // floor}. Replaces the old single lastTrack so every device draws each frame.
    const lastTracks = new Map();

    // Base hue for a tracked device, from its slot in trackedDevices. Golden-
    // angle spacing keeps colours far apart, and everything for that device (its
    // icon tint, distance lines, trace path, legend swatch) derives from this one
    // value so they always agree.
    function deviceBaseHue(entKey) {
        const idx = trackedDevices.indexOf(entKey);
        return Math.round(((idx < 0 ? 0 : idx) * GOLDEN_ANGLE) % 360);
    }
    function deviceColor(entKey) {
        return `hsl(${deviceBaseHue(entKey)}, 85%, 50%)`;
    }

    // Clicking a tracker beacon (on the map or its Tracking-section row) isolates
    // it: only its lines + path + icon are drawn. null = show every tracked
    // device. Cleared when the device is no longer tracked or a session
    // starts/stops.
    let focusedDevice = null;

    // setActiveDevice/renderTrackLegend are declared one scope deeper (inside
    // the setup block), but the map's click handling and the history scrubber
    // both live out here. A hoisted `var` the inner scope fills in bridges the
    // two without moving either.
    var makeDeviceActive = null;
    var refreshTrackLegend = null;

    // Icon world size. Fixed to the canvas normally; while tracking it is zoom-
    // compensated so icons don't balloon when you zoom in — but only 2/3 as
    // strongly as the pills (the pills fully cancel zoom by dividing by z, so
    // dividing by z^(2/3) shrinks icons 2/3 as fast, keeping them a bit larger).
    function mapIconSize() {
        const base = canvas.width * 0.04;
        return pollTrackActive ? base / Math.pow(view.zoom || 1, 2 / 3) : base;
    }

    function drawTrackOverlay() {
        if (!pollTrackActive || lastTracks.size === 0) return;
        // A focus on a device that's gone (removed/stale) reverts to showing all.
        if (focusedDevice && !lastTracks.has(focusedDevice)) focusedDevice = null;
        const iconSize = mapIconSize();
        const entries = [...lastTracks.entries()]
            .filter(([entKey]) => !focusedDevice || entKey === focusedDevice);
        // "Solo" = a single device on screen (only one tracked, or one isolated
        // by a beacon click). Lines are coloured per receiver when solo (each line
        // reads back to its receiver), per device when several share the map (so
        // you can tell the devices apart).
        const solo = entries.length <= 1;
        // Layered bottom-to-top so nothing important is buried: distance circles/
        // lines, then the receiver icons on top of them, then the distance values,
        // then trace paths, then the beacon icons + labels on top of everything.
        const labels = drawDistanceMarks(entries, solo);
        drawTrackedReceiversOnTop(iconSize);
        drawDistanceLabels(labels);
        entries.forEach(([entKey, t]) => {
            drawTracePath(tracePointsByDevice.get(entKey), deviceBaseHue(entKey));
        });
        entries.forEach(([entKey, t]) => {
            const baseHue = deviceBaseHue(entKey);
            const src = trackerIconFor(entKey);
            const raw = getCachedImage(src);
            const fade = t.offFloor ? 0.35 : 1; // off-floor fix isn't real here
            if (raw) {
                ctx.save();
                ctx.globalAlpha = fade;
                ctx.drawImage(raw, t.x - iconSize / 2, t.y - iconSize / 2, iconSize, iconSize);
                ctx.restore();
                // A light wash of the device's colour over the glyph (10%) tints
                // it for identification while leaving the icon itself readable.
                const tinted = tintedImage(raw, src, `hsl(${baseHue}, 85%, 45%)`, iconSize);
                if (tinted) {
                    ctx.save();
                    ctx.globalAlpha = fade * 0.1;
                    ctx.drawImage(tinted, t.x - iconSize / 2, t.y - iconSize / 2, iconSize, iconSize);
                    ctx.restore();
                }
            }
            // Name pill so each marker is identifiable on the map (colour matches
            // the legend); off-floor devices also get the red "on <floor>" pill.
            drawLabelPill(entKey, t.x, t.y + iconSize / 2 + 16, baseHue);
            if (t.offFloor && t.floor) {
                drawLabelPill(`on ${t.floor}`, t.x, t.y + iconSize / 2 + 44, 0);
            }
        });
    }

    // Hue keyed to the receiver's index on the floor (matched by placed
    // coordinates), so a receiver's icon and its distance line (in the single-
    // device view) share a color; golden-angle spacing keeps neighboring hues
    // contrasting.
    function floorReceiverHue(x, y) {
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        const receivers = (floor && floor.receivers) || [];
        for (let i = 0; i < receivers.length; i++) {
            const c = receivers[i].cords;
            if (c && Math.abs(c.x - x) < 0.5 && Math.abs(c.y - y) < 0.5) {
                return Math.round((i * 137.508) % 360);
            }
        }
        return Math.abs(Math.round(x) * 31 + Math.round(y) * 17) % 360;
    }

    const beaconBase = new Image();
    beaconBase.src = "beacon.svg";
    const beaconTintCache = new Map();

    // Recolor the beacon glyph to `fill` (any CSS color) via source-in, cached
    // per (color, size). Returns null until the SVG has loaded.
    function tintedBeacon(fill, size) {
        if (!beaconBase.complete || beaconBase.naturalWidth === 0) return null;
        const px = Math.max(8, Math.round(size));
        const key = `${fill}|${px}`;
        let tile = beaconTintCache.get(key);
        if (!tile) {
            tile = document.createElement("canvas");
            tile.width = px;
            tile.height = px;
            const tctx = tile.getContext("2d");
            tctx.drawImage(beaconBase, 0, 0, px, px);
            tctx.globalCompositeOperation = "source-in";
            tctx.fillStyle = fill;
            tctx.fillRect(0, 0, px, px);
            beaconTintCache.set(key, tile);
        }
        return tile;
    }

    // Recolor an arbitrary already-loaded glyph (person/beacon/uploaded tracker
    // icon) to `fill` via source-in, cached per (src, color, size). Lets each
    // tracked device's marker take its own colour. Returns null if the image
    // isn't drawable yet.
    const iconTintCache = new Map();
    function tintedImage(img, srcKey, fill, size) {
        if (!img || !img.complete || img.naturalWidth === 0) return null;
        const px = Math.max(8, Math.round(size));
        const key = `${srcKey}|${fill}|${px}`;
        let tile = iconTintCache.get(key);
        if (!tile) {
            tile = document.createElement("canvas");
            tile.width = px;
            tile.height = px;
            const tctx = tile.getContext("2d");
            tctx.drawImage(img, 0, 0, px, px);
            tctx.globalCompositeOperation = "source-in";
            tctx.fillStyle = fill;
            tctx.fillRect(0, 0, px, px);
            iconTintCache.set(key, tile);
        }
        return tile;
    }

    const OFFLINE_RED = "#d32f2f";

    // Icon color: while tracking with distance lines enabled each receiver takes
    // its own hue (golden-angle by index) so receivers stay distinguishable. In
    // the single-device view the lines share this per-receiver hue, so a line
    // reads back to its receiver's icon; with several devices the lines are
    // per-device instead and this stays the receiver's own identity colour.
    // Otherwise an offline receiver is tinted red (matching its "(Offline)"
    // label) so a dead node stands out; otherwise the plain black glyph. The hue
    // tint is gated on an active tracking session because that is the only time
    // the distance-lines toggle is shown.
    function drawReceiverIcon(x, y, iconSize, offline) {
        let fill = null;
        if (circleToggle.checked && pollTrackActive) {
            fill = `hsl(${floorReceiverHue(x, y)}, 90%, 42%)`;
        } else if (offline) {
            fill = OFFLINE_RED;
        }
        if (fill) {
            const tinted = tintedBeacon(fill, iconSize);
            if (tinted) {
                ctx.drawImage(tinted, x - iconSize / 2, y - iconSize / 2, iconSize, iconSize);
                return;
            }
        }
        const base = getCachedImage("beacon.svg");
        if (base) {
            ctx.drawImage(base, x - iconSize / 2, y - iconSize / 2, iconSize, iconSize);
        }
    }

    // A rounded, filled pill with centered white text, clamped to the canvas
    // so it stays readable over whatever it covers. Sized in screen pixels
    // regardless of map zoom (every dimension divided by view.zoom, like the
    // grid labels): zooming in shrinks the pills relative to the map, so a dense
    // cluster of distances spreads out and stays legible as you zoom in.
    function drawLabelPill(text, cx, cy, hue, fillOverride) {
        const z = view.zoom || 1;
        ctx.font = `600 ${18 / z}px system-ui, sans-serif`;
        const padX = 8 / z;
        const height = 26 / z;
        const width = ctx.measureText(text).width + padX * 2;
        const x = Math.max(2, Math.min(canvas.width - width - 2, cx - width / 2));
        const y = Math.max(2, Math.min(canvas.height - height - 2, cy - height / 2));
        ctx.beginPath();
        if (ctx.roundRect) {
            ctx.roundRect(x, y, width, height, 8 / z);
        } else {
            ctx.rect(x, y, width, height);
        }
        ctx.fillStyle = fillOverride || `hsla(${hue}, 85%, 30%, 0.92)`;
        ctx.fill();
        ctx.fillStyle = "#ffffff";
        ctx.fillText(text, x + padX, y + height - 8 / z);
        return { x, y, width, height };
    }

    // A zone's display colour: a manually-picked colour (zone.color) if set,
    // else a unique, stable auto colour (golden-angle by the zone's order among
    // the floor's zones). The map canvas and the sidebar header share this so
    // they always agree.
    function zoneDisplayColor(zone, index) {
        const c = zone && zone.color;
        if (typeof c === "string" && c) return c;
        return `hsl(${Math.round((index * 137.508) % 360)}, 68%, 60%)`;
    }
    function hslToHex(h, s, l) {
        s /= 100; l /= 100;
        const k = n => (n + h / 30) % 12;
        const a = s * Math.min(l, 1 - l);
        const f = n => l - a * Math.max(-1, Math.min(k(n) - 3, 9 - k(n), 1));
        const to = x => Math.round(255 * x).toString(16).padStart(2, "0");
        return `#${to(f(0))}${to(f(8))}${to(f(4))}`;
    }
    // Any zone colour we emit (hex or hsl) -> "#rrggbb" for <input type=color>.
    function colorToHex(color) {
        color = String(color || "");
        let m = /^#([0-9a-f]{6})$/i.exec(color);
        if (m) return "#" + m[1].toLowerCase();
        m = /^#([0-9a-f]{3})$/i.exec(color);
        if (m) return "#" + m[1].split("").map(c => c + c).join("").toLowerCase();
        m = /^hsl\(\s*([\d.]+)[,\s]+([\d.]+)%[,\s]+([\d.]+)%/i.exec(color);
        if (m) return hslToHex(+m[1], +m[2], +m[3]);
        return "#888888";
    }
    // Any zone colour -> a safe translucent rgba/hsla for a CSS overlay (only
    // recognised formats pass through, so a hand-edited colour can't inject CSS).
    function colorToTranslucent(color, alpha) {
        color = String(color || "");
        let m = /^#([0-9a-f]{6})$/i.exec(color);
        if (m) { const h = m[1]; return `rgba(${parseInt(h.slice(0,2),16)}, ${parseInt(h.slice(2,4),16)}, ${parseInt(h.slice(4,6),16)}, ${alpha})`; }
        m = /^#([0-9a-f]{3})$/i.exec(color);
        if (m) { const h = m[1]; return `rgba(${parseInt(h[0]+h[0],16)}, ${parseInt(h[1]+h[1],16)}, ${parseInt(h[2]+h[2],16)}, ${alpha})`; }
        m = /^hsl\(\s*([\d.]+)[,\s]+([\d.]+)%[,\s]+([\d.]+)%/i.exec(color);
        if (m) return `hsla(${m[1]}, ${m[2]}%, ${m[3]}%, ${alpha})`;
        return "";
    }
    // Hue (0-359) of a "#rrggbb", then of any zone colour (hex or hsl).
    function hexToHue(hex) {
        const m = /^#([0-9a-f]{6})$/i.exec(hex || "");
        if (!m) return 0;
        const r = parseInt(m[1].slice(0, 2), 16) / 255, g = parseInt(m[1].slice(2, 4), 16) / 255, b = parseInt(m[1].slice(4, 6), 16) / 255;
        const max = Math.max(r, g, b), min = Math.min(r, g, b), d = max - min;
        if (d === 0) return 0;
        let h;
        if (max === r) h = ((g - b) / d) % 6;
        else if (max === g) h = (b - r) / d + 2;
        else h = (r - g) / d + 4;
        h = Math.round(h * 60);
        return (h + 360) % 360;
    }
    function colorToHue(color) { return hexToHue(colorToHex(color)); }

    // How a sub-zone is drawn. Sub-zones are ALWAYS coloured, and every sub-zone
    // within the same parent zone gets a DISTINCT colour. When the parent zone is
    // coloured, the siblings are different SHADES of the zone's own hue (same
    // hue, spread across lightness) so they read as belonging to the room while
    // staying distinct from each other; at double the baseline opacity.
    // Otherwise (parent uncoloured or orphaned) the siblings are spaced by the
    // golden angle at the light baseline opacity.
    function subZoneRenderColor(sub, floor) {
        const zones = (floor && floor.zones) || [];
        const subs = (floor && floor.subzones) || [];
        const pid = sub && sub.parent;
        const siblings = subs.filter(s => s && s.parent === pid);
        const n = siblings.length || 1;
        const si = Math.max(0, siblings.indexOf(sub));
        const pi = zones.findIndex(z => (z.zone_id || z.entity_id) === pid);
        if (pi >= 0 && !zones[pi].uncolored) {
            const hue = colorToHue(zoneDisplayColor(zones[pi], pi)); // the zone's own hue
            // Distinct shade per sibling: lightness fanned across 30%..62% (darker
            // + more saturated than the zone's faint tint, so each stands out).
            const light = n > 1 ? Math.round(30 + (si / (n - 1)) * 32) : 44;
            return { color: `hsl(${hue}, 80%, ${light}%)`, alpha: 0.44 };
        }
        const hue = Math.round((si * 137.508) % 360);
        return { color: `hsl(${hue}, 95%, 55%)`, alpha: 0.22 };
    }

    // A filled rounded pill with a name in an explicit colour, clamped to the
    // canvas. Used for zone/sub-zone name tags (pill = the shape's colour at
    // full opacity, text black).
    function drawColorPill(text, cx, cy, bgColor, textColor, fontPx) {
        if (!text) return;
        const fs = fontPx || 18;
        ctx.font = `700 ${fs}px system-ui, sans-serif`;
        const width = ctx.measureText(text).width + 20;
        const height = fs + 12;
        const x = Math.max(2, Math.min(canvas.width - width - 2, cx - width / 2));
        const y = Math.max(2, Math.min(canvas.height - height - 2, cy - height / 2));
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(x, y, width, height, height / 2);
        else ctx.rect(x, y, width, height);
        ctx.fillStyle = bgColor;
        ctx.fill();
        ctx.fillStyle = textColor;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(text, x + width / 2, y + height / 2 + 1);
        ctx.textAlign = "start";
        ctx.textBaseline = "alphabetic";
    }

    // Build a closed polygon path from points (caller then fills/strokes/clips).
    function tracePolygon(pts) {
        ctx.beginPath();
        ctx.moveTo(pts[0].x, pts[0].y);
        for (let p = 1; p < pts.length; p++) ctx.lineTo(pts[p].x, pts[p].y);
        ctx.closePath();
    }

    // Fill a polygon with grey diagonal hatching — the "no-go zone" look
    // (issue #60): dead space a tracker can't be in, distinct from a room's
    // flat colour tint. Lines are clipped to the polygon so they never bleed.
    function drawHatchedZone(pts) {
        const xs = pts.map(p => p.x), ys = pts.map(p => p.y);
        const minx = Math.min(...xs), maxx = Math.max(...xs);
        const miny = Math.min(...ys), maxy = Math.max(...ys);
        ctx.save();
        tracePolygon(pts);
        ctx.clip();
        // Faint grey wash so the area still reads as filled at a glance.
        ctx.globalAlpha = 0.15;
        ctx.fillStyle = "#616161";
        ctx.fill();
        // Diagonal hatch lines across the bounding box (clip keeps them inside).
        ctx.globalAlpha = 0.5;
        ctx.strokeStyle = "#616161";
        ctx.lineWidth = 2;
        const step = 24;
        ctx.beginPath();
        for (let d = miny - (maxx - minx); d <= maxy; d += step) {
            ctx.moveTo(minx, d);
            ctx.lineTo(maxx, d + (maxx - minx));
        }
        ctx.stroke();
        ctx.restore();
    }

    // The radii filtered to finite, positive circles — and, when a receiver is
    // focused, just that receiver's. Shared by the circle (solo) and line (multi)
    // distance overlays.
    function validRadii(circles) {
        let focusCoords = null;
        if (focusedReceiver) {
            const focusFloor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
            const focused = focusFloor && (focusFloor.receivers || []).find(r => r.entity_id === focusedReceiver);
            if (focused && focused.cords) focusCoords = focused.cords;
        }
        return circles.filter(c =>
            Array.isArray(c) && [c[0], c[1], c[2]].every(Number.isFinite) && c[2] > 0
            && (!focusCoords || (Math.abs(c[0] - focusCoords.x) < 0.5 && Math.abs(c[1] - focusCoords.y) < 0.5)));
    }

    // The measured distance for radius `r` (pixels) as a display string in the
    // active grid unit, or null when the floor has no scale set.
    function distanceLabel(r) {
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        const scale = floor && floor.scale;
        if (!scale) return null;
        const meters = r / scale;
        return gridUnit === "ft" ? `${(meters * 3.28084).toFixed(1)} ft` : `${meters.toFixed(1)} m`;
    }

    // Draw the distance circles/lines for every shown device and return the
    // per-receiver distance labels to draw later (so the receiver icons and then
    // the labels can be layered on top). Colour is per receiver when a single
    // device is shown (`solo` — each mark reads back to its receiver, matching
    // that receiver's icon) and per device otherwise (so the devices stay apart).
    //   Solo: the full trilateration picture — a thick line from the receiver to
    //   the tracker, then each receiver's measured distance as a circle (faint
    //   tint inside, receiver-coloured ring) drawn over the line so the ring's
    //   edge overlaps it.
    //   Multi: circles from several beacons pile into noise, so just a thin line
    //   from each beacon to the receivers hearing it.
    // Returns a Map: receiver coord key -> [{order, text, hue, x, y}].
    function drawDistanceMarks(entries, solo) {
        const labels = new Map();
        if (!circleToggle.checked) return labels;
        entries.forEach(([entKey, t]) => {
            if (!Array.isArray(t.circles)) return; // off-floor: no distance overlay
            const order = trackedDevices.indexOf(entKey);
            const valid = validRadii(t.circles);
            const hueOf = (c) => solo ? floorReceiverHue(c[0], c[1]) : deviceBaseHue(entKey);
            ctx.save();
            ctx.lineCap = "round";
            if (solo) {
                // Thick receiver -> tracker connectors first, so the circle rings
                // (next) overlap them at the edge.
                valid.forEach((c) => {
                    ctx.beginPath();
                    ctx.moveTo(t.x, t.y);
                    ctx.lineTo(c[0], c[1]);
                    ctx.strokeStyle = `hsla(${hueOf(c)}, 90%, 42%, 0.9)`;
                    ctx.lineWidth = 5;
                    ctx.stroke();
                });
                // Circles on top: faint tint inside, receiver-coloured ring.
                valid.forEach((c) => {
                    const hue = hueOf(c);
                    ctx.beginPath();
                    ctx.arc(c[0], c[1], c[2], 0, Math.PI * 2);
                    ctx.fillStyle = `hsla(${hue}, 95%, 55%, 0.10)`;
                    ctx.fill();
                    ctx.strokeStyle = `hsla(${hue}, 95%, 48%, 0.95)`;
                    ctx.lineWidth = 3;
                    ctx.stroke();
                });
            } else {
                valid.forEach((c) => {
                    ctx.beginPath();
                    ctx.moveTo(t.x, t.y);
                    ctx.lineTo(c[0], c[1]);
                    ctx.strokeStyle = `hsla(${hueOf(c)}, 90%, 50%, 0.55)`;
                    ctx.lineWidth = 2.5;
                    ctx.stroke();
                });
            }
            ctx.restore();
            valid.forEach((c) => {
                const text = distanceLabel(c[2]);
                if (!text) return;
                const key = `${Math.round(c[0])},${Math.round(c[1])}`;
                let arr = labels.get(key);
                if (!arr) { arr = []; labels.set(key, arr); }
                arr.push({ order, text, hue: hueOf(c), x: c[0], y: c[1] });
            });
        });
        return labels;
    }

    // Redraw the current floor's receiver icons so they sit on top of the
    // distance circles/lines (which were painted over the base render). Mirrors
    // drawElements' guards so a hidden/focused receiver behaves the same.
    function drawTrackedReceiversOnTop(iconSize) {
        if (!circleToggle.checked || receiversHidden()) return; // nothing drawn over them otherwise
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        if (!floor) return;
        (floor.receivers || []).forEach(r => {
            if (!r.cords) return;
            if (focusedReceiver && r.entity_id !== focusedReceiver) return;
            drawReceiverIcon(r.cords.x, r.cords.y, iconSize, isReceiverOffline(r.entity_id));
        });
    }

    // Draw each receiver's distance values, positioned by how many it has (a
    // receiver heard by several tracked beacons gets one pill per beacon):
    //   1-3 -> a vertical stack centred on the receiver;
    //   4   -> a 2x2 grid around it;
    //   5+  -> evenly spaced around it (pentagon at 5, hexagon at 6, ...).
    // Pills are ordered by the device's slot in the Tracking section (top / first
    // position = first tracked). Called after the receiver icons so values stay
    // readable on top.
    function drawDistanceLabels(labels) {
        // Offsets are in pill-sized units divided by view.zoom, so the cluster
        // stays the same tight on-screen size as the pills at any zoom. Every
        // arrangement is centred on (rx, ry) = the receiver.
        const z = view.zoom || 1;
        const STEP = 28 / z; // pill height (26) plus a hair of gap
        labels.forEach((arr) => {
            arr.sort((a, b) => a.order - b.order);
            const n = arr.length;
            const rx = arr[0].x, ry = arr[0].y;
            const place = (lab, cx, cy) => drawLabelPill(lab.text, cx, cy, lab.hue);
            if (n <= 3) {
                arr.forEach((lab, j) => place(lab, rx, ry + (j - (n - 1) / 2) * STEP));
            } else if (n === 4) {
                const dx = 34 / z, dy = STEP / 2;
                const offs = [[-dx, -dy], [dx, -dy], [-dx, dy], [dx, dy]]; // TL, TR, BL, BR
                arr.forEach((lab, j) => place(lab, rx + offs[j][0], ry + offs[j][1]));
            } else {
                // Snug ring, growing just enough with count to stay centred;
                // spaced a touch wider (25%) so 5+ pills stay legible.
                const R = 1.25 * Math.max(STEP, (n * 6) / z);
                arr.forEach((lab, j) => {
                    const ang = -Math.PI / 2 + (j / n) * Math.PI * 2; // first at top, clockwise
                    const c = Math.cos(ang), s = Math.sin(ang);
                    // Push the low pills (e.g. the pentagon's bottom pair) apart
                    // horizontally so they don't crowd together under the receiver.
                    const xSpread = s > 0.3 ? 1.45 : 1;
                    place(lab, rx + R * c * xSpread, ry + R * s);
                });
            }
        });
    }

    // =================================================================
    // Receiver-to-receiver distance overlay (Tracking column toggle)
    // =================================================================

    // The drawable receiver-to-receiver links for the floor on screen, from the
    // latest calibration solve: directional matrix rows merged per sorted pair,
    // kept only when both endpoints are placed here right now. Shared by the
    // overlay painter, the hit-tester (the neighbour icons the overlay draws
    // must be hittable), and the toggle's feedback toast — all three must agree
    // on what is on screen. Returns ALL links (no focus filter; consumers apply
    // it) plus whether a solve exists at all, so the toast can tell "no data"
    // from "data no longer matches the placed receivers".
    function receiverDistanceLinks() {
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        // The toggle lives in the Tracking column, which drawElements hides for
        // floors with fewer than three receivers — never paint an overlay whose
        // off-switch isn't reachable.
        if (!floor || (floor.receivers || []).length < 3) return { links: [], result: null };
        const result = selectedFloorResult(calibLastResults, SelMapName);
        const matrix = (result && result.matrix) || [];
        const bySlug = new Map((floor.receivers || [])
            .filter(r => r && r.cords && Number.isFinite(r.cords.x) && Number.isFinite(r.cords.y))
            .map(r => [r.entity_id, r.cords]));
        // Mount heights (m), for the live 3D truth below. null = not set.
        const heightBySlug = new Map((floor.receivers || [])
            .filter(r => r && r.entity_id)
            .map(r => [r.entity_id, Number.isFinite(r.height) ? r.height : null]));
        // Which detected distance the pill shows and the colour is judged on:
        // "calibrated" = the measured distance after the per-receiver correction
        // (residual error after calibration); "raw" = the uncorrected reading
        // (the sensor's own error). Both keep the real map distance as the
        // reference, so flipping the mode shows exactly what calibration did.
        const rawMode = recDistMode.value === "raw";
        const clampP = (v) => Math.max(-1, Math.min(1, v));
        const byPair = new Map(); // "a|b" (sorted) -> {a, b, cal:[...], raw:[...], psCal:[...], psRaw:[...], true_m}
        matrix.forEach(m => {
            if (!bySlug.has(m.tx) || !bySlug.has(m.rx)) return;
            if (!Number.isFinite(m.corrected_m) || !Number.isFinite(m.measured_m)
                || !Number.isFinite(m.true_m) || m.true_m <= 0) return;
            const [a, b] = [m.tx, m.rx].sort();
            let link = byPair.get(`${a}|${b}`);
            if (!link) { link = { a, b, cal: [], raw: [], psCal: [], psRaw: [], true_m: m.true_m }; byPair.set(`${a}|${b}`, link); }
            link.cal.push(m.corrected_m);
            link.raw.push(m.measured_m);
            // Per-direction error, kept separately: the rx-side correction is
            // baked into corrected_m but the tx-side bias is not, so the two
            // directions genuinely differ — colour must reflect the worse one,
            // or a one-sided anomaly averages toward green.
            link.psCal.push(clampP(m.corrected_m / m.true_m - 1));
            link.psRaw.push(clampP(m.measured_m / m.true_m - 1));
        });
        const avg = (arr) => arr.reduce((s, v) => s + v, 0) / arr.length;
        const worst = (arr) => arr.reduce((w, p) => Math.abs(p) > Math.abs(w) ? p : w, 0);
        let links = [];
        byPair.forEach(link => {
            const A = bySlug.get(link.a), B = bySlug.get(link.b);
            // The detected distance + its worst-direction error for the chosen
            // mode; the pill and colour both use these, so number and colour agree.
            const detected = rawMode ? avg(link.raw) : avg(link.cal);
            const worstP = rawMode ? worst(link.psRaw) : worst(link.psCal);
            // true_m was computed from the positions at SOLVE time. If an
            // endpoint has been moved since (compare against the live map
            // distance), the whole row is stale: judging the new geometry with
            // the old numbers would flag a placement change as a calibration
            // error. Such links are drawn neutral until the next solve.
            // Mount heights make the live truth 3D, matching the backend's
            // true_m — so setting or changing a height after a solve flags the
            // link stale (grey, "recalibrate") exactly like moving it would.
            let liveM = floor.scale
                ? Math.hypot(A.x - B.x, A.y - B.y) / floor.scale : null;
            const hA = heightBySlug.get(link.a), hB = heightBySlug.get(link.b);
            if (liveM !== null && Number.isFinite(hA) && Number.isFinite(hB)) {
                liveM = Math.hypot(liveM, hA - hB);
            }
            const stale = liveM !== null
                && Math.abs(liveM - link.true_m) > Math.max(0.1, 0.02 * link.true_m);
            // Colour, and the filter category taken FROM that same hue so the
            // filter matches the colour actually on the map (and in the
            // calibration table, which shares this ramp): the green band is the
            // perceptually-green hue range ~90–150 (about ±25% error), warmer
            // than that reads red (measures long), cooler reads blue (measures
            // short). A stale link is grey — it carries no calibration colour.
            const hue = 240 - (worstP + 1) * 120;
            const cat = stale ? "stale" : hue < 90 ? "red" : hue > 150 ? "blue" : "green";
            links.push({
                a: link.a, b: link.b, A, B, detected, cat,
                trueM: link.true_m, liveM, stale, hue,
            });
        });
        // How many links the floor's calibration actually yields, before the
        // display filters below — lets the toast tell "no data" / "data no
        // longer matches the receivers" from "no links of the chosen colour".
        const matchedCount = links.length;
        // Colour filter: keep only links of the selected calibration colour
        // ("offcolour" = red or blue, i.e. every inaccurate link). Applied
        // before the closest-links limit so, e.g., "red + closest 2" means the
        // two nearest RED links, not the reds among the two nearest of any
        // colour. Stale (grey) links have no colour, so any filter hides them.
        const colorSel = recDistColor.value;
        if (colorSel !== "all") {
            links = links.filter(l => !l.stale && (
                colorSel === "offcolour" ? (l.cat === "red" || l.cat === "blue") : l.cat === colorSel));
        }
        // Closest-links limit: keep a link only when one of its endpoints
        // counts the other among its K nearest neighbours (by current map
        // distance), so each receiver contributes its K shortest lines and no
        // receiver is orphaned by a stricter mutual-K rule. 0 = no limit.
        const k = Number(recDistCount.value) || 0;
        if (k > 0) {
            const byReceiver = new Map();
            links.forEach(l => {
                [l.a, l.b].forEach(id => {
                    if (!byReceiver.has(id)) byReceiver.set(id, []);
                    byReceiver.get(id).push(l);
                });
            });
            const keep = new Set();
            byReceiver.forEach(arr => {
                arr.sort((x, y) =>
                    (x.liveM !== null ? x.liveM : x.trueM) - (y.liveM !== null ? y.liveM : y.trueM));
                arr.slice(0, k).forEach(l => keep.add(l));
            });
            links = links.filter(l => keep.has(l));
        }
        return { links, result, matchedCount };
    }

    // Every pair of receivers that measure each other, as a line with a pill at
    // its middle: "measured-after-correction (real map distance)". The data is
    // the latest calibration solve for this floor. Line and pill take the
    // calibration table's error colour (blue = measures short, green =
    // accurate, red = long) so a bad receiver stands out at a glance; a link
    // whose endpoint moved since the solve is grey and dashed instead, showing
    // the live map distance without passing a stale judgement. When a receiver
    // is focused (map or sidebar click) only its links are shown — its
    // immediate neighbours' icons are then drawn here, since drawElements hides
    // every other receiver while one is focused, and a line needs both
    // endpoints visible. Called at the end of drawElements so the lines sit on
    // top of the base render (tracking overlays still paint above).
    // The links currently on screen. A single-link highlight (clicked line or
    // pill) wins over a focused receiver, which wins over "show all"; a
    // highlight whose link no longer exists (closest-count changed, a receiver
    // moved out) is reconciled back to "show all". Shared by the painter and
    // the line/pill hit-test so a link is clickable exactly where it is drawn.
    function shownRecDistLinks() {
        if (!recDistToggle.checked || receiversHidden()) return [];
        const all = receiverDistanceLinks().links;
        if (focusedRecDistLink && !all.some(l => `${l.a}|${l.b}` === focusedRecDistLink)) {
            focusedRecDistLink = null;
        }
        if (focusedRecDistLink) return all.filter(l => `${l.a}|${l.b}` === focusedRecDistLink);
        if (focusedReceiver) return all.filter(l => l.a === focusedReceiver || l.b === focusedReceiver);
        return all;
    }

    const RECDIST_STALE = "hsla(0, 0%, 42%, 0.92)";
    function drawReceiverDistances() {
        recDistDrawn = [];
        // The colour legend tracks the overlay exactly: hidden unless we draw at
        // least one link below (so it's gone when the toggle is off, no floor,
        // off-floor, or the data doesn't match the placed receivers).
        if (recDistLegend) recDistLegend.style.display = "none";
        if (!recDistToggle.checked || receiversHidden()) return;
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        const links = shownRecDistLinks();
        if (!links.length) return;
        if (recDistLegend) recDistLegend.style.display = "";
        const fmt = (meters) => gridUnit === "ft"
            ? `${(meters * 3.28084).toFixed(1)} ft` : `${meters.toFixed(1)} m`;
        // While actively hovering a line or a receiver, the link(s) being
        // inspected stay full strength and every other line dims to 10% so the
        // hovered path stands out of a dense mesh. A hovered receiver lights up
        // all of its links; a hovered line just itself. No hover -> no dimming.
        const hoverKeys = hoveredRecDistLink
            ? new Set([hoveredRecDistLink])
            : hoveredReceiver
                ? new Set(links.filter(l => l.a === hoveredReceiver || l.b === hoveredReceiver)
                    .map(l => `${l.a}|${l.b}`))
                : null;
        const dimming = !!(hoverKeys && hoverKeys.size);
        ctx.save();
        ctx.lineCap = "round";
        links.forEach(l => {
            const key = `${l.a}|${l.b}`;
            const highlighted = focusedRecDistLink === key;
            const active = !dimming || hoverKeys.has(key);
            const alpha = active ? (l.stale ? 0.8 : 0.85) : 0.1;
            // A white casing under a highlighted line lifts it off the map art.
            if (highlighted) {
                ctx.beginPath();
                ctx.moveTo(l.A.x, l.A.y);
                ctx.lineTo(l.B.x, l.B.y);
                ctx.setLineDash([]);
                ctx.strokeStyle = `rgba(255, 255, 255, ${active ? 0.9 : 0.1})`;
                ctx.lineWidth = 11;
                ctx.stroke();
            }
            ctx.beginPath();
            ctx.moveTo(l.A.x, l.A.y);
            ctx.lineTo(l.B.x, l.B.y);
            ctx.setLineDash(l.stale ? [10, 10] : []);
            ctx.strokeStyle = l.stale ? `hsla(0, 0%, 45%, ${alpha})` : `hsla(${l.hue}, 80%, 45%, ${alpha})`;
            ctx.lineWidth = highlighted ? 7 : 4;
            ctx.stroke();
        });
        ctx.restore();
        // Icons above the lines, for every line endpoint (this is what brings a
        // focused receiver's neighbours back on screen). Endpoint names follow
        // the same hover rule as drawElements, which skips non-focused
        // receivers entirely while one is focused.
        const endpoints = new Set();
        links.forEach(l => { endpoints.add(l.a); endpoints.add(l.b); });
        const iconSize = mapIconSize();
        ((floor && floor.receivers) || []).forEach(r => {
            if (!r.cords || !endpoints.has(r.entity_id)) return;
            const recOffline = isReceiverOffline(r.entity_id);
            drawReceiverIcon(r.cords.x, r.cords.y, iconSize, recOffline);
            if (r.entity_id === hoveredReceiver && r.entity_id !== focusedReceiver) {
                let labelY = r.cords.y - iconSize / 2 - 8;
                if (labelY < 24) labelY = r.cords.y + iconSize / 2 + 24;
                drawCenteredLabel((recOffline ? "(Offline) " : "") + r.entity_id, r.cords.x, labelY,
                    "600 22px system-ui, sans-serif", recOffline ? OFFLINE_RED : "#111111");
            }
        });
        // Pills are details-on-demand: on a dense floor the full set of labels
        // is unreadable, so a link shows its distance pill only when it's the
        // one being inspected — hovered (line or either endpoint), isolated
        // (focusedRecDistLink), or belonging to a focused receiver. The lines
        // themselves always carry the colour, which is the at-a-glance signal.
        // Pills last so the values stay readable over lines and icons; stale
        // links show the LIVE map distance in a neutral grey pill. Each line is
        // recorded for the hit-test, with its pill rect only when one was drawn.
        const focusedReceiverPills = !!focusedReceiver;
        links.forEach(l => {
            const key = `${l.a}|${l.b}`;
            const showPill = focusedReceiverPills
                || key === focusedRecDistLink
                || key === hoveredRecDistLink
                || (hoveredReceiver && (l.a === hoveredReceiver || l.b === hoveredReceiver));
            let pill = null;
            if (showPill) {
                const mx = (l.A.x + l.B.x) / 2, my = (l.A.y + l.B.y) / 2;
                pill = l.stale
                    ? drawLabelPill(`${fmt(l.detected)} (${fmt(l.liveM)}) — recalibrate`, mx, my, 0, RECDIST_STALE)
                    : drawLabelPill(`${fmt(l.detected)} (${fmt(l.trueM)})`, mx, my, l.hue);
            }
            recDistDrawn.push({ key, A: l.A, B: l.B, pill });
        });
    }

    // Distance from point p to segment a-b (world pixels).
    function distToSegment(p, a, b) {
        const vx = b.x - a.x, vy = b.y - a.y;
        const len2 = vx * vx + vy * vy;
        let t = len2 ? ((p.x - a.x) * vx + (p.y - a.y) * vy) / len2 : 0;
        t = Math.max(0, Math.min(1, t));
        return Math.hypot(a.x + t * vx - p.x, a.y + t * vy - p.y);
    }

    // The receiver-distance link ("a|b") under the cursor, or null. Tests the
    // exact rects drawReceiverDistances recorded, so a link is hittable exactly
    // where it is drawn: pills first (they paint on top), then the nearest line
    // within a small slack.
    function hitRecDistLinkAt(pos) {
        if (!recDistToggle.checked || receiversHidden()) return null;
        for (let i = recDistDrawn.length - 1; i >= 0; i--) {
            const d = recDistDrawn[i];
            if (d.pill && pos.x >= d.pill.x && pos.x <= d.pill.x + d.pill.width
                && pos.y >= d.pill.y && pos.y <= d.pill.y + d.pill.height) return d.key;
        }
        let best = null, bestDist = canvas.width * 0.008 + 6; // ~22 world px slack
        recDistDrawn.forEach(d => {
            const dist = distToSegment(pos, d.A, d.B);
            if (dist <= bestDist) { bestDist = dist; best = d.key; }
        });
        return best;
    }

    // =================================================================
    // Trace path (the route taken during the active tracking session)
    // =================================================================

    // Fixes recorded since the session started, per tracked device, each in its
    // own floor's pixel space: entKey -> [{x, y, floor}, ...]. Recorded
    // regardless of the toggle so switching it on mid-session shows the whole
    // path; cleared when a session starts.
    const tracePointsByDevice = new Map();
    const TRACE_MAX_POINTS = 5000; // oldest dropped beyond this, per device

    function recordTracePoint(entKey, x, y, floor) {
        if (!Number.isFinite(x) || !Number.isFinite(y)) return;
        let pts = tracePointsByDevice.get(entKey);
        if (!pts) { pts = []; tracePointsByDevice.set(entKey, pts); }
        const last = pts[pts.length - 1];
        // Skip sub-pixel moves so an idle device doesn't burn the point budget.
        if (last && last.floor === floor && Math.hypot(x - last.x, y - last.y) < 1) return;
        pts.push({ x, y, floor });
        if (pts.length > TRACE_MAX_POINTS) pts.shift();
    }

    // The polyline through one device's fixes, faded by recency (newest
    // brightest) so the direction of travel is readable, drawn in that device's
    // colour (`baseHue`). Only fixes belonging to the floor on screen are drawn
    // — an off-floor stretch breaks the line rather than connecting two
    // coordinates from different pixel spaces (a missing floor is treated as the
    // current one, like the tracking loop does). `points` is the device's trace
    // array; drawTrackOverlay calls this per tracked device.
    function drawTracePath(points, baseHue) {
        if (!traceToggle.checked || !Array.isArray(points) || points.length === 0) return;
        const tracePoints = points;
        const onFloor = (p) => !p.floor || sameFloorName(p.floor, SelMapName);
        // Segments between consecutive fixes with both ends on this floor.
        const segs = [];
        for (let i = 1; i < tracePoints.length; i++) {
            const a = tracePoints[i - 1], b = tracePoints[i];
            if (onFloor(a) && onFloor(b)) segs.push([a, b, i]);
        }
        ctx.save();
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        if (segs.length) {
            // Casing pass: one dark stroke under the whole path so the colored
            // line stays readable over map art, circle fills, and labels.
            // moveTo only where the previous segment isn't adjacent, so joints
            // stay inside one subpath and don't double-composite into beads.
            ctx.beginPath();
            let prev = -2;
            segs.forEach(([a, b, i]) => {
                if (i !== prev + 1) ctx.moveTo(a.x, a.y);
                ctx.lineTo(b.x, b.y);
                prev = i;
            });
            ctx.strokeStyle = "rgba(15, 15, 20, 0.55)";
            ctx.lineWidth = 7;
            ctx.stroke();
            // Colored pass in a few recency buckets: one stroke per alpha level
            // instead of per segment, so long traces stay cheap to repaint.
            const BUCKETS = 8;
            const denom = Math.max(tracePoints.length - 1, 1);
            const bucketOf = (i) => Math.min(BUCKETS - 1, Math.floor(((i - 1) / denom) * BUCKETS));
            for (let bkt = 0; bkt < BUCKETS; bkt++) {
                ctx.beginPath();
                let any = false;
                prev = -2;
                segs.forEach(([a, b, i]) => {
                    if (bucketOf(i) !== bkt) return;
                    if (i !== prev + 1) ctx.moveTo(a.x, a.y);
                    ctx.lineTo(b.x, b.y);
                    prev = i;
                    any = true;
                });
                if (any) {
                    ctx.strokeStyle = `hsla(${baseHue}, 95%, 60%, ${(0.25 + 0.7 * ((bkt + 1) / BUCKETS)).toFixed(3)})`;
                    ctx.lineWidth = 3.5;
                    ctx.stroke();
                }
            }
        }
        // Session-start marker so the path's origin is readable.
        const first = tracePoints[0];
        if (onFloor(first)) {
            ctx.beginPath();
            ctx.arc(first.x, first.y, 7, 0, Math.PI * 2);
            ctx.fillStyle = "rgba(15, 15, 20, 0.55)";
            ctx.fill();
            ctx.beginPath();
            ctx.arc(first.x, first.y, 4, 0, Math.PI * 2);
            ctx.fillStyle = `hsl(${baseHue}, 95%, 60%)`;
            ctx.fill();
        }
        ctx.restore();
    }

    // =================================================================
    // Position history — replaying where a device has been
    // =================================================================
    // The "Trace path" overlay above only knows this browser session. This one
    // reads /api/bps/history, which the integration keeps on disk, so it
    // survives a reload, a restart, and being away from the tab entirely.
    //
    // Points arrive in METRES in their own floor's frame (plus the scale that
    // was in force when they were recorded); they are projected here with the
    // CURRENT floor's scale, so re-exporting a floor plan at a different
    // resolution does not move the past.
    // `var`, not const: redrawAll() lives near the top of this closure and can
    // fire (via selectExistingMap) before these declarations have run. A var is
    // hoisted as undefined, so the overlay simply no-ops until the block below
    // has initialised, where a const would throw on the temporal-dead-zone read.
    var historyReady = false;
    const historyToggle = document.getElementById("historyToggle");
    const historyBar = document.getElementById("historyBar");
    const historyDeviceSel = document.getElementById("historyDevice");
    const historySpanSel = document.getElementById("historySpan");
    const historyAtInput = document.getElementById("historyAt");
    const historySlider = document.getElementById("historySlider");
    const historyZoneCanvas = document.getElementById("historyZones");
    let historyHoverX = null;   // pointer position within the band (css px), or null
    let historySliderDriving = false;  // true while the slider's own handler renders
    const historyStamp = document.getElementById("historyStamp");
    const historyStatus = document.getElementById("historyStatus");
    const historyPlayBtn = document.getElementById("historyPlay");
    const historyRateSel = document.getElementById("historyRate");
    const historyLiveBtn = document.getElementById("historyLive");

    // On unless explicitly switched off. Unlike the other overlay toggles this
    // one defaults to SHOWN: the scrubber is a standing map control, and the
    // switch exists to get it out of the way rather than to opt into it. A
    // missing element (older cached index.html) also reads as shown.
    const historyOn = () => !historyToggle || historyToggle.checked;

    const HISTORY_REFRESH_MS = 5000;   // while latched to Live
    const HISTORY_MAX_POINTS = 3000;   // server decimates to this, spanning the window
    // gap values from the backend: both break the drawn line, but only DROPOUT
    // means nothing was recorded across the interval. A floor change breaks the
    // line (different pixel frame) while the record stays continuous, so the
    // room band must not punch a hole there.
    const HISTORY_GAP_DROPOUT = 2;
    // The scrubbed marker draws the device's tracker icon at this fraction of
    // the live icon's size, so a past position is never mistaken for the
    // present one when both are on screen during a tracking session.
    const HISTORY_MARKER_SCALE = 0.7;

    const historyState = {
        ent: null,
        data: null,      // last /api/bps/history response for `ent`
        idx: 0,          // slider position (index into data.t)
        live: true,      // follow the newest fix
        playing: false,
        anchor: null,    // seconds; centre of the window when not live
        seq: 0,          // in-flight guard: only the newest response is applied
        loading: false,
        retention: null, // server's configured max_age, for the span options
    };

    // Colour for the replayed device. deviceBaseHue only knows devices being
    // tracked in THIS tab and returns hue 0 (red) for everything else - which
    // on a fresh page load is every device with a history. Fall back to a hash
    // of the name so the colour is at least stable and per-device.
    function historyHue(ent) {
        if (!ent) return 0;
        if (trackedDevices.indexOf(ent) >= 0) return deviceBaseHue(ent);
        let h = 0;
        for (let i = 0; i < ent.length; i++) h = (h * 31 + ent.charCodeAt(i)) % 360;
        return Math.round((h * GOLDEN_ANGLE) % 360);
    }

    // --- time helpers --------------------------------------------------------
    // `datetime-local` speaks LOCAL wall-clock with no zone, so both directions
    // have to go through the Date constructor rather than toISOString (which
    // would silently shift the picker by the UTC offset).
    function historyToLocalInput(ts) {
        const d = new Date(ts * 1000);
        const p = (n) => String(n).padStart(2, "0");
        return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}` +
               `T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    }
    function historyFromLocalInput(value) {
        if (!value) return null;
        const ms = new Date(value).getTime();
        return Number.isFinite(ms) ? ms / 1000 : null;
    }
    function historyStampText(ts) {
        const d = new Date(ts * 1000);
        const p = (n) => String(n).padStart(2, "0");
        const today = new Date();
        const sameDay = d.getFullYear() === today.getFullYear()
            && d.getMonth() === today.getMonth() && d.getDate() === today.getDate();
        const clock = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
        return sameDay ? clock : `${p(d.getMonth() + 1)}-${p(d.getDate())} ${clock}`;
    }
    function historyAgeText(secs) {
        if (!Number.isFinite(secs) || secs < 0) return "";
        if (secs < 60) return `${Math.round(secs)}s ago`;
        if (secs < 3600) return `${Math.round(secs / 60)}m ago`;
        if (secs < 86400) return `${(secs / 3600).toFixed(1)}h ago`;
        return `${(secs / 86400).toFixed(1)}d ago`;
    }

    // Index of the last point at or before `ts` (binary search — the arrays can
    // hold thousands of points and this runs on every playback frame).
    function historyIndexAt(ts) {
        const t = historyState.data && historyState.data.t;
        if (!t || !t.length) return 0;
        let lo = 0, hi = t.length - 1;
        if (ts <= t[0]) return 0;
        if (ts >= t[hi]) return hi;
        while (lo < hi) {
            const mid = (lo + hi + 1) >> 1;
            if (t[mid] <= ts) lo = mid; else hi = mid - 1;
        }
        return lo;
    }

    // --- loading -------------------------------------------------------------
    function historySpanSecs() {
        const v = parseFloat(historySpanSel && historySpanSel.value);
        return Number.isFinite(v) && v > 0 ? v : 3600;
    }

    // Hide span options the server will not have data for: offering "Last 7
    // days" against a 6 h retention just produces an empty-looking scrubber.
    function historyApplyRetention(maxAge) {
        historyState.retention = maxAge;
        if (!historySpanSel || !Number.isFinite(maxAge) || maxAge <= 0) return;
        // Keep every option up to the retention PLUS the first one past it,
        // so "show me the whole record" is always one click away. Hiding
        // everything longer than the window meant a 12 h retention offered
        // nothing above 6 h — half the record unreachable in one view.
        const opts = [...historySpanSel.options];
        let firstOver = null;
        opts.forEach(opt => {
            const secs = parseFloat(opt.value);
            if (secs > maxAge && firstOver === null) firstOver = opt.value;
        });
        let widest = null;
        opts.forEach(opt => {
            const secs = parseFloat(opt.value);
            const usable = secs <= maxAge || opt.value === firstOver;
            opt.hidden = !usable && opt.value !== historySpanSel.value;
            if (usable) widest = opt.value;
        });
        if (widest && historySpanSel.selectedOptions[0]
            && historySpanSel.selectedOptions[0].hidden) {
            historySpanSel.value = widest;
        }
    }

    async function historyLoadDevices() {
        if (!historyDeviceSel) return;
        let index = null;
        try {
            const res = await bpsFetch("/api/bps/history");
            if (res.ok) index = await res.json();
        } catch (e) { /* keep whatever the picker already offers */ }
        if (index && index.config) historyApplyRetention(index.config.max_age);
        // Devices with something recorded, plus anything currently tracked (so a
        // freshly added device is selectable before its first point lands).
        const recorded = (index && Array.isArray(index.trackers) ? index.trackers : [])
            .map(t => t.ent).filter(Boolean);
        const names = [...new Set([...recorded, ...trackedDevices])];
        const wanted = historyState.ent
            || (activeDevice && names.includes(activeDevice) ? activeDevice : null)
            || names[0] || null;
        historyDeviceSel.innerHTML = "";
        names.forEach(name => {
            const opt = document.createElement("option");
            opt.value = name;
            opt.textContent = name;
            historyDeviceSel.appendChild(opt);
        });
        if (names.length === 0) {
            const opt = document.createElement("option");
            opt.value = "";
            opt.textContent = "No recorded devices";
            historyDeviceSel.appendChild(opt);
        }
        const prevEnt = historyState.ent;
        historyState.ent = names.includes(wanted) ? wanted : (names[0] || null);
        historyDeviceSel.value = historyState.ent || "";
        // The picker just moved itself off the device whose window is on screen
        // - it stopped being tracked before recording anything, or its last
        // point aged out of the index. Drop that window so the caller's
        // `!historyState.data` reload fires, instead of leaving the bar and the
        // trail describing a device the picker no longer names.
        if (prevEnt && historyState.ent !== prevEnt) {
            historyState.data = null;
            historyState.idx = 0;
        }
    }

    // Point the scrubber at a device the user just picked - a legend row, or a
    // beacon on the map. Only while History is open: clicking a beacon should
    // not start loading a movement record nobody asked to see.
    //
    // The historyReady guard has to come FIRST and short-circuit: this is
    // called from setActiveDevice, which runs while tracked devices are
    // restored on load - before the consts below this point in the closure
    // exist, so evaluating historyOn() there would throw on the dead zone.
    function historyFollowDevice(ent) {
        if (!historyReady || !historyOn() || !ent) return;
        if (historyState.ent === ent) return;   // re-click / focus toggle-off
        if (historyDeviceSel) {
            // The index is re-polled every ~30 s, so a device tracked seconds
            // ago may not be an option yet; add it rather than silently fail
            // to select it (a <select> drops an assignment it has no option for).
            const opts = [...historyDeviceSel.options];
            const placeholder = opts.find(o => !o.value);
            if (placeholder) placeholder.remove();
            if (!opts.some(o => o.value === ent)) {
                const opt = document.createElement("option");
                opt.value = ent;
                opt.textContent = ent;
                historyDeviceSel.appendChild(opt);
            }
            historyDeviceSel.value = ent;
        }
        historyState.ent = ent;
        historyState.data = null;               // the old device's trail is not this one's
        historyState.idx = 0;
        historyStopPlayback();
        // Repaint NOW rather than when the fetch lands: otherwise the previous
        // device's trail stays on the map for the whole round trip, and stays
        // there for good if the request fails.
        if (img.naturalWidth > 0) redrawAll();
        historyLoad();
    }

    // Resolves to true when this call actually applied a window (callers that
    // then move the cursor must not act on a failed or superseded load).
    async function historyLoad() {
        // Hidden: nothing to draw and nothing worth fetching. Return without
        // touching state - the window is restored wholesale when it comes back.
        if (!historyOn()) return false;
        if (!historyState.ent) {
            // Nothing selected: drop the previous device's window rather than
            // keep drawing its trail under a picker that no longer names it.
            historyState.data = null;
            historyState.idx = 0;
            historyRender();
            if (img.naturalWidth > 0) redrawAll();
            return false;
        }
        const span = historySpanSecs();
        const now = Date.now() / 1000;
        // Live follows the newest fix; otherwise the window is CENTRED on the
        // moment being looked at, which is what "see movements around that
        // time" means — clamped so asking for a recent moment doesn't waste
        // half the window on the future. The isFinite guard is load-bearing:
        // `null + span / 2` is a number (0 + span/2), which would silently ask
        // for a window near the epoch instead of failing.
        const anchor = Number.isFinite(historyState.anchor) ? historyState.anchor : now;
        const to = historyState.live ? now : Math.min(now, anchor + span / 2);
        const from = to - span;
        const seq = ++historyState.seq;
        historyState.loading = true;
        let data = null;
        try {
            const res = await bpsFetch(`/api/bps/history?entity=${encodeURIComponent(historyState.ent)}`
                + `&from=${from.toFixed(0)}&to=${to.toFixed(0)}&max_points=${HISTORY_MAX_POINTS}`);
            if (res.ok) data = await res.json();
        } catch (e) { /* leave the previous window on screen */ }
        // A slower earlier request must not overwrite a newer one's result.
        if (seq !== historyState.seq) return false;
        historyState.loading = false;
        if (!data) {
            if (historyStatus) historyStatus.textContent = "Could not load history.";
            return false;
        }
        if (data.config) historyApplyRetention(data.config.max_age);
        const wasLive = historyState.live;
        const prevTime = historyState.data && historyState.data.t
            && historyState.data.t[historyState.idx];
        historyState.data = data;
        if (wasLive) {
            historyState.idx = Math.max(0, (data.count || 0) - 1);
        } else if (Number.isFinite(prevTime)) {
            // Keep pointing at the same MOMENT across a reload, not the same
            // index — decimation changes what index N means.
            historyState.idx = historyIndexAt(prevTime);
        } else if (Number.isFinite(historyState.anchor)) {
            // Scrubbed back, but with no previous window to carry a moment
            // from: a device switch cleared it. Land on the moment under
            // review — the window was loaded centred on it. Otherwise clicking
            // a second device to see where IT was at 14:05 silently shows you
            // 14:35 (the end of a window centred on 14:05) and says nothing.
            historyState.idx = historyIndexAt(historyState.anchor);
        } else {
            historyState.idx = Math.max(0, (data.count || 0) - 1);
        }
        historyRender();
        if (img.naturalWidth > 0) redrawAll();
        return true;
    }

    // --- rendering the bar ---------------------------------------------------
    function historyRender() {
        if (!historyBar) return;
        const data = historyState.data;
        const count = data && data.count ? data.count : 0;
        // Writing the value back while the user is dragging or keying the
        // slider snaps the thumb to the nearest recorded point on every event,
        // which parks it at the edge of a dropout and makes it impossible to
        // key across one. Playback, Live and click-to-seek still move it.
        if (historySlider && !historySliderDriving) {
            // Linear in TIME, not in index: a 10-minute gap has to read as ten
            // minutes of travel, and the room band below only lines up with the
            // thumb if both use the same scale. step="any" so the whole window
            // is reachable whatever its length.
            const first = count ? data.t[0] : 0;
            const last = count ? data.t[count - 1] : 0;
            historySlider.min = String(first);
            historySlider.max = String(last > first ? last : first + 1);
            historySlider.disabled = count < 2;
            const at = count ? data.t[Math.min(historyState.idx, count - 1)] : 0;
            historySlider.value = String(at);
        }
        if (historyLiveBtn) historyLiveBtn.classList.toggle("is-live", historyState.live);
        if (historyPlayBtn) historyPlayBtn.textContent = historyState.playing ? "❚❚" : "▶";
        drawHistoryZoneBand();
        if (!count) {
            if (historyStamp) historyStamp.textContent = "—";
            if (historyStatus) {
                historyStatus.textContent = historyState.ent
                    ? "Nothing recorded in this window."
                    : "No device selected.";
            }
            return;
        }
        const ts = data.t[Math.min(historyState.idx, count - 1)];
        if (historyStamp) historyStamp.textContent = historyStampText(ts);
        // Only update the picker when the user isn't typing in it.
        if (historyAtInput && document.activeElement !== historyAtInput) {
            historyAtInput.value = historyToLocalInput(ts);
        }
        const floorName = data.floors[data.f[Math.min(historyState.idx, count - 1)]] || "";
        const zoneName = (data.zones && data.zones[data.z ? data.z[Math.min(historyState.idx, count - 1)] : 0]) || "";
        const parts = [
            zoneName || null,          // the room at the cursor, when recorded
            `${count} point${count === 1 ? "" : "s"}`,
            historyAgeText((data.now || Date.now() / 1000) - ts),
        ];
        if (data.stride > 1) parts.push(`1 in ${data.stride} shown`);
        // Pointer over the room band: report the moment under it instead. This
        // lives here so every repaint keeps it, including the Live poll.
        const hoverTs = historyHoverTime();
        if (hoverTs !== null) {
            const room = historyRoomAt(hoverTs);
            const label = room === null ? "not recorded" : (room || "unknown room");
            if (historyStatus) {
                historyStatus.textContent = `${label} at ${historyStampText(hoverTs)}`;
            }
            return;
        }
        // The bar is always on screen, so it is the first thing seen on a fresh
        // panel - before any floor is chosen. Complaining that the fix is "not
        // this floor" or that "this floor has no scale" is nonsense there, so
        // say the one useful thing instead: pick a floor.
        if (!SelMapName) {
            parts.push("select a floor to draw the trail");
        } else {
            if (floorName && !sameFloorName(floorName, SelMapName)) {
                // "\u0000...": a floor deleted since (floorEditRenameLocal).
                parts.push(`on ${floorName.startsWith("\u0000") ? "a deleted floor" : floorName} — not this floor`);
            }
            if (!(currentFloor() || {}).scale) {
                parts.push("this floor has no scale set, so the trail can't be drawn");
            }
        }
        if (historyStatus) historyStatus.textContent = parts.filter(Boolean).join(" · ");
    }

    // --- the room band -------------------------------------------------------
    // A strip under the slider showing which room the device was in, across the
    // loaded window. Both are linear in time over the same [first, last] range
    // and the band is inset by half a thumb (see .bps-history-zones), so the
    // thumb always sits over the room it is pointing at.
    // A room's colour, matched to the map. Zones are looked up on the floor the
    // POINT was recorded on, not the floor on screen — the band is a timeline of
    // rooms and must stay readable while looking at another floor.
    function historyZoneColor(name, floorName) {
        if (!name) return null;                       // unknown: caller greys it
        const floors = (finalcords && finalcords.floor) || [];
        const floor = floors.find(f => sameFloorName(f.name, floorName));
        const zones = (floor && floor.zones) || [];
        const idx = zones.findIndex(z => z && z.entity_id === name);
        // Honour the map's "Colours: off": the band is a view of the same
        // zones, so it should go neutral with them rather than stay the only
        // coloured thing on screen.
        if (idx >= 0) return zones[idx].uncolored ? null : zoneDisplayColor(zones[idx], idx);
        // Recorded on a floor we no longer have, or a zone since renamed or
        // deleted: a stable hash keeps it a consistent colour anyway.
        let h = 0;
        for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) % 360;
        return `hsl(${Math.round((h * 137.508) % 360)}, 55%, 55%)`;
    }

    // The runs of one room, as {from, to, name, floor} in seconds. A gap flag
    // ends the run it starts: nothing was recorded across it, so the band must
    // show a hole rather than imply the device stayed put.
    function historyZoneRuns() {
        const data = historyState.data;
        if (!data || !data.count) return [];
        const runs = [];
        for (let i = 0; i < data.count; i++) {
            const name = (data.zones && data.zones[data.z ? data.z[i] : 0]) || "";
            const floor = data.floors[data.f[i]] || "";
            const next = i + 1 < data.count ? i + 1 : -1;
            // A point's room holds until the next point, EXCEPT across a
            // dropout — nothing was recorded there, so the band shows a hole.
            // A plain frame break (a floor change) is not a hole: the record
            // continues, it just moved to another pixel space.
            const hole = next >= 0 && data.gap[next] === HISTORY_GAP_DROPOUT;
            // The last point has no successor, so it gets no width of its own.
            const to = next >= 0 && !hole ? data.t[next] : data.t[i];
            const prev = runs[runs.length - 1];
            if (prev && prev.name === name && prev.floor === floor
                && Math.abs(prev.to - data.t[i]) < 1e-6) {
                prev.to = to;                        // extend the current run
            } else if (to > data.t[i]) {
                runs.push({ from: data.t[i], to, name, floor });
            }
        }
        return runs;
    }

    function drawHistoryZoneBand() {
        const cv = historyZoneCanvas;
        if (!cv) return;
        const cssW = cv.clientWidth, cssH = cv.clientHeight;
        if (!cssW || !cssH) return;
        // Back the canvas at device resolution so the labels are not fuzzy.
        const dpr = Math.min(3, window.devicePixelRatio || 1);
        if (cv.width !== Math.round(cssW * dpr) || cv.height !== Math.round(cssH * dpr)) {
            cv.width = Math.round(cssW * dpr);
            cv.height = Math.round(cssH * dpr);
        }
        const g = cv.getContext("2d");
        g.setTransform(dpr, 0, 0, dpr, 0, 0);
        g.clearRect(0, 0, cssW, cssH);

        const data = historyState.data;
        const count = data && data.count ? data.count : 0;
        if (count < 2) return;
        const t0 = data.t[0], t1 = data.t[count - 1];
        const span = t1 - t0;
        if (!(span > 0)) return;
        const xOf = (t) => ((t - t0) / span) * cssW;

        historyZoneRuns().forEach(run => {
            const x0 = xOf(run.from);
            const x1 = Math.max(x0 + 1, xOf(run.to));
            const color = historyZoneColor(run.name, run.floor);
            g.fillStyle = color || "hsla(220, 8%, 55%, 0.35)";   // unknown room
            g.fillRect(x0, 0, x1 - x0, cssH);
            // Name it when the run is wide enough to read; otherwise the colour
            // and the hover readout carry it.
            const w = x1 - x0;
            if (run.name) {
                g.font = "10px system-ui, sans-serif";
                // Only when the WHOLE name fits: a clipped "Bedroo" is worse
                // than the colour on its own, which the hover readout names.
                if (g.measureText(run.name).width + 8 <= w) {
                    g.textBaseline = "middle";
                    g.fillStyle = "rgba(10, 10, 14, 0.85)";
                    g.fillText(run.name, x0 + 4, cssH / 2 + 0.5);
                }
            }
        });

        // Where the cursor is, so the band and the map agree without looking up
        // at the thumb.
        const at = data.t[Math.min(historyState.idx, count - 1)];
        const cx = xOf(at);
        g.fillStyle = "rgba(10, 10, 14, 0.85)";
        g.fillRect(Math.max(0, Math.min(cssW - 2, cx - 1)), 0, 2, cssH);

        // Only a hairline in the band itself. The readout goes to the status
        // line below: a label painted here is wide enough to cover two or three
        // runs — exactly the ones being inspected.
        if (historyHoverX !== null) {
            g.fillStyle = "rgba(255, 255, 255, 0.8)";
            g.fillRect(Math.max(0, Math.min(cssW - 1, historyHoverX)), 0, 1, cssH);
        }
    }

    // The moment the pointer is over on the band, or null when it is elsewhere
    // or there is no window to read.
    function historyHoverTime() {
        const data = historyState.data;
        const count = data && data.count ? data.count : 0;
        if (historyHoverX === null || count < 2 || !historyZoneCanvas) return null;
        const w = historyZoneCanvas.clientWidth;
        if (!w) return null;
        const frac = Math.max(0, Math.min(1, historyHoverX / w));
        return data.t[0] + frac * (data.t[count - 1] - data.t[0]);
    }

    // The room recorded AT a moment, or null when nothing was: inside a
    // dropout the honest answer is "not recorded", not the room the device was
    // in before it stopped being heard.
    function historyRoomAt(ts) {
        const data = historyState.data;
        const count = data && data.count ? data.count : 0;
        if (!count || ts < data.t[0]) return null;
        const i = historyIndexAt(ts);
        const next = i + 1;
        if (ts > data.t[i]
            && (next >= count || data.gap[next] === HISTORY_GAP_DROPOUT)) return null;
        return (data.zones && data.zones[data.z ? data.z[i] : 0]) || "";
    }

    // Time under a pointer event on the band, or null when there is no window.
    function historyTimeAtBandEvent(event) {
        const data = historyState.data;
        const count = data && data.count ? data.count : 0;
        if (count < 2 || !historyZoneCanvas) return null;
        const rect = historyZoneCanvas.getBoundingClientRect();
        if (!rect.width) return null;
        const t0 = data.t[0], t1 = data.t[count - 1];
        const frac = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
        return t0 + frac * (t1 - t0);
    }

    if (historyZoneCanvas) {
        historyZoneCanvas.addEventListener("mousemove", (event) => {
            const rect = historyZoneCanvas.getBoundingClientRect();
            historyHoverX = event.clientX - rect.left;
            historyRender();          // repaints the band and the readout together
        });
        historyZoneCanvas.addEventListener("mouseleave", () => {
            historyHoverX = null;
            historyRender();          // puts the real status line back
        });

        // Click a room to jump to it — the reason the band is worth having.
        historyZoneCanvas.addEventListener("click", (event) => {
            const ts = historyTimeAtBandEvent(event);
            if (ts === null) return;
            historyState.live = false;
            historyStopPlayback();
            historyState.idx = historyIndexAt(ts);
            historyState.anchor = ts;
            historyRender();
            if (img.naturalWidth > 0) redrawAll();
        });
        // The band is sized in CSS percentages, so a window resize changes its
        // pixel width without changing any state.
        window.addEventListener("resize", () => drawHistoryZoneBand());
    }

    // --- the map overlay -----------------------------------------------------
    // Drawn whenever the toggle is on, with or without a live tracking session:
    // reviewing yesterday afternoon shouldn't require starting one.
    function drawHistoryOverlay() {
        if (!historyReady || !historyOn()) return;
        const data = historyState.data;
        if (!data || !data.count) return;
        const floor = currentFloor();
        const scale = floor && floor.scale;
        if (!scale) return;  // no metres->pixels for this floor: nothing truthful to draw

        const onFloor = (i) => sameFloorName(data.floors[data.f[i]] || "", SelMapName);
        const px = (i) => ({ x: data.x_m[i] * scale, y: data.y_m[i] * scale });
        const cursor = Math.min(historyState.idx, data.count - 1);
        const baseHue = historyHue(historyState.ent);

        // Segments joining consecutive points, skipping the ones the recorder
        // marked as a break (floor change, restart, tracker absence) and any
        // stretch that isn't on the floor being viewed.
        const segs = [];
        for (let i = 1; i < data.count; i++) {
            if (data.gap[i]) continue;
            if (!onFloor(i - 1) || !onFloor(i)) continue;
            segs.push([px(i - 1), px(i), i]);
        }

        ctx.save();
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        const strokeSegs = (list, style, width) => {
            if (!list.length) return;
            ctx.beginPath();
            let prev = -2;
            list.forEach(([a, b, i]) => {
                if (i !== prev + 1) ctx.moveTo(a.x, a.y);
                ctx.lineTo(b.x, b.y);
                prev = i;
            });
            ctx.strokeStyle = style;
            ctx.lineWidth = width;
            ctx.stroke();
        };
        // Split at the cursor: the stretch already replayed is a solid, cased
        // line; what comes next is a faint dashed ghost with no casing. Making
        // the difference structural (not just alpha) keeps the scrub position
        // obvious without having to hunt for the marker.
        const past = segs.filter(s => s[2] <= cursor);
        const future = segs.filter(s => s[2] > cursor);
        ctx.setLineDash([10, 10]);
        strokeSegs(future, `hsla(${baseHue}, 60%, 62%, 0.35)`, 2.5);
        ctx.setLineDash([]);
        strokeSegs(past, "rgba(15, 15, 20, 0.55)", 7);   // casing, for map art
        strokeSegs(past, `hsla(${baseHue}, 95%, 60%, 0.95)`, 3.5);

        // Where the window starts (only meaningful if it's on this floor).
        if (onFloor(0)) {
            const a = px(0);
            const r0 = Math.max(5, canvas.width * 0.005);
            ctx.beginPath();
            ctx.arc(a.x, a.y, r0, 0, Math.PI * 2);
            ctx.fillStyle = "rgba(15, 15, 20, 0.55)";
            ctx.fill();
            ctx.beginPath();
            ctx.arc(a.x, a.y, r0 * 0.5, 0, Math.PI * 2);
            ctx.fillStyle = `hsl(${baseHue}, 95%, 60%)`;
            ctx.fill();
        }

        // The scrubbed position, drawn with the DEVICE'S OWN tracker icon — the
        // same glyph the live map and the Tracking column use — so the marker
        // reads as "this device, back then" rather than as an anonymous dot.
        // Three things keep it from being mistaken for the live marker sitting
        // next to it during a session: it is drawn smaller, it carries a ring
        // in the device's colour, and it sits on a halo of that colour.
        // Dimmed when that fix belongs to another floor — the coordinates are
        // real, just not for this map.
        const here = px(cursor);
        const off = !onFloor(cursor);
        const fade = off ? 0.35 : 1;
        const src = historyState.ent ? trackerIconFor(historyState.ent) : null;
        // Null until the glyph has loaded; getCachedImage repaints on load, so
        // the dot below is only ever a first-frame stand-in.
        const glyph = src ? getCachedImage(src) : null;

        if (glyph) {
            const size = mapIconSize() * HISTORY_MARKER_SCALE;
            const half = size / 2;
            ctx.beginPath();
            ctx.arc(here.x, here.y, half * 1.05, 0, Math.PI * 2);
            ctx.fillStyle = `hsla(${baseHue}, 95%, 60%, ${off ? 0.12 : 0.3})`;
            ctx.fill();
            ctx.save();
            ctx.globalAlpha = fade;
            ctx.drawImage(glyph, here.x - half, here.y - half, size, size);
            // The same 10% colour wash the live icon gets, so the two agree on
            // which device this is.
            const tinted = tintedImage(glyph, src, `hsl(${baseHue}, 85%, 45%)`, size);
            if (tinted) {
                ctx.globalAlpha = fade * 0.1;
                ctx.drawImage(tinted, here.x - half, here.y - half, size, size);
            }
            ctx.restore();
            ctx.beginPath();
            ctx.arc(here.x, here.y, half * 1.05, 0, Math.PI * 2);
            ctx.lineWidth = Math.max(2, size * 0.05);
            ctx.strokeStyle = `hsla(${baseHue}, 95%, 62%, ${off ? 0.4 : 0.95})`;
            ctx.stroke();
        } else {
            // Sized off the canvas (the world is a fixed 2000 px wide, so a
            // fixed radius would vanish on a large floor plan).
            const r = Math.max(7, canvas.width * 0.008);
            ctx.beginPath();
            ctx.arc(here.x, here.y, r * 1.6, 0, Math.PI * 2);
            ctx.fillStyle = `hsla(${baseHue}, 95%, 60%, ${off ? 0.1 : 0.25})`;
            ctx.fill();
            ctx.beginPath();
            ctx.arc(here.x, here.y, r, 0, Math.PI * 2);
            ctx.lineWidth = 3;
            ctx.strokeStyle = "rgba(15, 15, 20, 0.75)";
            ctx.stroke();
            ctx.fillStyle = off ? "transparent" : `hsl(${baseHue}, 95%, 60%)`;
            ctx.fill();
            ctx.strokeStyle = `hsl(${baseHue}, 95%, 70%)`;
            ctx.lineWidth = 1.5;
            ctx.stroke();
        }
        ctx.restore();
    }

    // Called after the selected floor changes. selectExistingMap paints with a
    // bare drawElements() (not redrawAll), so without this the trail vanishes
    // on a floor switch and does not come back until something else triggers a
    // full repaint - and the status line keeps naming the previous floor.
    function historyAfterFloorChange() {
        if (!historyReady || !historyOn()) return;
        historyRender();
        drawHistoryOverlay();
    }

    // --- playback ------------------------------------------------------------
    let historyPlayTimer = null;
    let historyRefreshTimer = null;

    function historyStopPlayback() {
        historyState.playing = false;
        if (historyPlayTimer) { clearInterval(historyPlayTimer); historyPlayTimer = null; }
        historyRender();
    }

    function historyStartPlayback() {
        const data = historyState.data;
        if (!data || data.count < 2) return;
        // Restarting from the end would look like nothing happened.
        if (historyState.idx >= data.count - 1) historyState.idx = 0;
        historyState.live = false;
        historyState.anchor = data.t[historyState.idx];
        historyState.playing = true;
        let clock = data.t[historyState.idx];
        const tick = 100;
        historyPlayTimer = setInterval(() => {
            const d = historyState.data;
            if (!d || !d.count) { historyStopPlayback(); return; }
            const rate = parseFloat(historyRateSel && historyRateSel.value) || 60;
            clock += (tick / 1000) * rate;
            const end = d.t[d.count - 1];
            if (clock >= end) {
                historyState.idx = d.count - 1;
                historyStopPlayback();
            } else {
                historyState.idx = historyIndexAt(clock);
                historyState.anchor = d.t[historyState.idx];
                historyRender();
            }
            if (img.naturalWidth > 0) redrawAll();
        }, tick);
        historyRender();
    }

    function historySetLive(on) {
        historyState.live = on;
        if (on) {
            historyStopPlayback();
            historyState.anchor = null;
            historyLoad();
        } else {
            historyRender();
        }
    }

    function historyStartRefresh() {
        if (historyRefreshTimer) return;
        let ticks = 0;
        historyRefreshTimer = setInterval(() => {
            if (!historyOn()) return;
            // Re-poll the index every ~30 s: the picker is otherwise filled
            // once, at startup, so a panel opened before the first fix was
            // recorded would stay stuck on "No recorded devices" forever.
            if (++ticks % 6 === 0) {
                historyLoadDevices().then(() => {
                    if (!historyState.data && historyState.ent) historyLoad();
                });
            }
            // Only the Live latch pulls new data on its own: while scrubbing or
            // replaying, a silent reload under the cursor would be disorienting.
            if (historyState.live && !historyState.loading) historyLoad();
        }, HISTORY_REFRESH_MS);
    }

    function historyStopRefresh() {
        if (historyRefreshTimer) { clearInterval(historyRefreshTimer); historyRefreshTimer = null; }
    }

    // --- wiring --------------------------------------------------------------
    // Showing/hiding the whole strip AND its overlay. Hiding also stops the
    // polling: a scrubber nobody can see should not be fetching every 5 s.
    async function applyHistoryVisibility() {
        const on = historyOn();
        if (historyBar) historyBar.style.display = on ? "" : "none";
        if (on) {
            await historyLoadDevices();
            historySetLive(true);
            historyStartRefresh();
        } else {
            historyStopPlayback();
            historyStopRefresh();
            if (img.naturalWidth > 0) redrawAll();   // drop the trail with the bar
        }
    }

    if (historyToggle) {
        // Default ON, so only an explicit "off" is remembered.
        historyToggle.checked = localStorage.getItem("bpsHistory") !== "off";
        historyToggle.addEventListener("change", () => {
            localStorage.setItem("bpsHistory", historyToggle.checked ? "on" : "off");
            applyHistoryVisibility();
        });
    }

    if (historyDeviceSel) {
        historyDeviceSel.addEventListener("change", () => {
            // Set state BEFORE makeDeviceActive: setActiveDevice calls back
            // into historyFollowDevice, which no-ops once the device matches.
            historyState.ent = historyDeviceSel.value || null;
            historyState.data = null;
            historyState.idx = 0;
            historyStopPlayback();
            // Highlight it in the legend too, so the scrubber and the map agree
            // on which device is being looked at. Only for a TRACKED device:
            // making an untracked one active would point the icon / height /
            // ref-trim controls at a device the legend cannot even show.
            if (makeDeviceActive && historyState.ent
                && trackedDevices.indexOf(historyState.ent) >= 0) {
                // If the map is ALREADY isolating some other device, move the
                // isolation across rather than leave the two disagreeing about
                // which device is being looked at. Never start isolating: that
                // would hide the other live beacons as a side effect of using
                // the scrubber.
                if (focusedDevice && focusedDevice !== historyState.ent) {
                    focusedDevice = historyState.ent;
                    if (img.naturalWidth > 0) redrawAll();
                }
                makeDeviceActive(historyState.ent);
            }
            historyLoad();
        });
    }

    if (historySpanSel) {
        historySpanSel.addEventListener("change", () => {
            historyStopPlayback();
            historyLoad();
        });
    }

    if (historySlider) {
        historySlider.addEventListener("input", () => {
            const ts = parseFloat(historySlider.value);
            if (!Number.isFinite(ts)) return;
            // The flag has to cover the WHOLE handler, not just the render at
            // the end: historyStopPlayback() renders too, and that one ran
            // first and wrote the previous point's time straight back over the
            // value the user had just dragged to.
            historySliderDriving = true;
            try {
                // Dragging means "show me this moment", so it drops the Live
                // latch and stops playback - otherwise the two would fight
                // over the cursor.
                historyState.live = false;
                historyStopPlayback();
                // The slider is continuous but the record is not: land on the
                // last point at or before the moment dragged to.
                historyState.idx = historyIndexAt(ts);
                // Remember WHEN we are looking at, not just which index: a
                // later reload (span/device change) re-centres on this moment.
                historyState.anchor = ts;
                historyRender();
            } finally {
                historySliderDriving = false;
            }
            if (img.naturalWidth > 0) redrawAll();
        });
    }

    if (historyAtInput) {
        historyAtInput.addEventListener("change", () => {
            const ts = historyFromLocalInput(historyAtInput.value);
            if (ts === null) return;
            historyStopPlayback();
            historyState.live = false;
            historyState.anchor = ts;
            // Reload centred on the chosen moment, then park the cursor on
            // it. Only when THIS load actually applied: a failed or superseded
            // request would otherwise leave the previous window on screen with
            // the cursor moved, which reads as a successful jump.
            historyLoad().then((applied) => {
                if (!applied || !historyState.data || !historyState.data.count) return;
                historyState.idx = historyIndexAt(ts);
                historyState.anchor = historyState.data.t[historyState.idx];
                historyRender();
                if (img.naturalWidth > 0) redrawAll();
            });
        });
    }

    if (historyPlayBtn) {
        historyPlayBtn.addEventListener("click", () => {
            if (historyState.playing) historyStopPlayback();
            else historyStartPlayback();
        });
    }

    if (historyLiveBtn) {
        historyLiveBtn.addEventListener("click", () => historySetLive(true));
    }

    // Retention + clear, in the Tracking column. The window is a layout field
    // (staged like the other tracking settings and written by Save Floor Plan);
    // clearing is immediate, because there is no sane "staged forget".
    const historyMaxAgeSel = document.getElementById("historyMaxAge");
    const historyClearBtn = document.getElementById("historyClear");

    // Looks the element up rather than closing over historyMaxAgeSel: this is
    // called from fetchBPSData, which runs before the const below is reached.
    function historySyncSettings() {
        const historyMaxAgeSel = document.getElementById("historyMaxAge");
        if (!historyMaxAgeSel) return;
        const enabled = finalcords.history_enabled !== false;
        const raw = finalcords.history_max_age;
        const secs = enabled && Number.isFinite(raw) ? String(Math.round(raw))
                   : enabled ? "21600" : "0";
        historyMaxAgeSel.value = [...historyMaxAgeSel.options].some(o => o.value === secs)
            ? secs : "21600";
    }

    if (historyMaxAgeSel) {
        historyMaxAgeSel.addEventListener("change", () => {
            const secs = parseFloat(historyMaxAgeSel.value);
            if (secs === 0) {
                finalcords.history_enabled = false;
            } else {
                finalcords.history_enabled = true;
                finalcords.history_max_age = secs;
            }
            savebuttondiv.appendChild(saveButton);
            bpsToast("History window staged. Click Save Floor Plan to persist.");
        });
    }

    historyReady = true;
    // Deferred to here (below `historyReady = true`) so the opening repaint draws.
    applyHistoryVisibility();

    if (historyClearBtn) {
        historyClearBtn.addEventListener("click", async () => {
            const ok = await bpsConfirm(
                "Forget every recorded position? This cannot be undone.",
                { confirmText: "Clear history", danger: true });
            if (!ok) return;
            try {
                const res = await bpsFetch("/api/bps/history", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ action: "clear" }),
                });
                if (!res.ok) { bpsToast(bpsDenied(res) ? BPS_DENIED_TEXT : "Could not clear the history."); return; }
            } catch (e) {
                bpsToast("Could not clear the history.");
                return;
            }
            historyState.data = null;
            historyState.idx = 0;
            historyStopPlayback();
            historyRender();
            if (img.naturalWidth > 0) redrawAll();
            bpsToast("Position history cleared.");
        });
    }

    // Zone-bar floor readout for the tracked device. Muted "· <floor>" when it's
    // the floor on screen; a red "· on <floor> — not this floor" plus a
    // "Switch to <floor>" button (if that floor has a map) when it isn't.
    function updateFloorReadout(floorName, sameFloor) {
        const zf = document.getElementById("zonefloor");
        const btn = document.getElementById("switchFloorBtn");
        if (!zf) return;
        if (sameFloor || !floorName) {
            zf.textContent = floorName ? `· ${floorName}` : "";
            zf.classList.remove("bps-offfloor");
            if (btn) { btn.style.display = "none"; btn.dataset.target = ""; }
            return;
        }
        zf.textContent = `· on ${floorName} — not this floor`;
        zf.classList.add("bps-offfloor");
        // Offer to jump there, but only if a saved map matches that floor name.
        const opt = mapSelector && [...mapSelector.options]
            .find(o => o.value && sameFloorName(removeExtension(o.value), floorName));
        if (btn && opt) {
            btn.textContent = `Switch to ${floorName}`;
            btn.dataset.target = opt.value;
            btn.style.display = "";
        } else if (btn) {
            btn.style.display = "none";
            btn.dataset.target = "";
        }
    }

    // =================================================================
    // Other functions
    // =================================================================
        // Data saved before floor names were compared normalized can contain
        // floors differing only in case (e.g. "Main" and "MAIN"). All lookups
        // take the first match, so fold such duplicates into one entry.
        function mergeDuplicateFloors() {
            if (!Array.isArray(finalcords.floor)) return;
            const merged = [];
            finalcords.floor.forEach(floor => {
                const existing = merged.find(f => sameFloorName(f.name, floor.name));
                if (!existing) {
                    merged.push(floor);
                    return;
                }
                existing.receivers = existing.receivers || [];
                (floor.receivers || []).forEach(receiver => {
                    if (!existing.receivers.some(r => r.entity_id === receiver.entity_id)) {
                        existing.receivers.push(receiver);
                    }
                });
                existing.zones = (existing.zones || []).concat(floor.zones || []);
                existing.subzones = (existing.subzones || []).concat(floor.subzones || []);
                if (existing.scale == null) {
                    existing.scale = floor.scale;
                }
            });
            finalcords.floor = merged;
        }

        // Function to fetch data from the API and display it on page
        async function fetchBPSData() {
            const apiUrl = "/api/bps/read_text"; // API endpoint to read the file
        
            try {
                const response = await bpsFetch(apiUrl); // Make a GET request to the API
        
            if (!response.ok) {
                console.error("Failed to fetch BPS data:", response.statusText); // Handle error status
                return false;
            }
        
            const data = await response.json();
            bpsShowViewOnly(data.is_admin === false);

            // Read the receiver list before parsing the coordinates: on a
            // fresh install bpsdata.txt is empty and JSON.parse would throw,
            // yet the receiver picker is needed exactly then.
            receiverOptions = Array.isArray(data.receivers) ? [...data.receivers].sort() : [];
            offlineReceivers = Array.isArray(data.offline_receivers) ? data.offline_receivers : [];
            scannerDiagnostics = (data.scanner_diagnostics && typeof data.scanner_diagnostics === 'object')
                ? data.scanner_diagnostics : { unmatched_receivers: [], unplaced_scanners: [] };
            console.log("Known receivers:", receiverOptions);

            if (data.coordinates) {
                finalcords = JSON.parse(data.coordinates);
                mergeDuplicateFloors();
                tmpfinalcords = finalcords; //Store original cords in a temp to compare later if it is changed
            }
            ensureTrackerIconsStore();
            historySyncSettings();   // reflect the saved history window
            // finalcords is now loaded; re-label the map dropdown (built earlier
            // at startup from filenames) with each floor's set name.
            Array.from(mapSelector.options).forEach(o => {
                if (o.value) o.textContent = mapOptionLabel(o.value);
            });
            console.log("Coordinates loaded:", finalcords);
            let ents = data.entities;
            console.log("Entities to track:", ents);

            entSelector.innerHTML = '<option value="">--Please choose an option--</option>';
            ents.forEach(ent => {
                const option = document.createElement('option');
                option.value = ent;
                option.textContent = ent;
                entSelector.appendChild(option);
            });
            return true;

            } catch (error) {
                console.error("Error fetching BPS data:", error); // Handle possible error during fetch-call
                return false;
            }
        }

        async function fetchBPSCords() {
            const apiUrl = "/api/bps/cords"; 
        
            try {
                const response = await bpsFetch(apiUrl); // Make a GET request to the API
        
            if (!response.ok) {
                console.error("Failed to fetch BPS data:", response.statusText); // Handle error status
                return [];
            }
        
            const data = await response.json();
            return data;

            } catch (error) {
            // Handle possible error during fetch-call
            console.error("Error fetching BPS data:", error);
            return [];
            }
        }

        // Make a device the active one: the icon selector/upload target it, and
        // its legend row is highlighted. Reflects its saved icon in the selector.
        // `follow` is false for the one caller that is NOT a user pick: the
        // fallback after the active device is removed from tracking. History
        // outliving the tracking session is the whole premise of the record,
        // so untracking a device must not throw away the window being replayed.
        function setActiveDevice(entKey, follow = true) {
            activeDevice = entKey || "";
            if (trackerIconSelector && activeDevice) {
                const icon = trackerIconFor(activeDevice);
                ensureIconOption(icon);
                trackerIconSelector.value = icon;
            }
            if (trackerHeightInput) {
                // Clear when no device is active (e.g. the last tracked device
                // was removed) so the field never shows a stale height.
                const h = activeDevice ? trackerHeightFor(activeDevice) : null;
                trackerHeightInput.value = h === null ? "" : String(h);
            }
            syncRefTrimUI(activeDevice);
            // Picking a device (legend row, or adding one) also points the
            // history scrubber at it, so the trail on screen is the trail of
            // the device you just clicked. Ignores the empty key used when the
            // last tracked device is removed - that must not blank the record
            // you were looking at.
            if (follow) historyFollowDevice(activeDevice);
        }

        // Start/stop button visibility follows whether anything is tracked (but
        // Stop wins while a session is live — that's handled in the poll loop).
        function refreshTrackButtons() {
            if (pollTrackActive) return;
            starttrackbtn.style.display = trackedDevices.length ? "" : "none";
            stoptrackbtn.style.display = "none";
        }

        // The colour-coded list of tracked devices: swatch + name + remove button.
        // Clicking a row isolates that device on the map (hides the others) and
        // makes it the active device for the icon controls; clicking the isolated
        // row again reverts to showing all. Rebuilt whenever the set, active, or
        // focused device changes; swatch colours match each device's on-map colour.
        function renderTrackLegend() {
            const legend = document.getElementById("trackLegend");
            if (!legend) return;
            legend.innerHTML = "";
            if (trackedDevices.length === 0) {
                legend.style.display = "none";
                return;
            }
            legend.style.display = "";
            trackedDevices.forEach(entKey => {
                const row = document.createElement("div");
                row.className = "bps-track-legend-row"
                    + (entKey === activeDevice ? " is-active" : "")
                    + (entKey === focusedDevice ? " is-focused" : "");
                const swatch = document.createElement("span");
                swatch.className = "bps-track-swatch";
                swatch.style.background = deviceColor(entKey);
                const name = document.createElement("span");
                name.className = "bps-track-name";
                name.textContent = entKey;
                name.title = "Click to isolate this device on the map (click again to show all)";
                // Isolate on the map (toggle), and target the icon controls at it.
                const pick = () => {
                    setActiveDevice(entKey);
                    focusedDevice = focusedDevice === entKey ? null : entKey;
                    renderTrackLegend();
                    if (pollTrackActive && img.naturalWidth > 0) redrawAll();
                };
                swatch.addEventListener("click", pick);
                name.addEventListener("click", pick);
                const remove = document.createElement("button");
                remove.type = "button";
                remove.className = "bps-track-remove";
                remove.textContent = "×";
                remove.title = "Stop tracking this device";
                remove.addEventListener("click", () => removeTrackedDevice(entKey));
                row.appendChild(swatch);
                row.appendChild(name);
                row.appendChild(remove);
                legend.appendChild(row);
            });
        }

        // Hand the outer scope (map beacon clicks, the history picker) a way
        // to make a device active - see makeDeviceActive above.
        makeDeviceActive = (entKey) => {
            setActiveDevice(entKey);
            renderTrackLegend();
        };
        refreshTrackLegend = renderTrackLegend;

        function addTrackedDevice(entKey) {
            if (!entKey) return;
            if (!trackedDevices.includes(entKey)) trackedDevices.push(entKey);
            setActiveDevice(entKey);
            renderTrackLegend();
            refreshTrackButtons();
        }

        function removeTrackedDevice(entKey) {
            trackedDevices = trackedDevices.filter(d => d !== entKey);
            lastTracks.delete(entKey);
            tracePointsByDevice.delete(entKey);
            if (focusedDevice === entKey) focusedDevice = null;
            if (activeDevice === entKey) setActiveDevice(trackedDevices[0] || "", false);
            renderTrackLegend();
            if (trackedDevices.length === 0 && pollTrackActive) stoptrackfunc();
            refreshTrackButtons();
            if (pollTrackActive && img.naturalWidth > 0) redrawAll();
        }

        // Choose a device to add to the tracked set. The dropdown resets after
        // each pick so the same device can be re-added once removed.
        entSelector.addEventListener('change', async () => {
            const val = entSelector.value;
            if (!val) return;
            addTrackedDevice(val);
            entSelector.value = "";
        });

        if (trackerIconSelector) {
            trackerIconSelector.addEventListener("change", () => {
                if (!activeDevice) {
                    return;
                }
                ensureTrackerIconsStore();
                finalcords.tracker_icons[activeDevice] = trackerIconSelector.value;
                savebuttondiv.appendChild(saveButton);
                // NOT gated on pollTrackActive: the history marker draws this
                // glyph too, and it is painted with or without a session. The
                // gate left the scrubbed marker showing the old icon until the
                // user happened to pan, zoom or scrub.
                if (img.naturalWidth > 0) redrawAll();
            });
        }

        if (refTrimDownBtn) refTrimDownBtn.addEventListener("click", () => stepRefTrim(-1));
        if (refTrimUpBtn) refTrimUpBtn.addEventListener("click", () => stepRefTrim(1));

        if (trackerRefTrimInput) {
            trackerRefTrimInput.addEventListener("change", () => {
                if (!activeDevice) {
                    bpsToast("Add a device to track first.");
                    trackerRefTrimInput.value = "";
                    return;
                }
                // Unparseable text reads back as "" with validity.badInput: it
                // must fail validation, not be mistaken for "cleared".
                if (trackerRefTrimInput.validity && trackerRefTrimInput.validity.badInput) {
                    bpsToast(`Ref power trim must be within +/-${REF_TRIM_MAX_DB} dB.`);
                    syncRefTrimUI(activeDevice);
                    return;
                }
                const raw = trackerRefTrimInput.value.trim();
                if (raw === "") {
                    applyRefTrim(activeDevice, 0);   // cleared = no trim
                    return;
                }
                const v = parseFloat(raw);
                if (!Number.isFinite(v) || Math.abs(v) > REF_TRIM_MAX_DB) {
                    bpsToast(`Ref power trim must be within +/-${REF_TRIM_MAX_DB} dB.`);
                    syncRefTrimUI(activeDevice);
                    return;
                }
                applyRefTrim(activeDevice, Math.round(v * 10) / 10);
            });
        }

        if (trackerHeightInput) {
            trackerHeightInput.addEventListener("change", () => {
                if (!activeDevice) {
                    bpsToast("Add a device to track first.");
                    trackerHeightInput.value = "";
                    return;
                }
                // Unparseable text in a number input ("1e", "2,5", a lone "-")
                // reads back as value === "" with validity.badInput set — it
                // must fail validation, NOT be mistaken for an intentional
                // clear that silently deletes the saved height (same guard as
                // the receiver-height field).
                if (trackerHeightInput.validity && trackerHeightInput.validity.badInput) {
                    bpsToast("Tracker height must be between 0 and 5 m.");
                    const prev = trackerHeightFor(activeDevice);
                    trackerHeightInput.value = prev === null ? "" : String(prev);
                    return;
                }
                const raw = trackerHeightInput.value.trim();
                ensureTrackerHeightsStore();
                if (raw === "") {
                    // Cleared = unset: fall back to the global/default height.
                    delete finalcords.tracker_heights[activeDevice];
                } else {
                    const v = parseFloat(raw);
                    if (!Number.isFinite(v) || v < 0 || v > 5) {
                        bpsToast("Tracker height must be between 0 and 5 m.");
                        const prev = trackerHeightFor(activeDevice);
                        trackerHeightInput.value = prev === null ? "" : String(prev);
                        return;
                    }
                    finalcords.tracker_heights[activeDevice] = v;
                }
                savebuttondiv.appendChild(saveButton);
                bpsToast("Tracker height staged. Click Save Floor Plan to persist.");
            });
        }

        if (uploadTrackerIconButton && trackerIconUpload) {
            uploadTrackerIconButton.addEventListener("click", async () => {
                if (!activeDevice) {
                    bpsToast("Add a device to track first.");
                    return;
                }
                const iconFile = trackerIconUpload.files[0];
                if (!iconFile) {
                    bpsToast("Choose an icon file first.");
                    return;
                }
                // Pin the device this upload is FOR. activeDevice can change
                // while the POST is in flight - clicking a beacon on the map
                // now retargets it too - and the icon must land on the device
                // the user was configuring, not whoever is active when the
                // response happens to arrive. (Same convention as applyRefTrim.)
                const target = activeDevice;
                const uploadData = new FormData();
                uploadData.append("icon", iconFile);
                try {
                    const response = await bpsFetch("/api/bps/upload_tracker_icon", {
                        method: "POST",
                        body: uploadData,
                    });
                    if (!response.ok) {
                        let msg = "Could not upload icon.";
                        if (bpsDenied(response)) {
                            msg = BPS_DENIED_TEXT;
                        } else if (response.status === 400 || response.status === 413) {
                            // Wrong file type / too large: the server says which.
                            msg = (await response.text().catch(() => "")) || msg;
                        }
                        bpsToast(msg);
                        return;
                    }
                    const payload = await response.json();
                    if (!payload || !payload.icon_url) {
                        bpsToast("Could not upload icon.");
                        return;
                    }
                    ensureIconOption(payload.icon_url, payload.icon_name || payload.icon_url);
                    // Only move the selector if it is still showing that device.
                    if (trackerIconSelector && target === activeDevice) {
                        trackerIconSelector.value = payload.icon_url;
                    }
                    ensureTrackerIconsStore();
                    finalcords.tracker_icons[target] = payload.icon_url;
                    savebuttondiv.appendChild(saveButton);
                    if (img.naturalWidth > 0) redrawAll();   // see the selector handler
                    bpsToast("Tracker icon uploaded. Click Save Floor Plan to persist.");
                } catch (error) {
                    console.error("Icon upload failed:", error);
                    bpsToast("Could not upload icon.");
                }
            });
        }
    
    
    // Check if the image is loaded in the canvas
    function checkCanvasImage() {
        // An edit on top of a picture not kept yet: Keep or Cancel first.
        if (floorPicturePreview) {
            bpsToast("Keep or cancel the new picture first.");
            return false;
        }
        // Once it's there, the floor is opened again with it, which would
        // cut off a tool started meanwhile.
        if (floorPictureSaving) {
            bpsToast("The new picture is still on its way.");
            return false;
        }
        if (floorRenaming) {
            bpsToast("The floor is being renamed.");
            return false;
        }
        if (canvas.width === 0 || canvas.height === 0) {
            bpsToast("Please load a floorplan first.");
            return false;
        }
        return true;
    }

    // Remove all listeners
    function removeListeners(){
        canvas.removeEventListener("mousedown", zoneMouseDown);
        canvas.removeEventListener("mousemove", zoneMouseMove);
        canvas.removeEventListener("mouseup", zoneMouseUp);
        canvas.removeEventListener("contextmenu", zoneUndoPoint);
        canvas.removeEventListener("mousedown", startDrawingScale);
        canvas.removeEventListener("mouseup", endDrawingScale);
        canvas.removeEventListener('click', placeReceiver);
    }

    //Reset all buttons
    function buttonreset(){
        cancelAdjust(); // starting any other tool drops an open adjust preview
        // Clear the value too (not just hide) so a distance typed then abandoned
        // doesn't survive into the next Set Scale session and get saved by accident.
        if (scaleInputElement) {scaleInputElement.style.display = "none"; scaleInputElement.value = "";}
        SetScaleButton.setAttribute('data-active', 'false');
        if (entityInput) {entityInput.style.display = "none";}
        addDeviceButton.setAttribute('data-active', 'false');
        if (zoneInputElement) {zoneInputElement.style.display = "none"; zoneInputElement.value = "";}
        if (zoneCancelBtn) {zoneCancelBtn.style.display = "none";}
        drawAreaButton.setAttribute('data-active', 'false');
        drawSubZoneButton.setAttribute('data-active', 'false');
        focusedReceiver = null;
        messdiv.innerHTML = "";
        // No tool is active after a reset, so hide the map Save/Cancel actions
        // here too. Some reset paths (Clear Canvas, opening the adjust preview)
        // don't follow buttonreset with a drawElements, so the end-of-drawElements
        // sync alone would leave them stranded; hiding here covers those.
        if (mapToolActions) mapToolActions.style.display = "none";
    }

    // Manual zone colour: the swatch beside a zone's name in the sidebar. Fires
    // on 'change' (once the picker commits), stores zone.color, repaints the map
    // + sidebar, and reveals Save so the choice persists.
    document.addEventListener('change', (event) => {
        const el = event.target.closest('[data-type="zonecolor"]');
        if (!el) return;
        // A stale sidebar (e.g. after Clear Canvas) must not fake a save.
        if (!finalcords.floor.some(f => sameFloorName(f.name, SelMapName))) return;
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        const id = el.getAttribute('data-id');
        const zone = floor && (floor.zones || []).find(z => (z.zone_id || z.entity_id) === id);
        if (!zone) return;
        zone.color = el.value;
        zone.uncolored = false; // picking a colour re-enables a removed zone
        savebuttondiv.appendChild(saveButton);
        // Drop focus so the render guard doesn't skip the tree rebuild — the new
        // colour needs to reach the swatch + header tint now that the picker is done.
        el.blur();
        clearCanvas();
        drawElements(); // repaints the map and re-renders the sidebar header tint
        bpsToast("Zone colour updated — Save Floor Plan to keep it.");
    });

    document.addEventListener('click', (event) => {
        // Robot survey buttons built by JS (data-type="survey…").
        if (surveyHandleClick(event)) return;
        // Check if the clicked element has the attribute data-type="removerec"
        if (event.target.closest('[data-type="removerec"]')) {
            const idToRemove = event.target.closest('[data-type="removerec"]').getAttribute('data-id');
            // A stale sidebar (e.g. after Clear Canvas) must not fake a save.
            if (!finalcords.floor.some(f => sameFloorName(f.name, SelMapName))) return;
            bpsConfirm(`Remove receiver "${idToRemove}"?`, { confirmText: "Remove", danger: true }).then(ok => {
                if (!ok) return;
                finalcords.floor.forEach(floor => {
                    if (sameFloorName(floor.name, SelMapName)) {
                        floor.receivers = floor.receivers.filter(receiver => receiver.entity_id !== idToRemove);
                    }
                });
                console.log(`Removed receiver "${idToRemove}"`);
                savebuttondiv.appendChild(saveButton);
                clearCanvas();
                drawElements(); // re-renders the sidebar tree too
            });
            return;
        }
        // Ruler button on a receiver row: set/clear its mount height (m above
        // this floor). Checked before focusrec so editing never focuses.
        if (event.target.closest('[data-type="recheight"]')) {
            const recId = event.target.closest('[data-type="recheight"]').getAttribute('data-id');
            // A stale sidebar (e.g. after Clear Canvas) must not fake a save.
            const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
            const rec = floor && (floor.receivers || []).find(r => r && r.entity_id === recId);
            if (!rec) return;
            bpsPromptNumber(
                `Mount height of "${recId}" above this floor, in metres (empty = unknown). `
                + `Used to remove the vertical leg from its distances and to judge calibration `
                + `against the true 3D distance — recalibrate after changing it.`,
                { initial: Number.isFinite(rec.height) ? rec.height : "", placeholder: "e.g. 2.2" }
            ).then(val => {
                if (val === undefined) return;                       // cancelled
                if (val === null) delete rec.height; else rec.height = val;
                savebuttondiv.appendChild(saveButton);               // reveal Save Floor Plan
                clearCanvas();
                drawElements();                                      // re-renders the sidebar badge
                bpsToast(val === null
                    ? `Height of "${recId}" cleared — Save Floor Plan to keep it, then recalibrate.`
                    : `Height of "${recId}" set to ${val} m — Save Floor Plan to keep it, then recalibrate.`);
            });
            return;
        }
        // Clicking a receiver row focuses it on the map (only that receiver and
        // its circle stay visible); clicking it again clears the focus. Mirrors
        // clicking the receiver's icon on the map. Checked after removerec so
        // the trash button deletes rather than focuses.
        if (event.target.closest('[data-type="focusrec"]')) {
            const recId = event.target.closest('[data-type="focusrec"]').getAttribute('data-id');
            focusedReceiver = recId === focusedReceiver ? null : recId;
            focusedRecDistLink = null; // a receiver focus supersedes a single-link highlight
            redrawAll();
            return;
        }
        // Re-link a mismatched placement to a live scanner slug (issue #64):
        // rename its entity_id + record the scanner's hardware token, then reveal
        // Save. Only its name changes — position and everything else stay.
        if (event.target.closest('[data-type="relinkrec"]')) {
            const el = event.target.closest('[data-type="relinkrec"]');
            const oldId = el.getAttribute('data-id');
            const newId = el.getAttribute('data-target');
            if (!newId || newId === oldId) return;
            // A stale sidebar (e.g. after Clear Canvas) must not fake a save.
            if (!finalcords.floor.some(f => sameFloorName(f.name, SelMapName))) return;
            let changed = false;
            finalcords.floor.forEach(f => (f.receivers || []).forEach(r => {
                if (r && r.entity_id === oldId) {
                    r.entity_id = newId;
                    r.scanner_uid = scannerTokenJs(newId);
                    changed = true;
                }
            }));
            if (changed) {
                savebuttondiv.appendChild(saveButton);
                clearCanvas();
                drawElements(); // re-renders the tree + scanner issues
                bpsToast(`Re-linked "${oldId}" → "${newId}". Save Floor Plan to keep it.`);
            }
            return;
        }
        // Debugging tab Refresh — re-fetch the receiver-linking snapshot (issue #64).
        if (event.target.closest('[data-type="refreshlinking"]')) {
            if (!scannerLinkingLoading) loadScannerLinking();
            return;
        }
        // Debugging-tab sub-tabs (Receivers / Beacons) — re-render the active view.
        if (event.target.closest('[data-type="debugsubtab"]')) {
            const tab = event.target.closest('[data-type="debugsubtab"]').getAttribute('data-tab');
            if (tab && tab !== debugSubtab) { debugSubtab = tab; renderDebugView(); }
            return;
        }
        if (event.target.closest('[data-type="removezone"]')) {
            const idToRemove = event.target.closest('[data-type="removezone"]').getAttribute('data-id');
            // A stale sidebar (e.g. after Clear Canvas) must not fake a save.
            if (!finalcords.floor.some(f => sameFloorName(f.name, SelMapName))) return;
            const cf = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
            const zObj = cf && (cf.zones || []).find(z => (z.zone_id || z.entity_id) === idToRemove);
            const zName = zObj ? zObj.entity_id : "this zone";
            const subCount = zObj && Array.isArray(cf.subzones)
                ? cf.subzones.filter(s => s.parent === (zObj.zone_id || zObj.entity_id)).length : 0;
            const msg = subCount
                ? `Remove zone "${zName}" and its ${subCount} sub-zone(s)?`
                : `Remove zone "${zName}"?`;
            bpsConfirm(msg, { confirmText: "Remove", danger: true }).then(ok => {
                if (!ok) return;
                cancelAdjust(); // an open adjust preview is stale once a zone is deleted
                // Loop through each floor and remove zones where the internal zone id matches
                finalcords.floor.forEach(floor => {
                    if (sameFloorName(floor.name, SelMapName)) {
                        const removed = (floor.zones || []).find(zone => (zone.zone_id || zone.entity_id) === idToRemove);
                        floor.zones = floor.zones.filter(zone => (zone.zone_id || zone.entity_id) !== idToRemove);
                        // A sub-zone can't outlive the zone it sits in (matched by
                        // stable id, so a same-named sibling zone keeps its own).
                        if (removed && Array.isArray(floor.subzones)) {
                            floor.subzones = floor.subzones.filter(s => s.parent !== (removed.zone_id || removed.entity_id));
                        }
                    }
                });
                // Drop the deleted zone's expand state so its (unique) id
                // doesn't linger in the set.
                expandedZones.delete(idToRemove);
                console.log(`Removed zone "${idToRemove}"`);
                savebuttondiv.appendChild(saveButton);
                clearCanvas();
                drawElements(); // re-renders the sidebar tree too
            });
            return;
        }
        if (event.target.closest('[data-type="removesubzone"]')) {
            const idToRemove = event.target.closest('[data-type="removesubzone"]').getAttribute('data-id');
            if (!finalcords.floor.some(f => sameFloorName(f.name, SelMapName))) return;
            const cf = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
            const sObj = cf && (cf.subzones || []).find(s => (s.sub_zone_id || s.entity_id) === idToRemove);
            const sName = sObj ? sObj.entity_id : "this sub-zone";
            bpsConfirm(`Remove sub-zone "${sName}"?`, { confirmText: "Remove", danger: true }).then(ok => {
                if (!ok) return;
                cancelAdjust(); // an open adjust preview is stale once a sub-zone is deleted
                finalcords.floor.forEach(floor => {
                    if (sameFloorName(floor.name, SelMapName) && Array.isArray(floor.subzones)) {
                        floor.subzones = floor.subzones.filter(s => (s.sub_zone_id || s.entity_id) !== idToRemove);
                    }
                });
                console.log(`Removed sub-zone "${idToRemove}"`);
                savebuttondiv.appendChild(saveButton);
                clearCanvas();
                drawElements();
            });
            return;
        }
        if (event.target.closest('[data-type="editzone"]')) {
            const idToEdit = event.target.closest('[data-type="editzone"]').getAttribute('data-id');
            const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
            const zone = floor && (floor.zones || []).find(z => (z.zone_id || z.entity_id) === idToEdit);
            if (zone) beginEditZone(zone);
        }
        // Toggle a zone's colour on/off (colouring is optional; removing it drops
        // the map tint + header overlay and makes any sub-zones fall back to their
        // own vibrant colour).
        if (event.target.closest('[data-type="zonetogglecolor"]')) {
            const id = event.target.closest('[data-type="zonetogglecolor"]').getAttribute('data-id');
            if (!finalcords.floor.some(f => sameFloorName(f.name, SelMapName))) return;
            const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
            const zone = floor && (floor.zones || []).find(z => (z.zone_id || z.entity_id) === id);
            if (!zone) return;
            zone.uncolored = !zone.uncolored;
            savebuttondiv.appendChild(saveButton);
            clearCanvas();
            drawElements();
            return;
        }
        // Toggle a zone as no-go dead space (issue #60): the tracker can't be
        // here, so the backend down-weights any floor whose fit lands inside
        // it and snaps a position out to the nearest real zone.
        if (event.target.closest('[data-type="zonetogglenogo"]')) {
            const id = event.target.closest('[data-type="zonetogglenogo"]').getAttribute('data-id');
            if (!finalcords.floor.some(f => sameFloorName(f.name, SelMapName))) return;
            const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
            const zone = floor && (floor.zones || []).find(z => (z.zone_id || z.entity_id) === id);
            if (!zone) return;
            if (zone.no_go) delete zone.no_go; else zone.no_go = true;
            savebuttondiv.appendChild(saveButton);
            clearCanvas();
            drawElements();
            bpsToast(zone.no_go
                ? `"${zone.entity_id}" marked no-go — Save Floor Plan to keep it.`
                : `"${zone.entity_id}" is no longer no-go — Save Floor Plan to keep it.`);
            return;
        }
        if (event.target.closest('[data-type="editsubzone"]')) {
            const idToEdit = event.target.closest('[data-type="editsubzone"]').getAttribute('data-id');
            const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
            const sub = floor && (floor.subzones || []).find(s => (s.sub_zone_id || s.entity_id) === idToEdit);
            if (sub) beginEditSubZone(sub);
        }
        // Collapse/expand a sidebar zone group. The head also holds the zone's
        // edit/remove buttons, so ignore clicks that landed on an icon button
        // (those run their own handlers above). Toggle the class directly rather
        // than re-rendering so it stays smooth mid-tracking; the next full render
        // reads expandedZones and stays consistent.
        const zoneHead = event.target.closest('[data-type="togglezone"]');
        if (zoneHead && !event.target.closest('.bps-icon-btn') && !event.target.closest('.bps-zone-swatch')) {
            const key = zoneHead.getAttribute('data-key');
            if (expandedZones.has(key)) expandedZones.delete(key);
            else expandedZones.add(key);
            const group = zoneHead.closest('.bps-zone-group');
            if (group) group.classList.toggle('bps-collapsed', !expandedZones.has(key));
            return;
        }
        if (event.target.closest('[data-type="collapse"]')) {
            const collapseDiv = event.target.closest('[data-type="collapse"]');
            const parent = collapseDiv.closest('.fixed'); // Find the nearest parent element to collapseDiv
        
            // Toggle between minimized and normal size
            if (parent.classList.contains('collapsed')) {
                // Reset size
                parent.classList.remove('collapsed');
                parent.style.maxHeight = '80vh'; // Reset height
                parent.querySelectorAll('.space-y-4, #message').forEach(el => {
                    el.style.display = ''; // Show element
                });
            } else {
                // Minimize
                parent.classList.add('collapsed');
                const computedStyleCD = window.getComputedStyle(collapseDiv);
                const computedStyleP = window.getComputedStyle(parent);
                const newheight = parseFloat(computedStyleCD.height) + parseFloat(computedStyleP.paddingTop) + parseFloat(computedStyleP.paddingBottom) - parseFloat(computedStyleCD.paddingBottom);
                parent.style.maxHeight = `${newheight}px`; // Adjust height to collapseDiv
                parent.querySelectorAll('.space-y-4, #message').forEach(el => {
                    el.style.display = 'none'; // Hide element
                });
            }
        }
    });

    // =================================================================
    // Clear canvas functionality
    // =================================================================

    clearCanvasButton.addEventListener('click', () => {
        if (!checkCanvasImage()) return;
        cancelFloorPicture(false);
        floorImageSeq++; // a floor still downloading must not come back
        removeListeners();
        drawAreaButton.remove();
        drawSubZoneButton.remove();
        addDeviceButton.remove();
        clearCanvasButton.remove();
        SetScaleButton.remove();
        adjustZonesButton.remove();
        adjustSubZonesButton.remove();
        saveButton.remove();
        deleteButton.remove();
        view.zoom = 1;
        view.x = 0;
        view.y = 0;
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        mapname.value = "";
        SelMapName = "";
        // Clearing starts over: an uploaded picture not saved yet goes too.
        // Left pending, the robot survey would wait on it for good, and a save
        // still on its way (which keeps new_floor once the floor moved on)
        // couldn't say it was sent.
        new_floor = false;
        upload.value = "";
        buttonreset();
        mapSelector.selectedIndex = 0;
        renderEntityTree(null);
        const issues = document.getElementById("scannerissues");
        if (issues) issues.innerHTML = ""; // clear stale mismatch warnings + Re-link buttons
        // No floor is loaded now, so drop the floor-scoped "not reporting" heads-up
        // (Clear Canvas doesn't route through drawElements, which would re-scope it).
        const linking = document.getElementById("scannerlinking");
        if (linking) linking.innerHTML = "";
        floorEditUpdate();
    });

    function clearCanvas(){
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.setTransform(view.zoom, 0, 0, view.zoom, view.x, view.y);
        if (mapReady()) {
            ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
        }
        messdiv.innerHTML = "";
    }

    // =================================================================
    // Draw zones
    // =================================================================

    // Zones are polygons: click to add vertices, drag a vertex to move it,
    // drag the shape's inside to move the whole zone. Legacy zones (from the
    // old rectangle tool) stored their four corners in scan order; new zones
    // carry poly: true and keep the order they were drawn in.
    let zonePoints = [];
    let selectedVertex = null;
    let draggingZone = false;
    let dragLast = null;
    let zoneInputElement = null; // För att hantera input-fältet
    let zoneCancelBtn = null; // floating X that cancels the current draw/edit
    // What the polygon editor is currently building/editing:
    //   {kind:'zone'|'subzone', id:<existing id|null>, parent, parentPoints, color}
    // New zones/sub-zones have id null; sidebar "edit" loads an existing id.
    let editTarget = null;

    const handleSize = 15;
    const MAX_ZONE_POINTS = 12; // corner cap for a zone or sub-zone

    // Points in drawable perimeter order for both formats.
    function zonePerimeterPoints(zone) {
        const pts = zone.cords || [];
        if (!zone.poly && pts.length === 4) {
            return [pts[0], pts[1], pts[3], pts[2]]; // legacy TL,TR,BL,BR
        }
        return pts;
    }

    function pointInPolygon(x, y, pts) {
        let inside = false;
        for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
            const intersects = (pts[i].y > y) !== (pts[j].y > y)
                && x < ((pts[j].x - pts[i].x) * (y - pts[i].y)) / (pts[j].y - pts[i].y) + pts[i].x;
            if (intersects) inside = !inside;
        }
        return inside;
    }

    function zoneMousePos(event) {
        const world = worldFromEvent(event);
        return {
            x: Math.max(0, Math.min(canvas.width, world.x)),
            y: Math.max(0, Math.min(canvas.height, world.y)),
        };
    }

    const createSubZoneId = () => `subzone_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;

    // Each sub-zone gets its own hue so overlapping ones stay distinguishable.
    // Vibrant (high saturation) so sub-zones stand out against zones' faint tint.
    function randomZoneColor() {
        return `hsl(${Math.floor(Math.random() * 360)}, 95%, 50%)`;
    }

    // Nearest point on segment ab to p.
    function projectPointToSegment(p, a, b) {
        const dx = b.x - a.x, dy = b.y - a.y;
        const len2 = dx * dx + dy * dy;
        if (len2 === 0) return { x: a.x, y: a.y };
        let t = ((p.x - a.x) * dx + (p.y - a.y) * dy) / len2;
        t = Math.max(0, Math.min(1, t));
        return { x: a.x + t * dx, y: a.y + t * dy };
    }

    // Keep a point inside a polygon: unchanged when inside, else projected onto
    // the nearest edge. This is how a sub-zone corner is stopped from leaving
    // its parent zone (the client-side mirror of the backend's snap-into-zone).
    function clampPointToPolygon(pt, polyPts) {
        if (!polyPts || polyPts.length < 3) return pt;
        if (pointInPolygon(pt.x, pt.y, polyPts)) return pt;
        let best = null, bestD = Infinity;
        for (let i = 0, j = polyPts.length - 1; i < polyPts.length; j = i++) {
            const proj = projectPointToSegment(pt, polyPts[j], polyPts[i]);
            const d = Math.hypot(proj.x - pt.x, proj.y - pt.y);
            if (d < bestD) { bestD = d; best = proj; }
        }
        return best || pt;
    }

    // A sub-zone's points are constrained to its parent zone; a main zone's are
    // only clamped to the canvas (already done by zoneMousePos).
    function constrainForEdit(pos) {
        if (editTarget && editTarget.kind === 'subzone' && editTarget.parentPoints) {
            return clampPointToPolygon(pos, editTarget.parentPoints);
        }
        return pos;
    }

    // True when p is inside the polygon or essentially on its edge. Used for
    // whole-shape sub-zone drags: a strict inside test would reject the move as
    // soon as any corner sits on the parent boundary (which clamping puts there),
    // so a sub-zone traced along a wall could never be moved.
    function insideOrOnParent(p, poly) {
        if (!poly) return true;
        const c = clampPointToPolygon(p, poly);
        return Math.hypot(c.x - p.x, c.y - p.y) <= 0.75;
    }

    // Topmost saved zone (last drawn) whose polygon contains pos.
    function hitZoneAt(pos) {
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        if (!floor) return null;
        const zones = floor.zones || [];
        for (let i = zones.length - 1; i >= 0; i--) {
            const pts = zonePerimeterPoints(zones[i]);
            if (pts.length >= 3 && pointInPolygon(pos.x, pos.y, pts)) return zones[i];
        }
        return null;
    }

    function attachZoneHandlers() {
        canvas.addEventListener("mousedown", zoneMouseDown);
        canvas.addEventListener("mousemove", zoneMouseMove);
        canvas.addEventListener("mouseup", zoneMouseUp);
        canvas.addEventListener("contextmenu", zoneUndoPoint);
    }

    drawAreaButton.addEventListener("click", () => {
        if (!checkCanvasImage()) return;
        // The tool button only STARTS the tool; the map's ✓ Save / ✕ Cancel
        // commit or discard. Re-clicking while active is a no-op (don't reset).
        if (drawAreaButton.dataset.active === 'true') return;
        removeListeners();
        clearCanvas();
        drawElements();
        buttonreset();
        zonePoints = [];
        selectedVertex = null;
        draggingZone = false;
        editTarget = { kind: 'zone', id: null };
        attachZoneHandlers();
        drawAreaButton.setAttribute('data-active', 'true');
        // Repaint now the tool is active so receivers drop out immediately
        // (the repaint above ran before data-active flipped).
        clearCanvas(); drawElements();
        messdiv.innerHTML = '<h4 class="font-medium mb-2">Instructions</h4><p class="text-sm text-gray-500">Click the floor image to place the zone\'s corners, one by one — any shape with three or more corners works. Drag a corner to adjust it, or drag the inside of the zone to move the whole zone. Right-click a corner to delete it. Enter the zone name (matching your Home Assistant areas is a good idea), then press ✓ Save. Press Esc or ✕ Cancel to back out.</p>';
    });

    // Sub-zone tool: draw a polygon inside a chosen parent zone (a couch, a
    // desk). Shares the polygon editor with Draw Zone; the difference is a
    // parent that every corner is clamped inside, and a random color.
    drawSubZoneButton.addEventListener("click", () => {
        if (!checkCanvasImage()) return;
        if (drawSubZoneButton.dataset.active === 'true') return; // active: use ✓ Save / ✕ Cancel
        const floor = finalcords.floor.find(f => sameFloorName(f.name, mapname.value));
        if (!floor || !((floor.zones || []).length)) {
            bpsToast("Draw at least one zone first — a sub-zone is placed inside a zone.");
            return;
        }
        removeListeners();
        clearCanvas();
        drawElements();
        buttonreset();
        zonePoints = [];
        selectedVertex = null;
        draggingZone = false;
        editTarget = { kind: 'subzone', id: null, parent: null, parentPoints: null, color: randomZoneColor() };
        attachZoneHandlers();
        drawSubZoneButton.setAttribute('data-active', 'true');
        // Repaint now the tool is active so receivers drop out immediately.
        clearCanvas(); drawElements();
        messdiv.innerHTML = '<h4 class="font-medium mb-2">Instructions</h4><p class="text-sm text-gray-500">Click inside the zone you want to add a sub-zone to — that becomes its parent — then keep clicking to place corners (they stay inside the parent). Drag a corner to adjust it, drag the inside to move it, right-click a corner to delete it. Name it (e.g. Couch), then press ✓ Save. Press Esc or ✕ Cancel to back out.</p>';
    });

    // Commit the polygon in the editor into finalcords: add a new zone/sub-zone,
    // or update the existing one when editTarget.id is set.
    function finalizeShape() {
        if (!mapname.value) { bpsToast("Please enter a floor name!"); return false; }
        SelMapName = mapname.value;
        const isSub = !!(editTarget && editTarget.kind === 'subzone');
        if (zonePoints.length < 3) {
            bpsToast((isSub ? "A sub-zone" : "A zone") + " needs at least three corners.");
            return false;
        }
        const nameEl = document.getElementById('zoneName');
        const name = (nameEl ? nameEl.value : "").trim();
        if (!name) { bpsToast("Please provide a name."); return false; }
        const cords = zonePoints.map(p => ({ x: p.x, y: p.y }));
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));

        if (isSub) {
            if (!editTarget.parent) { bpsToast("Click inside a zone first to choose the sub-zone's parent."); return false; }
            if (!floor) { bpsToast("Select a floor first."); return false; }
            if (!Array.isArray(floor.subzones)) floor.subzones = [];
            if (editTarget.id) {
                const sz = floor.subzones.find(s => (s.sub_zone_id || s.entity_id) === editTarget.id);
                if (sz) { sz.entity_id = name; sz.cords = cords; sz.parent = editTarget.parent; sz.poly = true; }
            } else {
                floor.subzones.push({
                    sub_zone_id: createSubZoneId(),
                    entity_id: name,
                    parent: editTarget.parent,
                    poly: true,
                    color: editTarget.color || randomZoneColor(),
                    cords,
                });
            }
            savebuttondiv.appendChild(saveButton);
            bpsToast(`Sub-zone saved: ${name}`);
            return true;
        }

        // Main zone: update in place when editing, else add a new one.
        if (editTarget && editTarget.id) {
            const z = floor && (floor.zones || []).find(zz => (zz.zone_id || zz.entity_id) === editTarget.id);
            if (z) { z.entity_id = name; z.cords = cords; z.poly = true; }
            savebuttondiv.appendChild(saveButton);
            bpsToast(`Zone saved: ${name}`);
            return true;
        }
        zoneName = name;
        const newZone = { zone_id: createZoneId(), entity_id: name, poly: true, cords };
        if (addDataToFloor(finalcords, SelMapName, "zones", newZone)) {
            bpsToast(`Zone saved: ${name}`);
            return true;
        }
        return false;
    }

    // Discard the in-progress draw/edit without writing anything to finalcords
    // (an edit works on a copy of the points, so the original is untouched).
    function cancelShapeEdit() {
        removeListeners();
        buttonreset();
        zonePoints = [];
        selectedVertex = null;
        draggingZone = false;
        editTarget = null;
        clearCanvas();
        drawElements();
    }

    // A layout tool that draws on the map is active (draw/edit zone or sub-zone,
    // set scale, place receiver). Used to show the Cancel button and gate Esc.
    function anyLayoutToolActive() {
        return drawAreaButton.dataset.active === 'true'
            || drawSubZoneButton.dataset.active === 'true'
            || SetScaleButton.dataset.active === 'true'
            || addDeviceButton.dataset.active === 'true';
    }

    // Back out of whichever layout tool is active, discarding the in-progress
    // zone/sub-zone/scale/receiver — usable at any point, including before the
    // first corner/dot (where no floating ✕ exists yet). Reached from the ✕
    // Cancel button on the map and from the Esc key.
    function cancelActiveTool() {
        if (!anyLayoutToolActive()) return;
        removeListeners();
        buttonreset();          // resets tool buttons + hides the floating inputs/✕
        zonePoints = [];
        selectedVertex = null;
        draggingZone = false;
        editTarget = null;
        startPoint = null;
        endPoint = null;
        countclick = 0;         // reset the scale click toggle so the next session starts fresh
        tmpcords = null;
        receiverName = "";
        clearCanvas();
        drawElements();         // repaints with all tools off; also hides the Cancel button
    }
    if (cancelToolBtn) cancelToolBtn.addEventListener('click', cancelActiveTool);
    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        // A confirm dialog owns Esc while open — don't also cancel the tool.
        if (document.querySelector('.bps-modal-overlay')) return;
        if (anyLayoutToolActive()) cancelActiveTool();
    });

    // Commit the active layout tool — the map's green ✓ Save button (the tool
    // buttons themselves only start a tool now, they no longer double as Save).
    // Each commit validates and, on success, tears down (removeListeners +
    // buttonreset + repaint); on failure it toasts and leaves the tool active.
    function finalizeShapeAndReset() {
        if (finalizeShape()) {
            removeListeners();
            buttonreset();
            if (zoneInputElement) zoneInputElement.value = "";
            zonePoints = [];
            editTarget = null;
            clearCanvas();
            drawElements();
        }
    }
    function saveReceiver() {
        if (!mapname.value) { bpsToast("Floor name must be set."); return; }
        SelMapName = mapname.value;
        receiverName = getPickedReceiverName();
        if (!tmpcords || !Number.isFinite(tmpcords.x) || !Number.isFinite(tmpcords.y)) {
            bpsToast("Receiver coordinates must be set — click the floorplan first.");
            return;
        }
        if (!receiverName) {
            bpsToast("Select a receiver from the list (or pick Custom name… and type one).");
            return;
        }
        const newReceiver = { entity_id: receiverName, cords: tmpcords };
        // Optional mount height (m). Empty = unknown: distances stay slant
        // ranges and calibration truth stays 2D, exactly as before.
        // badInput = unparsable content reading back as "": reject it rather
        // than silently placing the receiver without the height typed in.
        if (receiverHeightInput && receiverHeightInput.validity.badInput) {
            bpsToast("Mount height must be a number between 0 and 10 metres.");
            return;
        }
        const heightRaw = receiverHeightInput ? receiverHeightInput.value.trim() : "";
        if (heightRaw !== "") {
            const h = parseFloat(heightRaw);
            if (!Number.isFinite(h) || h < 0 || h > 10) {
                bpsToast("Mount height must be a number between 0 and 10 metres.");
                return;
            }
            newReceiver.height = h;
        }
        // Committing: drop the placement click listener up front. On a duplicate
        // name addDataToFloor itself toasts + resets the UI and returns false, so
        // removing here (not only in the success branch) avoids stranding the
        // listener while the tool already looks inactive.
        removeListeners();
        if (addDataToFloor(finalcords, SelMapName, "receivers", newReceiver)) {
            buttonreset();
            clearCanvas();
            drawElements();
        }
    }
    function saveActiveTool() {
        if (drawAreaButton.dataset.active === 'true' || drawSubZoneButton.dataset.active === 'true') {
            finalizeShapeAndReset();
        } else if (SetScaleButton.dataset.active === 'true') {
            saveScale();
        } else if (addDeviceButton.dataset.active === 'true') {
            saveReceiver();
        }
    }
    if (saveToolBtn) saveToolBtn.addEventListener('click', saveActiveTool);

    // Header toggle: turn every zone's colour on or off at once. If any zone is
    // currently coloured, this removes them all; if all are already removed, it
    // restores them.
    if (zoneColorsToggle) zoneColorsToggle.addEventListener('click', () => {
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        const zones = (floor && floor.zones) || [];
        if (!zones.length) return;
        const anyColored = zones.some(z => !z.uncolored);
        zones.forEach(z => { z.uncolored = anyColored; });
        savebuttondiv.appendChild(saveButton);
        // redrawAll, not a bare clearCanvas+drawElements: the history trail and
        // its marker are painted by drawHistoryOverlay and would be wiped with
        // nothing to bring them back until the next unrelated repaint.
        redrawAll();
    });

    // Load a saved zone/sub-zone into the polygon editor (reusing the draw
    // machinery); the matching tool button flips to its "Save" state so the
    // next click on it commits the edit in place.
    function beginEditZone(zone) {
        if (!checkCanvasImage()) return;
        removeListeners();
        buttonreset();
        SelMapName = mapname.value || SelMapName;
        zonePoints = zonePerimeterPoints(zone).map(p => ({ x: p.x, y: p.y }));
        selectedVertex = null;
        draggingZone = false;
        editTarget = { kind: 'zone', id: zone.zone_id || zone.entity_id };
        attachZoneHandlers();
        drawAreaButton.setAttribute('data-active', 'true');
        drawZonePreview();
        const zn = document.getElementById('zoneName');
        if (zn) zn.value = zone.entity_id || "";
        messdiv.innerHTML = '<h4 class="font-medium mb-2">Editing zone</h4><p class="text-sm text-gray-500">Drag a corner to move it, drag the inside to move the whole zone, right-click a corner to delete it, or click empty space to add one. Press ✓ Save to keep the changes.</p>';
    }

    function beginEditSubZone(sub) {
        if (!checkCanvasImage()) return;
        removeListeners();
        buttonreset();
        SelMapName = mapname.value || SelMapName;
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        const parentZone = floor && (floor.zones || []).find(z => (z.zone_id || z.entity_id) === sub.parent);
        zonePoints = (sub.cords || []).map(p => ({ x: p.x, y: p.y }));
        selectedVertex = null;
        draggingZone = false;
        editTarget = {
            kind: 'subzone',
            id: sub.sub_zone_id || sub.entity_id,
            parent: sub.parent,
            parentPoints: parentZone ? zonePerimeterPoints(parentZone).map(p => ({ x: p.x, y: p.y })) : null,
            color: sub.color || randomZoneColor(),
        };
        attachZoneHandlers();
        drawSubZoneButton.setAttribute('data-active', 'true');
        drawZonePreview();
        const zn = document.getElementById('zoneName');
        if (zn) zn.value = sub.entity_id || "";
        messdiv.innerHTML = '<h4 class="font-medium mb-2">Editing sub-zone</h4><p class="text-sm text-gray-500">Corners stay inside the parent zone. Drag a corner, drag the inside to move it, right-click a corner to delete it. Press ✓ Save to keep the changes.</p>';
    }

    function zoneMouseDown(event) {
        if (event.button !== 0) return; // left button only; right-click deletes via zoneUndoPoint
        const pos = zoneMousePos(event);

        // Sub-zone: the first click chooses the parent zone and seeds corner 1.
        if (editTarget && editTarget.kind === 'subzone' && !editTarget.parent) {
            const parent = hitZoneAt(pos);
            if (!parent) { bpsToast("Click inside the zone you want to add a sub-zone to."); return; }
            if (!parent.zone_id) parent.zone_id = createZoneId();
            editTarget.parent = parent.zone_id; // stable id, survives renames / same-named zones
            editTarget.parentPoints = zonePerimeterPoints(parent).map(p => ({ x: p.x, y: p.y }));
            zonePoints = [clampPointToPolygon(pos, editTarget.parentPoints)];
            drawZonePreview();
            return;
        }

        selectedVertex = null;
        draggingZone = false;

        for (let i = 0; i < zonePoints.length; i++) {
            if (Math.hypot(zonePoints[i].x - pos.x, zonePoints[i].y - pos.y) <= handleSize * 2) {
                selectedVertex = i;
                return;
            }
        }
        if (zonePoints.length >= 3 && pointInPolygon(pos.x, pos.y, zonePoints)) {
            draggingZone = true;
            dragLast = pos;
            return;
        }
        if (zonePoints.length >= MAX_ZONE_POINTS) {
            bpsToast(`A zone or sub-zone can have at most ${MAX_ZONE_POINTS} corners.`);
            return;
        }
        zonePoints.push(constrainForEdit(pos));
        drawZonePreview();
    }

    function zoneMouseMove(event) {
        if (selectedVertex === null && !draggingZone) return;
        const pos = zoneMousePos(event);

        if (selectedVertex !== null) {
            zonePoints[selectedVertex] = constrainForEdit(pos);
        } else if (draggingZone) {
            let dx = pos.x - dragLast.x;
            let dy = pos.y - dragLast.y;
            if (editTarget && editTarget.kind === 'subzone' && editTarget.parentPoints) {
                // Move only if every corner stays inside the parent zone, so the
                // sub-zone keeps its shape and never leaks out of its parent.
                const moved = zonePoints.map(p => ({ x: p.x + dx, y: p.y + dy }));
                if (moved.every(p => insideOrOnParent(p, editTarget.parentPoints))) {
                    zonePoints = moved;
                    dragLast = pos;
                }
            } else {
                // Main zone: clamp the translation so no corner can leave the
                // canvas — a corner outside the visible area can't be grabbed.
                const xs = zonePoints.map(p => p.x);
                const ys = zonePoints.map(p => p.y);
                dx = Math.max(-Math.min(...xs), Math.min(canvas.width - Math.max(...xs), dx));
                dy = Math.max(-Math.min(...ys), Math.min(canvas.height - Math.max(...ys), dy));
                zonePoints = zonePoints.map(p => ({ x: p.x + dx, y: p.y + dy }));
                dragLast = pos;
            }
        }
        drawZonePreview();
    }

    function zoneMouseUp() {
        selectedVertex = null;
        draggingZone = false;
        dragLast = null;
    }

    function zoneUndoPoint(event) {
        event.preventDefault();
        if (!zonePoints.length) return;
        const pos = zoneMousePos(event);
        let idx = -1;
        for (let i = 0; i < zonePoints.length; i++) {
            if (Math.hypot(zonePoints[i].x - pos.x, zonePoints[i].y - pos.y) <= handleSize * 2) {
                idx = i;
                break;
            }
        }
        if (idx < 0) {
            // Missed every handle: while drawing a NEW shape this undoes the last
            // placed corner; when editing an existing shape a stray right-click
            // off a corner does nothing.
            if (!(editTarget && !editTarget.id)) return;
            idx = zonePoints.length - 1;
        }
        zonePoints.splice(idx, 1);
        // Deleting the very last corner cancels the whole add/edit; anything
        // above that just removes the clicked corner (you can go below three
        // while editing — Save still requires three).
        if (!zonePoints.length) {
            cancelShapeEdit();
            return;
        }
        drawZonePreview();
    }

    function drawZonePreview() {
        clearCanvas();
        drawElements();

        // Create the input field and place it above the zone
        if (!zoneInputElement) {
            zoneInputElement = document.createElement("input");
            zoneInputElement.type = "text";
            zoneInputElement.id = "zoneName";
            zoneInputElement.placeholder = "Name";
            zoneInputElement.classList.add("zone-input");
            document.body.appendChild(zoneInputElement);
        }
        if (!zoneCancelBtn) {
            zoneCancelBtn = document.createElement("button");
            zoneCancelBtn.type = "button";
            zoneCancelBtn.textContent = "✕";
            zoneCancelBtn.title = "Cancel (discard this zone / sub-zone)";
            zoneCancelBtn.classList.add("zone-cancel-btn");
            zoneCancelBtn.addEventListener("click", cancelShapeEdit);
            document.body.appendChild(zoneCancelBtn);
        }

        if (!zonePoints.length) {
            zoneInputElement.style.display = "none";
            zoneCancelBtn.style.display = "none";
            return;
        }

        // Show first so offsetWidth/Height are measurable, then position.
        zoneInputElement.style.position = "absolute";
        zoneInputElement.style.display = "block";
        zoneCancelBtn.style.position = "absolute";
        zoneCancelBtn.style.display = "block";

        const cx = zonePoints.reduce((s, p) => s + p.x, 0) / zonePoints.length;
        const topY = Math.min(...zonePoints.map(p => p.y));
        const botY = Math.max(...zonePoints.map(p => p.y));

        // Keep the name field (+ its ✕) ON the map. Prefer just above the zone;
        // if that would clip off the top of the map, drop it just below the
        // zone instead; and if the zone spans the whole map height, clamp it
        // inside as a last resort. Also clamp horizontally so an edge zone's
        // field never spills off the side (issue: name field shown off-map).
        const rect = canvas.getBoundingClientRect();
        const mapLeft = rect.left + window.scrollX;
        const mapTop = rect.top + window.scrollY;
        const M = 6; // margin from the map edges
        const groupW = zoneInputElement.offsetWidth + 4 + zoneCancelBtn.offsetWidth;
        const groupH = Math.max(zoneInputElement.offsetHeight, zoneCancelBtn.offsetHeight);
        const minTop = mapTop + M;
        const maxTop = mapTop + rect.height - groupH - M;
        const aboveTop = cssFromWorld(cx, topY).top - groupH - M;
        const belowTop = cssFromWorld(cx, botY).top + M;
        let top;
        if (aboveTop >= minTop) top = aboveTop;            // room above the zone
        else if (belowTop <= maxTop) top = belowTop;       // else below the zone
        else top = Math.min(Math.max(aboveTop, minTop), maxTop); // clamp inside

        let left = cssFromWorld(cx, topY).left - 40;
        left = Math.min(Math.max(left, mapLeft + M), mapLeft + rect.width - groupW - M);

        zoneInputElement.style.left = `${left}px`;
        zoneInputElement.style.top = `${top}px`;
        // X button hugging the name field's top-right corner.
        zoneCancelBtn.style.left = `${left + zoneInputElement.offsetWidth + 4}px`;
        zoneCancelBtn.style.top = `${top}px`;

        // Draw the polygon so far
        ctx.beginPath();
        ctx.moveTo(zonePoints[0].x, zonePoints[0].y);
        for (let i = 1; i < zonePoints.length; i++) {
            ctx.lineTo(zonePoints[i].x, zonePoints[i].y);
        }
        const shapeColor = (editTarget && editTarget.kind === 'subzone') ? (editTarget.color || "#3f51b5") : "red";
        if (zonePoints.length >= 3) {
            ctx.closePath();
            ctx.save();
            ctx.globalAlpha = 0.12; // shows where the shape can be dragged
            ctx.fillStyle = shapeColor;
            ctx.fill();
            ctx.restore();
        }
        ctx.strokeStyle = shapeColor;
        ctx.lineWidth = 2;
        ctx.stroke();

        // Draw handles on every corner
        zonePoints.forEach(point => {
            ctx.beginPath();
            ctx.arc(point.x, point.y, handleSize, 0, Math.PI * 2);
            ctx.fillStyle = shapeColor;
            ctx.fill();
        });
    }

    // =================================================================
    // Set the scale for the floor
    // =================================================================

    let startPoint = null;
    let endPoint = null;
    let scaleInputElement = null; 

    SetScaleButton.addEventListener("click", () => {
        if (!checkCanvasImage()) return;
        if (SetScaleButton.dataset.active === 'true') return; // active: use ✓ Save / ✕ Cancel
        removeListeners();
        clearCanvas();
        drawElements();
        buttonreset();
        startPoint = null;
        endPoint = null;
        countclick = 0; // reset the start/end toggle so a stale "1" (from a prior
                        // session abandoned after the first point) can't skip
                        // setting startPoint and crash the next scale click.

        canvas.addEventListener("mousedown", startDrawingScale);
        canvas.addEventListener("mouseup", endDrawingScale);
        SetScaleButton.setAttribute('data-active', 'true');
        // Repaint now the tool is active so receivers drop out immediately —
        // scale drawing paints the dots/line directly and never calls
        // drawElements, so without this the guard would never run. Set the
        // instructions AFTER this — clearCanvas() blanks the message panel.
        clearCanvas(); drawElements();
        messdiv.innerHTML = '<h4 class="font-medium mb-2">Instructions</h4><p class="text-sm text-gray-500">Set the scale by clicking on the desired starting point and then again on the desired end point. Enter the actual (real-world) distance in the input element, then press ✓ Save. Press Esc or ✕ Cancel to back out.</p>';
    });

    let countclick = 0;
    function startDrawingScale(event) {
        if(countclick === 0){
            startPoint = worldFromEvent(event);
            isDrawing = false;
            countclick++; // Add one to variable

            //Draw starting point
            const ctx = canvas.getContext('2d');
            ctx.fillStyle = 'red'; // Set fill color
            ctx.beginPath(); // Draw a circle
            ctx.arc(startPoint.x, startPoint.y, 10, 0, Math.PI * 2); // Rita en cirkel
            ctx.fill(); // Fill circle

            return;
        }
        if(countclick === 1){
            isDrawing = true;
            countclick = 0;
        }
    }

    function endDrawingScale(event) {
        if (!isDrawing) return;
        endPoint = worldFromEvent(event);
        isDrawing = false;

        if (startPoint.x === endPoint.x && startPoint.y === endPoint.y) {
            console.log("No line drawn")
            return;
        }

        ctx.beginPath();
        ctx.moveTo(startPoint.x, startPoint.y);
        ctx.lineTo(endPoint.x, endPoint.y);
        ctx.strokeStyle = "red"; // Make line red
        ctx.lineWidth = 4;       // Set thickness of line
        ctx.stroke();

        // Create input field and place it above line
        if (!scaleInputElement) {
            scaleInputElement = document.createElement("input");
            scaleInputElement.type = "number";
            scaleInputElement.id = "scaleValue";
            scaleInputElement.placeholder = "m";
            scaleInputElement.classList.add("scale-input");
            document.body.appendChild(scaleInputElement);
        }

        const lineMidpoint = {
            x: (startPoint.x + endPoint.x) / 2,
            y: (startPoint.y + endPoint.y) / 2
        };
        
        const css = cssFromWorld(lineMidpoint.x, lineMidpoint.y);

        scaleInputElement.style.left = `${css.left - scaleInputElement.offsetWidth / 2 + 40}px`;
        scaleInputElement.style.top = `${css.top - 40}px`;
        scaleInputElement.style.display = "block";
        scaleInputElement.style.position = "absolute";
        scaleInputElement.style.width = "60px";
    }

    function saveScale() {
        if (!startPoint || !endPoint || startPoint.x === endPoint.x || startPoint.y === endPoint.y) {
            bpsToast("Please draw a line first.");
            return;
        }

        const scaleInput = parseFloat(scaleValue.value);
        if (isNaN(scaleInput) || scaleInput <= 0) {
            bpsToast("Please enter the actual length in meters.");
            return;
        }

        if (!mapname.value) {
            bpsToast("Floor name must be set.");
            return;
        }
        SelMapName = mapname.value;

        const dx = endPoint.x - startPoint.x;
        const dy = endPoint.y - startPoint.y;
        const lineLength = Math.sqrt(dx * dx + dy * dy); // Calculate length of drawn line
        (`Line length: ${lineLength}`);
        
        // Save scale
        myScaleVal = lineLength / scaleInput;
        if(addDataToFloor(finalcords, SelMapName, "scale", myScaleVal)){
            removeListeners(); // tear down the scale mousedown/up handlers
            buttonreset(); //Reset buttons
            clearCanvas(); //Clear canvas
            drawElements(); //Draw elements
        }
    }
    // =================================================================

    // =================================================================
    // Place receiver functionality
    // =================================================================

    let entityInput = null; // Floating receiver picker (search + select + custom input)
    let receiverSelect = null;
    let receiverCustomInput = null;
    let receiverSearchInput = null;
    let receiverHeightInput = null; // optional mount height (m) for the new receiver
    let receiverCancelBtn = null; // X that cancels receiver placement
    let availableReceiverNames = []; // unplaced receiver names, for the search filter
    const CUSTOM_RECEIVER_OPTION = "__custom__";

    function getPickedReceiverName() {
        if (!receiverSelect) return "";
        if (receiverSelect.value === CUSTOM_RECEIVER_OPTION) {
            return receiverCustomInput.value.trim();
        }
        return receiverSelect.value.trim();
    }

    // Abort the Place Receiver flow and discard the pending marker.
    function cancelReceiverPlacement() {
        removeListeners();
        buttonreset(); // resets the Place Receiver button and hides the picker
        tmpcords = null;
        receiverName = "";
        clearCanvas();
        drawElements();
    }

    // Render the receiver <option>s, filtered by the search query. Keeps the
    // placeholder and "Custom name…" entries, and preserves the current pick
    // when it still matches the filter.
    function renderReceiverOptions(query = "") {
        if (!receiverSelect) return;
        const q = query.trim().toLowerCase();
        const prev = receiverSelect.value;
        receiverSelect.innerHTML = "";
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "-- Select receiver --";
        receiverSelect.appendChild(placeholder);
        availableReceiverNames
            .filter(name => !q || name.toLowerCase().includes(q))
            .forEach(name => {
                const option = document.createElement("option");
                option.value = name;
                option.textContent = name;
                receiverSelect.appendChild(option);
            });
        const custom = document.createElement("option");
        custom.value = CUSTOM_RECEIVER_OPTION;
        custom.textContent = "Custom name…";
        receiverSelect.appendChild(custom);
        if ([...receiverSelect.options].some(o => o.value === prev)) {
            receiverSelect.value = prev;
        } else {
            receiverSelect.value = "";
            if (receiverCustomInput) receiverCustomInput.style.display = "none";
        }
    }

    function populateReceiverSelect() {
        // A receiver physically exists on one floor: placing the same name on
        // several floors makes them compete for the tracker's floor. Hide
        // names placed on ANY floor; "Custom name…" remains the escape hatch.
        const placedAnywhere = new Set();
        if (Array.isArray(finalcords.floor)) {
            finalcords.floor.forEach(floor => {
                (floor.receivers || []).forEach(r => placedAnywhere.add(r.entity_id));
            });
        }
        availableReceiverNames = receiverOptions.filter(name => !placedAnywhere.has(name));
        if (receiverSearchInput) receiverSearchInput.value = "";
        renderReceiverOptions("");
        if (receiverCustomInput) {
            receiverCustomInput.value = "";
            receiverCustomInput.style.display = "none";
        }
        if (receiverHeightInput) receiverHeightInput.value = "";
    }

    addDeviceButton.addEventListener('click', () => {
        if (!checkCanvasImage()) return;
        if (addDeviceButton.dataset.active === 'true') return; // active: use ✓ Save / ✕ Cancel
        removeListeners();
        receiverName = "";
        buttonreset();

        // A new placement session must not inherit coordinates or a
        // picked name from the previous one.
        tmpcords = null;
        if (receiverSelect) populateReceiverSelect();
        canvas.addEventListener('click', placeReceiver);
        addDeviceButton.setAttribute('data-active', 'true');
        // Repaint so receivers show immediately: we may have switched here
        // from a geometry tool that hid them, and Place Receiver needs the
        // existing receivers visible to position the new one. (This handler
        // otherwise never repaints until the first floorplan click.) Set the
        // instructions AFTER this — clearCanvas() blanks the message panel.
        clearCanvas(); drawElements();
        messdiv.innerHTML = '<h4 class="font-medium mb-2">Instructions</h4><p class="text-sm text-gray-500">Place a BLE receiver by clicking its location on the floorplan, then pick it from the list. The list shows every receiver Bermuda currently reports (the part after "_distance_to_" in its sensors); receivers already placed on any floor are hidden, since a receiver belongs to one floor. Pick "Custom name…" to type a name manually, then press ✓ Save. Press Esc or ✕ Cancel to back out.</p>';
    });

    // =================================================================
    // Placera en BLE mottagare
    // =================================================================

    function placeReceiver(event) {

        clearCanvas(); // Remove all drawn elements from canvas
        const pos = zoneMousePos(event);

        drawElements(pos.x, pos.y, "receiver");

        if (!entityInput) {
            entityInput = document.createElement("div");
            entityInput.classList.add("rec-input-wrap");

            receiverSearchInput = document.createElement("input");
            receiverSearchInput.type = "text";
            receiverSearchInput.id = "receiverSearch";
            receiverSearchInput.placeholder = "Search receivers…";
            receiverSearchInput.classList.add("rec-input");
            receiverSearchInput.addEventListener("input", () => renderReceiverOptions(receiverSearchInput.value));

            receiverSelect = document.createElement("select");
            receiverSelect.id = "receiverName";
            receiverSelect.classList.add("rec-input");
            receiverSelect.addEventListener("change", () => {
                const custom = receiverSelect.value === CUSTOM_RECEIVER_OPTION;
                receiverCustomInput.style.display = custom ? "block" : "none";
                if (custom) receiverCustomInput.focus();
            });

            receiverCustomInput = document.createElement("input");
            receiverCustomInput.type = "text";
            receiverCustomInput.id = "receiverCustomName";
            receiverCustomInput.placeholder = "Custom name";
            receiverCustomInput.classList.add("rec-input");
            receiverCustomInput.style.display = "none";

            // Optional mount height (m above this floor). Bermuda distances
            // are slant ranges: with the height known, the backend removes the
            // vertical leg before trilateration and calibration judges the
            // pair against the true 3D distance. Editable later from the
            // receiver's row in the Zones & Receivers sidebar.
            receiverHeightInput = document.createElement("input");
            receiverHeightInput.type = "number";
            receiverHeightInput.id = "receiverHeight";
            receiverHeightInput.placeholder = "Mount height m (optional)";
            receiverHeightInput.min = "0";
            receiverHeightInput.max = "10";
            receiverHeightInput.step = "0.1";
            receiverHeightInput.title = "Height above this floor the receiver is mounted at, in metres";
            receiverHeightInput.classList.add("rec-input");

            receiverCancelBtn = document.createElement("button");
            receiverCancelBtn.type = "button";
            receiverCancelBtn.textContent = "✕";
            receiverCancelBtn.title = "Cancel receiver placement";
            receiverCancelBtn.classList.add("zone-cancel-btn", "rec-cancel-btn");
            receiverCancelBtn.addEventListener("click", cancelReceiverPlacement);

            entityInput.appendChild(receiverSearchInput);
            entityInput.appendChild(receiverSelect);
            entityInput.appendChild(receiverCustomInput);
            entityInput.appendChild(receiverHeightInput);
            entityInput.appendChild(receiverCancelBtn);
            document.body.appendChild(entityInput);
            // Populate only on creation; the session-start populate happens
            // in the Place Receiver activation. Repopulating on every canvas
            // click would wipe the user's pick while repositioning.
            populateReceiverSelect();
        }

        const css = cssFromWorld(pos.x + canvas.width * 0.02, pos.y);
        entityInput.style.left = `${css.left + 8}px`;
        entityInput.style.top = `${css.top - 16}px`;
        entityInput.style.display = "flex";
        entityInput.style.position = "absolute";
    }

    // =================================================================
    // Move existing receivers by dragging them on the map
    // =================================================================

    let dragReceiverRef = null;
    let dragOffset = null;
    let dragMoved = false;
    let panState = null;
    let clickCandidate = null;
    let clickDeviceCandidate = null; // tracked device under the cursor at mousedown
    let clickLinkCandidate = null;   // receiver-distance link "a|b" under the cursor at mousedown
    // Robot survey tab: the plan spot under the cursor at mousedown, and where
    // the press landed (an armed "Add a pin" places the pin there).
    let clickSurveySpotCandidate = null;
    let surveyClickPos = null;
    let focusedReceiver = null;
    // A single receiver-distance link isolated by clicking its line or pill:
    // "a|b" (sorted slugs), or null. When set, only that link's line + pill are
    // drawn; every other line is hidden. Cleared by clicking it again, an empty
    // spot, or a receiver.
    let focusedRecDistLink = null;
    // World-space rects of the receiver-distance lines/pills as last drawn, so
    // the line/pill hit-test matches exactly what is on screen. Rebuilt every
    // drawReceiverDistances; emptied when the overlay draws nothing.
    let recDistDrawn = [];
    // Receiver-distance link "a|b" under the cursor: its distance pill shows on
    // hover (pills are hidden by default to keep a dense floor's overview
    // readable — details on demand).
    let hoveredRecDistLink = null;
    let hoveredReceiver = null; // receiver under the cursor; its name shows (names are hidden otherwise)
    // Sidebar zone groups the user has expanded, keyed by zone id (synthetic
    // "__unzoned__" / "__orphan_subs__" keys for the two special groups). Groups
    // start COLLAPSED on every page load (this set begins empty and is not
    // persisted), so the sidebar opens compact; the user expands the ones they
    // want. Kept outside the DOM so expansions survive the frequent full
    // re-renders of the tree (each tracking tick rebuilds it) within a session.
    const expandedZones = new Set();
    // Which sidebar group a receiver renders under. Mirrors renderEntityTree's
    // greedy assignment: the first zone (in order) whose polygon contains the
    // receiver claims it; otherwise it falls to the per-floor "No zone" group.
    function groupKeyForReceiver(floor, recEntityId) {
        if (!floor) return null;
        const rec = (floor.receivers || []).find(r => r && r.entity_id === recEntityId && r.cords);
        if (!rec) return null;
        for (const zone of (floor.zones || [])) {
            const pts = zonePerimeterPoints(zone);
            if (pts.length >= 3 && pointInPolygon(rec.cords.x, rec.cords.y, pts)) {
                return zone.zone_id || zone.entity_id;
            }
        }
        return `__unzoned__::${floor.name || ""}`;
    }
    // Expand the sidebar group holding a receiver so selecting it on the map
    // reveals it in the list. No-op when the group is already open or the id is
    // null (e.g. clearing focus).
    function expandGroupForReceiver(recEntityId) {
        if (!recEntityId) return;
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        const key = groupKeyForReceiver(floor, recEntityId);
        if (key) expandedZones.add(key);
    }
    const moveToggle = document.getElementById("moveToggle");
    const viewReset = document.getElementById("viewReset");

    function drawToolActive() {
        return drawAreaButton.dataset.active === 'true'
            || drawSubZoneButton.dataset.active === 'true'
            || addDeviceButton.dataset.active === 'true'
            || SetScaleButton.dataset.active === 'true';
    }

    // Receivers are not drawn while laying out geometry (adjust preview, or
    // drawing/editing a zone/sub-zone, or setting the scale). This is the single
    // source of truth for BOTH rendering and hit-testing, so a receiver is
    // clickable exactly when it is visible. (Place Receiver is excluded: there
    // the receivers stay visible.)
    function receiversHidden() {
        return !!adjustPreview
            || drawAreaButton.dataset.active === 'true'
            || drawSubZoneButton.dataset.active === 'true'
            || SetScaleButton.dataset.active === 'true';
    }

    function hitReceiverAt(pos) {
        // Hidden receivers must not be clickable/draggable — only what's on
        // screen can be hit (mirrors the render guard exactly).
        if (receiversHidden()) return null;
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        if (!floor) return null;
        const hitRadius = canvas.width * 0.02 + 10; // icon radius plus slack
        // When one receiver is focused, only what's drawn is hittable: normally
        // just the focused receiver — but with the receiver-distances overlay on,
        // its link neighbours are drawn too (drawReceiverDistances), so clicking
        // one pivots the focus there instead of reading as empty space. A click
        // over anything still hidden clears the focus, as before.
        let candidates = floor.receivers || [];
        if (focusedReceiver) {
            const visible = new Set([focusedReceiver]);
            if (recDistToggle.checked) {
                receiverDistanceLinks().links.forEach(l => {
                    if (l.a === focusedReceiver || l.b === focusedReceiver) {
                        visible.add(l.a);
                        visible.add(l.b);
                    }
                });
            }
            candidates = candidates.filter(r => visible.has(r.entity_id));
        }
        return candidates.find(r =>
            r.cords && Math.hypot(r.cords.x - pos.x, r.cords.y - pos.y) <= hitRadius) || null;
    }

    // The tracked device whose marker is under the cursor (nearest within the
    // icon's radius), or null. Only meaningful while a session is drawing icons;
    // when one device is isolated only it is hittable, so a click elsewhere
    // clears the isolation rather than selecting a hidden marker.
    function hitDeviceAt(pos) {
        if (!pollTrackActive || lastTracks.size === 0) return null;
        const hitRadius = canvas.width * 0.02 + 10; // icon half-size plus slack
        let best = null, bestDist = Infinity;
        lastTracks.forEach((t, entKey) => {
            if (focusedDevice && entKey !== focusedDevice) return;
            const d = Math.hypot(t.x - pos.x, t.y - pos.y);
            if (d <= hitRadius && d < bestDist) { bestDist = d; best = entKey; }
        });
        return best;
    }

    function endReceiverDrag() {
        if (!dragReceiverRef) return;
        dragReceiverRef = null;
        dragOffset = null;
        if (dragMoved) {
            savebuttondiv.appendChild(saveButton);
        }
        dragMoved = false;
    }

    canvas.addEventListener("mousedown", (event) => {
        if (drawToolActive() || dragReceiverRef || panState) return;
        if (!mapReady()) return;
        const pos = zoneMousePos(event);
        const hit = hitReceiverAt(pos);
        // Receivers never move on the Robot survey tab: its Move switch is
        // on the hidden Map tab, and a drag there would be an edit nobody sees.
        if (moveToggle.checked && !pollTrackActive && hit && !surveyTabShown() && !floorPicturePreview
            && !floorRenaming && !floorPictureSaving) {
            // Grab offset: the receiver moves with the cursor instead of
            // teleporting its center onto it.
            dragReceiverRef = hit;
            dragOffset = { x: hit.cords.x - pos.x, y: hit.cords.y - pos.y };
            dragMoved = false;
            return;
        }
        panState = {
            startX: event.clientX,
            startY: event.clientY,
            viewX: view.x,
            viewY: view.y,
            moved: false,
        };
        clickCandidate = hit;
        clickDeviceCandidate = hitDeviceAt(pos);
        // Only a click that isn't on a receiver icon can land on a line/pill;
        // hitReceiverAt (endpoints) wins where they overlap.
        clickLinkCandidate = hit ? null : hitRecDistLinkAt(pos);
        clickSurveySpotCandidate = surveyHitSpot(pos);
        surveyClickPos = pos;
    });

    // What the pointer is over, in the order a click takes it (mouseup): a
    // survey spot or cross first, else a receiver icon (its entity_id), else
    // the distance link under it. An armed pin takes the click before any
    // of them: nothing then (the crosshair).
    function mapHoverTargets(pos) {
        if (surveyPinArmed()) return { overSpot: null, next: null, overLink: null };
        const overSpot = pos ? surveyHitSpot(pos) : null;
        const hit = (pos && !overSpot) ? hitReceiverAt(pos) : null;
        const next = hit ? hit.entity_id : null;
        const overLink = (!next && !overSpot && pos) ? hitRecDistLinkAt(pos) : null;
        return { overSpot, next, overLink };
    }

    canvas.addEventListener("mousemove", (event) => {
        if (dragReceiverRef) {
            if (event.buttons === 0) {
                // The button was released outside the canvas/iframe.
                endReceiverDrag();
                return;
            }
            const pos = zoneMousePos(event);
            dragReceiverRef.cords.x = Math.max(0, Math.min(canvas.width, pos.x + dragOffset.x));
            dragReceiverRef.cords.y = Math.max(0, Math.min(canvas.height, pos.y + dragOffset.y));
            dragMoved = true;
            redrawAll();
            return;
        }
        if (panState) {
            if (event.buttons === 0) {
                panState = null;
                return;
            }
            const rect = canvas.getBoundingClientRect();
            const dx = (event.clientX - panState.startX) * (canvas.width / rect.width);
            const dy = (event.clientY - panState.startY) * (canvas.height / rect.height);
            if (Math.abs(dx) + Math.abs(dy) > 4) panState.moved = true;
            view.x = panState.viewX + dx;
            view.y = panState.viewY + dy;
            clampView();
            redrawAll();
        }
        if (dragReceiverRef || panState) return;
        // Hover reveals the name of the receiver under the cursor (names are
        // hidden by default to avoid overlap). Repaint only when it changes.
        const pos = (drawToolActive() || !mapReady()) ? null : zoneMousePos(event);
        // Receivers and links reveal labels on demand (the receiver's own
        // name; the link's distance pill), so a change in either needs a
        // repaint.
        const { overSpot, next, overLink } = mapHoverTargets(pos);
        let changed = false;
        if (next !== hoveredReceiver) { hoveredReceiver = next; changed = true; }
        if (overLink !== hoveredRecDistLink) { hoveredRecDistLink = overLink; changed = true; }
        if (changed) redrawAll();
        // An armed pin shows too.
        canvas.style.cursor = (next || overLink || overSpot) ? "pointer"
            : surveyPinArmed() ? "crosshair" : "";
    });

    canvas.addEventListener("mouseleave", () => {
        // Always drop the cursor: it can be "pointer" from hovering a distance
        // line/pill even when no receiver is hovered (hoveredReceiver null).
        canvas.style.cursor = "";
        if (hoveredReceiver === null && hoveredRecDistLink === null) return;
        hoveredReceiver = null;
        hoveredRecDistLink = null; // hide the hover-revealed distance pill
        redrawAll();
    });

    // Hovering a receiver row in the sidebar list also reveals that receiver's
    // name on the map (same hoveredReceiver state as the map hover). Delegated
    // mouseover/mouseout because the tree is re-rendered; repaint only on change.
    document.addEventListener("mouseover", (event) => {
        const row = event.target.closest('[data-type="focusrec"]');
        if (!row || receiversHidden()) return;
        const id = row.getAttribute("data-id");
        if (id !== hoveredReceiver) {
            hoveredReceiver = id;
            if (mapReady()) redrawAll();
        }
    });
    document.addEventListener("mouseout", (event) => {
        const row = event.target.closest('[data-type="focusrec"]');
        if (!row) return;
        // Leaving a receiver row: clear unless the pointer is entering another row.
        const into = event.relatedTarget && event.relatedTarget.closest
            && event.relatedTarget.closest('[data-type="focusrec"]');
        if (!into && hoveredReceiver !== null) {
            hoveredReceiver = null;
            if (mapReady()) redrawAll();
        }
    });

    document.addEventListener("mouseup", () => {
        endReceiverDrag();
        if (!panState) return;
        const wasClick = !panState.moved;
        panState = null;
        if (!wasClick) return;
        const target = clickCandidate;
        const devTarget = clickDeviceCandidate;
        const linkTarget = clickLinkCandidate;
        clickCandidate = null;
        clickDeviceCandidate = null;
        clickLinkCandidate = null;
        const spotTarget = clickSurveySpotCandidate;
        const surveyPos = surveyClickPos;
        clickSurveySpotCandidate = null;
        surveyClickPos = null;
        // On the Robot survey tab a click places an armed pin or toggles the
        // plan spot under it; either way it isn't also a beacon/receiver click.
        if (surveyMapClick(spotTarget, surveyPos)) return;
        // Clicking a tracker beacon isolates it (only its circles + path + icon
        // show); clicking the same beacon again reverts to all. A beacon click
        // takes priority over the receiver/link/empty-space handling below.
        if (devTarget) {
            focusedDevice = devTarget === focusedDevice ? null : devTarget;
            // Same gesture as clicking its legend row, so make it mean the same
            // thing: this is now the device the per-tracker controls and the
            // history scrubber are about.
            if (makeDeviceActive) makeDeviceActive(devTarget);
            redrawAll();
            return;
        }
        // Any other plain click reverts beacon isolation ("show all again")...
        let changed = false;
        if (focusedDevice) {
            focusedDevice = null;
            changed = true;
            // The legend paints the isolated row differently, so it has to be
            // rebuilt here too - otherwise it keeps claiming a device is
            // isolated after the click that un-isolated it.
            if (refreshTrackLegend) refreshTrackLegend();
        }
        if (target) {
            // Clicked a receiver: focus it (only it + its links stay); clicking
            // the focused one again clears it. Any single-link highlight clears.
            const next = target.entity_id !== focusedReceiver ? target.entity_id : null;
            if (next !== focusedReceiver) {
                focusedReceiver = next;
                expandGroupForReceiver(next); // reveal the selection in the sidebar
                changed = true;
            }
            if (focusedRecDistLink) { focusedRecDistLink = null; changed = true; }
        } else if (linkTarget) {
            // Clicked a receiver-distance line/pill: isolate that link (only its
            // line + pill stay); clicking it again clears. Receiver focus clears
            // so the two selections never fight over what's shown.
            const nextLink = linkTarget !== focusedRecDistLink ? linkTarget : null;
            if (nextLink !== focusedRecDistLink) { focusedRecDistLink = nextLink; changed = true; }
            if (focusedReceiver) { focusedReceiver = null; changed = true; }
        } else {
            // Empty space: clear both the receiver focus and any link highlight.
            if (focusedReceiver) { focusedReceiver = null; changed = true; }
            if (focusedRecDistLink) { focusedRecDistLink = null; changed = true; }
        }
        if (changed) redrawAll();
    });

    canvas.addEventListener("wheel", (event) => {
        if (!mapReady()) return;
        event.preventDefault();
        // Zoom is allowed while drawing/editing a zone or sub-zone — the polygon
        // overlay is re-rendered below via drawZonePreview so it isn't wiped.
        // The receiver/scale tools stay blocked: their overlays (pending marker,
        // scale line) aren't part of drawZonePreview and a redraw would drop them.
        const zoneDrawActive = drawAreaButton.dataset.active === 'true'
            || drawSubZoneButton.dataset.active === 'true';
        if (drawToolActive() && !zoneDrawActive) return;
        const rect = canvas.getBoundingClientRect();
        const px = (event.clientX - rect.left) * (canvas.width / rect.width);
        const py = (event.clientY - rect.top) * (canvas.height / rect.height);
        const factor = event.deltaY < 0 ? 1.15 : 1 / 1.15;
        const newZoom = Math.max(1, Math.min(8, view.zoom * factor));
        // Keep the world point under the cursor fixed while zooming.
        view.x = px - ((px - view.x) / view.zoom) * newZoom;
        view.y = py - ((py - view.y) / view.zoom) * newZoom;
        view.zoom = newZoom;
        clampView();
        if (zoneDrawActive) drawZonePreview(); else redrawAll();
    }, { passive: false });

    viewReset.addEventListener("click", () => {
        view.zoom = 1;
        view.x = 0;
        view.y = 0;
        if (!mapReady()) return;
        // Preserve the in-progress polygon overlay when resetting mid-draw.
        const zoneDrawActive = drawAreaButton.dataset.active === 'true'
            || drawSubZoneButton.dataset.active === 'true';
        if (zoneDrawActive) drawZonePreview(); else redrawAll();
    });

    // =================================================================
    // Add data to array
    // =================================================================

    function addDataToFloor(finalcords, floorName, dataType, data) {
        // Check if floor is arratm else initiate it
        if (!Array.isArray(finalcords.floor)) {
            finalcords.floor = [];
        }
        
        let floorExists = finalcords.floor.some(floor => sameFloorName(floor.name, floorName)); // Check if floor exists

        if (!floorExists) {
            // Add floor if it does not exists
            finalcords.floor.push({
            name: floorName,
            scale: null,
            receivers: [],
            zones: []
            });
            console.log(`Added new floor: ${floorName}`);
        } else {
            console.log(`Floor '${floorName}' already exists.`);
        }    
        
        let floor = finalcords.floor.find(floor => sameFloorName(floor.name, floorName)); // Find correct floor

        if (floor) {
            // Control if receiver/zone with the name already exists on the floor
            let enitityExists = null;
            let tmpname = null;
            if(dataType === "receivers"){
                enitityExists = floor[dataType].some(receiver => receiver.entity_id === receiverName);
                tmpname = receiverName;
            }
            if(dataType === "zones"){
                // Allow multiple zones with the same display name.
                enitityExists = false;
                tmpname = zoneName;
            }
            if(dataType === "scale"){
                floor.scale = data;
                savebuttondiv.appendChild(saveButton);
                return true;
            }

            if (!enitityExists) {
                // Add new receiver if it does not exist
                floor[dataType].push(data);
                savebuttondiv.appendChild(saveButton);
                return true;
              } else {
                console.log(`'${dataType}' with the name '${tmpname}' already exists on ${floorName}.`);
                bpsToast(`'${dataType}' with the name '${tmpname}' already exists on ${floorName}.`);
                buttonreset();
                clearCanvas();
                drawElements();
                return false;
              }
        } else {
            console.log(`Floor with name '${floorName}' not found.`);
            return false;
        }
      }

    // =================================================================
    // Draw elements on canvas
    // =================================================================

    function scaleStatus(value){
        if(value == null){
            document.getElementById("scalenok").style.display = "flex";
            document.getElementById("scaleok").style.display = "none";
        } else {
            document.getElementById("scalenok").style.display = "none";
            document.getElementById("scaleok").style.display = "flex";
        }
    }

    // Text with a light halo, horizontally centered on cx and clamped to the
    // canvas so labels stay fully readable at the edges.
    function drawCenteredLabel(text, cx, baselineY, font, color) {
        if (!text) return;
        ctx.font = font;
        const width = ctx.measureText(text).width;
        let lx = cx - width / 2;
        lx = Math.max(4, Math.min(canvas.width - width - 4, lx));
        ctx.lineJoin = "round";
        ctx.lineWidth = 5;
        ctx.strokeStyle = "rgba(255, 255, 255, 0.85)";
        ctx.strokeText(text, lx, baselineY);
        ctx.fillStyle = color;
        ctx.fillText(text, lx, baselineY);
    }

    function drawElements(xp, yp, type){
        const tmpdrawcords = [];
        const iconSize = mapIconSize(); // zoom-compensated while tracking (see mapIconSize)
        deleteButton.remove();
        drawGrid();

        // Only a placement click (placeReceiver passes world coordinates) may
        // update the pending receiver coordinates; plain redraws (grid
        // toggle, sidebar deletes) must not clobber them.
        if (xp !== undefined && yp !== undefined) {
            tmpcords = { x: xp, y: yp };
        }
        // Keep the pending (unsaved) receiver marker visible across repaints
        // while Place Receiver mode is active.
        if (addDeviceButton.dataset.active === 'true' && tmpcords
            && Number.isFinite(tmpcords.x) && Number.isFinite(tmpcords.y)) {
            tmpdrawcords.push({
                entity_id: receiverName,
                type: "receiver",
                cords: tmpcords,
            });
        }

        let floor = finalcords.floor.find(floor => sameFloorName(floor.name, SelMapName)); //Add all existing

        // A focused receiver that no longer exists releases the focus.
        if (focusedReceiver && !(floor && (floor.receivers || []).some(r => r.entity_id === focusedReceiver))) {
            focusedReceiver = null;
        }

        if (floor) {
            myScaleVal = floor.scale; // Get the scalevalue for the floor
            scaleStatus(myScaleVal)//Show or hide status for scale value
            // Delete Floor lives in the Tools grid, right after Clear Canvas, so
            // the two sit side by side on the bottom row.
            mapbuttondiv.appendChild(deleteButton);

            if (floor.receivers.length < 3) {
                trackdiv.style.display = "none";
            } else {
                trackdiv.style.display = "";
            }

            // Loopa through all receivers in floor
            floor.receivers.forEach((receiver, index) => {
                receiver.type = "receiver";
                tmpdrawcords.push(receiver);
            });
            // Loopa through all zones in floor
            floor.zones.forEach((zone, index) => {
                if (!zone.zone_id) {
                    zone.zone_id = createZoneId();
                }
                zone.type = "zone";
                tmpdrawcords.push(zone);
            });
            // Sub-zones are pushed after zones so they paint on top of them.
            (floor.subzones || []).forEach(sub => {
                if (!sub.sub_zone_id) {
                    sub.sub_zone_id = createSubZoneId();
                }
                sub.type = "subzone";
                tmpdrawcords.push(sub);
            });
        } else {
            // No saved floor matches the selection: tracking has nothing to
            // iterate, so do not offer it.
            trackdiv.style.display = "none";
        }

        // Each zone's display colour (manual or unique auto), keyed by zone_id
        // and shared with the sidebar. Zone name pills are collected here and
        // drawn AFTER the loop so they sit above sub-zones (which paint on top
        // of their parent zone).
        const zoneColorById = new Map();
        ((floor && floor.zones) || []).forEach((z, i) => {
            zoneColorById.set(z.zone_id, z.uncolored ? null : zoneDisplayColor(z, i));
        });
        const zonePills = [];
        const zoneStrokes = []; // black edges, drawn after sub-zones so zone lines sit on top
        const subPills = [];

        tmpdrawcords.forEach((item, index) => {

            if (item.type == "receiver"){
                // Skip receivers while laying out geometry so the outlines being
                // worked on stay uncluttered. Same predicate as hit-testing, so a
                // receiver is clickable exactly when it is drawn.
                if (receiversHidden()) return;
                if (focusedReceiver && item.entity_id !== focusedReceiver) return;
                const x = item.cords.x;
                const y = item.cords.y;
                const recOffline = isReceiverOffline(item.entity_id);
                drawReceiverIcon(x, y, iconSize, recOffline);

                // Names are hidden by default (too many receivers overlap);
                // show one only when it's hovered or focused. The full list of
                // names lives in the Zones & Receivers sidebar.
                if (item.entity_id === hoveredReceiver || item.entity_id === focusedReceiver) {
                    // Name centered above the icon; below it when too close to
                    // the top edge.
                    let labelY = y - iconSize / 2 - 8;
                    if (labelY < 24) {
                        labelY = y + iconSize / 2 + 24;
                    }
                    drawCenteredLabel((recOffline ? "(Offline) " : "") + item.entity_id, x, labelY,
                        "600 22px system-ui, sans-serif", recOffline ? OFFLINE_RED : "#111111");
                }
            }
            if (item.type == "zone"){
                const pts = zonePerimeterPoints(item);
                if (pts.length < 3) return;
                const cx = pts.reduce((s, p) => s + p.x, 0) / pts.length;
                const cy = pts.reduce((s, p) => s + p.y, 0) / pts.length;
                if (item.no_go) {
                    // Dead space (issue #60): grey hatching instead of a room
                    // tint. Deferred edge is drawn dashed-grey below.
                    drawHatchedZone(pts);
                    zoneStrokes.push({ pts, noGo: true });
                    zonePills.push({ text: item.entity_id, cx, cy, color: "#bdbdbd" });
                    return;
                }
                // null => the zone's colour was removed: no tint, neutral pill.
                const zoneColor = zoneColorById.has(item.zone_id) ? zoneColorById.get(item.zone_id) : zoneDisplayColor(item, 0);

                if (zoneColor) {
                    // Unique tint so each room reads as its own area.
                    tracePolygon(pts);
                    ctx.save();
                    ctx.globalAlpha = 0.20;
                    ctx.fillStyle = zoneColor;
                    ctx.fill();
                    ctx.restore();
                }
                // Defer the black edge + the name pill so both draw ABOVE sub-zones
                // (zone lines on top of sub-zone lines; name readable over all).
                zoneStrokes.push({ pts });
                zonePills.push({ text: item.entity_id, cx, cy, color: zoneColor || "#e8e8e8" });
            }
            if (item.type == "subzone"){
                const pts = item.cords || [];
                if (pts.length < 3) return;
                // Contrasting colour of the parent zone (or own vibrant hue if the
                // parent is uncoloured); see subZoneRenderColor. Clip to the parent
                // zone so the sub-zone stays inside the zone's edges even when it
                // runs edge to edge.
                const sc = subZoneRenderColor(item, floor);
                const subColor = sc.color;
                const parent = (floor.zones || []).find(z => (z.zone_id || z.entity_id) === item.parent);
                const parentPts = parent ? zonePerimeterPoints(parent) : null;
                ctx.save();
                if (parentPts && parentPts.length >= 3) {
                    tracePolygon(parentPts);
                    ctx.clip();
                }
                tracePolygon(pts);
                ctx.globalAlpha = sc.alpha;
                ctx.fillStyle = subColor;
                ctx.fill();
                ctx.globalAlpha = 1;
                ctx.strokeStyle = subColor;
                ctx.lineWidth = 2;
                ctx.stroke();
                ctx.restore();

                const cx = pts.reduce((s, p) => s + p.x, 0) / pts.length;
                const cy = pts.reduce((s, p) => s + p.y, 0) / pts.length;
                subPills.push({ text: item.entity_id, cx, cy, color: subColor });
            }
        });

        // Zone black edges next — above sub-zone fills/lines, so where a sub-zone
        // meets the zone boundary the crisp black zone line is what shows.
        zoneStrokes.forEach(z => {
            tracePolygon(z.pts);
            if (z.noGo) {
                // Dashed grey edge so a no-go zone never reads as a normal room.
                ctx.save();
                ctx.strokeStyle = "#616161";
                ctx.lineWidth = 2;
                ctx.setLineDash([12, 8]);
                ctx.stroke();
                ctx.restore();
            } else {
                ctx.strokeStyle = "#000000";
                ctx.lineWidth = 2;
                ctx.stroke();
            }
        });
        // Name pills on top: sub-zones, then zones (a room name stays readable).
        subPills.forEach(s => drawColorPill(s.text, s.cx, s.cy, s.color, "#000000", 16));
        zonePills.forEach(z => drawColorPill(z.text, z.cx, z.cy, z.color, "#000000", 20));

        drawReceiverDistances();
        drawAdjustGhost();
        drawSurveyOverlay(); // robot survey: rooms, spots, robot, tag, stop errors (no-ops off its floor/tab)
        renderEntityTree(floor);
        renderScannerIssues();
        renderScannerLinkingSidebar(); // re-scope the "not reporting" heads-up to this floor (cached data, no refetch)

        // Keep the map's Save/Cancel actions in sync with tool state. Every
        // activation and every exit path routes through drawElements, so this
        // single point shows them exactly while a layout tool is active.
        if (mapToolActions) mapToolActions.style.display = anyLayoutToolActive() ? '' : 'none';
    }

    // While an adjust preview is active, overlay the proposed shapes for the
    // set being adjusted (zones OR sub-zones) as a green dashed outline on top
    // of the current ones. finalcords stays untouched until Apply.
    function drawAdjustGhost() {
        if (!adjustPreview) return;
        const isSub = adjustPreview.target === 'subzones';
        const list = isSub ? adjustPreview.subzones : adjustPreview.zones;
        ctx.save();
        ctx.setLineDash(isSub ? [4, 5] : [10, 8]);
        ctx.lineWidth = isSub ? 2 : 3;
        ctx.strokeStyle = "#1b7f3b";
        for (const z of (list || [])) {
            const pts = z.cords || [];
            if (pts.length < 3) continue;
            ctx.beginPath();
            ctx.moveTo(pts[0].x, pts[0].y);
            for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i].x, pts[i].y);
            ctx.closePath();
            ctx.stroke();
        }
        ctx.restore();
    }

    // The stable hardware token of a scanner slug (trailing hex group Bermuda
    // derives from the MAC), mirroring the backend's _scanner_token. Stored on a
    // placement when it's re-linked so future renames stay detectable.
    function scannerTokenJs(slug) {
        if (!slug) return null;
        const last = String(slug).split("_").pop().toLowerCase();
        return /^[0-9a-f]{5,12}$/.test(last) ? last : null;
    }

    // Naming-mismatch warnings (issue #64). "Unmatched" is recomputed live from
    // finalcords + the known scanner slugs so a re-link/remove clears it at once;
    // the re-link suggestion comes from the backend diagnostics.
    function renderScannerIssues() {
        const host = document.getElementById("scannerissues");
        if (!host) return;
        const known = new Set(receiverOptions);
        const placed = new Set();
        (finalcords.floor || []).forEach(f => (f.receivers || []).forEach(r => { if (r && r.entity_id) placed.add(r.entity_id); }));
        const suggestOf = {};
        (scannerDiagnostics.unmatched_receivers || []).forEach(u => { suggestOf[u.entity_id] = u.suggested; });

        const unmatched = [];
        // Only flag once the scanner list has actually loaded (mirrors isReceiverOffline).
        if (known.size) {
            (finalcords.floor || []).forEach(f => (f.receivers || []).forEach(r => {
                if (r && r.entity_id && !known.has(r.entity_id)) {
                    unmatched.push({ entity_id: r.entity_id, floor: f.name, suggested: suggestOf[r.entity_id] || null });
                }
            }));
        }
        const unplaced = (scannerDiagnostics.unplaced_scanners || []).filter(s => !placed.has(s));

        if (!unmatched.length && !unplaced.length) { host.innerHTML = ""; return; }
        let html = '<div class="bps-scanner-issues"><div class="bps-issues-title">Scanner issues</div>';
        unmatched.forEach(u => {
            html += '<div class="bps-issue">'
                + `<span class="bps-issue-msg" title="${escHtml(u.entity_id)}">No Bermuda sensor for “${escHtml(u.entity_id)}”${u.floor ? " ("+escHtml(u.floor)+")" : ""}</span>`;
            if (u.suggested) {
                html += `<button class="bps-btn bps-btn-outline bps-relink-btn" data-type="relinkrec" data-id="${escHtml(u.entity_id)}" data-target="${escHtml(u.suggested)}" title="Rename this placement to the live scanner ${escHtml(u.suggested)}">Re-link → ${escHtml(u.suggested)}</button>`;
            } else {
                html += '<span class="bps-issue-hint">no match — remove or re-place</span>';
            }
            html += '</div>';
        });
        if (unplaced.length) {
            html += `<div class="bps-issue-note">Reporting a distance but not placed: ${unplaced.map(escHtml).join(", ")}</div>`;
        }
        html += '</div>';
        host.innerHTML = html;
    }

    // Distance-sensor states that mean "no reading right now" (mirrors the
    // backend's _NO_DISTANCE_STATES).
    function linkingHasReading(state) {
        return state !== null && state !== "" && state !== "unknown" && state !== "unavailable";
    }

    // Fetch a fresh linking snapshot, then repaint both consumers: the compact
    // "not reporting" heads-up in the map sidebar and the full Debugging tab.
    // Live HA state changes constantly, so there's no useful cache to keep — a
    // stale/failed fetch just shows an empty snapshot.
    async function loadScannerLinking() {
        scannerLinkingLoading = true;
        renderDebugView();
        let data = { placed: [], unplaced: [], beacons: [] };
        try {
            const res = await bpsFetch('/api/bps/scanner_linking');
            if (res.ok) {
                const parsed = await res.json();
                if (parsed && typeof parsed === 'object') {
                    data = {
                        placed: Array.isArray(parsed.placed) ? parsed.placed : [],
                        unplaced: Array.isArray(parsed.unplaced) ? parsed.unplaced : [],
                        beacons: Array.isArray(parsed.beacons) ? parsed.beacons : [],
                    };
                }
            }
        } catch (e) { /* transient; show an empty snapshot */ }
        scannerLinkingData = data;
        scannerLinkingLoading = false;
        renderScannerLinkingSidebar();
        renderDebugView();
    }

    const LINKING_STATUS_LABEL = { live: "Live", silent: "No reading", unmatched: "Unmatched" };
    const LINKING_STATUS_RANK = { unmatched: 0, silent: 1, live: 2 };
    const linkingStatusOf = r => (LINKING_STATUS_RANK.hasOwnProperty(r && r.status) ? r.status : "unmatched");

    // Map-view sidebar: a compact heads-up listing only placed receivers on the
    // CURRENT floor that are linked but silent (no distance right now), names
    // only. The full per-entity picture lives in the Debugging tab. Hidden
    // entirely when nothing on this floor is silent. Uses the cached snapshot,
    // so it's re-scoped to the viewed floor on each drawElements without a
    // refetch.
    function renderScannerLinkingSidebar() {
        const host = document.getElementById("scannerlinking");
        if (!host) return;
        const data = scannerLinkingData;
        if (!data) { host.innerHTML = ""; return; }
        const silent = (data.placed || []).filter(r =>
            linkingStatusOf(r) === "silent" && (!SelMapName || sameFloorName(r.floor, SelMapName)));
        if (!silent.length) { host.innerHTML = ""; return; }
        silent.sort((a, b) => String(a.entity_id).localeCompare(String(b.entity_id)));
        host.innerHTML = '<div class="bps-linking-mini">'
            + '<div class="bps-linking-mini-title">Not reporting right now</div>'
            + '<ul class="bps-linking-mini-list">'
            + silent.map(r => '<li title="' + escHtml(r.entity_id) + '">' + escHtml(r.entity_id) + '</li>').join("")
            + '</ul>'
            + '<div class="bps-linking-mini-hint">Linked, but no distance right now. See the <strong>Debugging</strong> tab for details.</div>'
            + '</div>';
    }

    // Debugging tab: the complete receiver-linking picture, laid out as a table
    // for easy visual scanning — every placed receiver, its status, and the
    // per-device Bermuda distance sensors feeding it with their live states.
    // Receivers sub-view: every placed receiver, its status, and the per-device
    // Bermuda sensors feeding it. Returns an HTML string.
    function debugReceiversHtml(data) {
        const rows = (data.placed || []).slice().sort((a, b) =>
            (LINKING_STATUS_RANK[linkingStatusOf(a)] - LINKING_STATUS_RANK[linkingStatusOf(b)])
            || String(a.floor || "").localeCompare(String(b.floor || ""))
            || String(a.entity_id).localeCompare(String(b.entity_id)));
        const counts = { live: 0, silent: 0, unmatched: 0 };
        rows.forEach(r => { counts[linkingStatusOf(r)]++; });

        let html = '<div class="bps-debug-summary">'
            + '<span class="bps-linking-chip bps-chip-live">' + counts.live + ' Live</span>'
            + '<span class="bps-linking-chip bps-chip-silent">' + counts.silent + ' No reading</span>'
            + '<span class="bps-linking-chip bps-chip-unmatched">' + counts.unmatched + ' Unmatched</span>'
            + '</div>';

        if (!rows.length) {
            html += '<p class="bps-debug-msg">No receivers placed yet. Place receivers on the Map &amp; Setup tab.</p>';
        } else {
            html += '<div class="bps-debug-tablewrap"><table class="bps-debug-table"><thead><tr>'
                + '<th>Receiver</th><th>Floor</th><th>Status</th><th>Hardware</th><th>Bermuda distance sensors (device: reading)</th>'
                + '</tr></thead><tbody>';
            rows.forEach(r => {
                const status = linkingStatusOf(r);
                let cell;
                if (status === "unmatched") {
                    cell = '<span class="bps-debug-none">No distance sensor carries this name</span>';
                } else if (!(r.sensors || []).length) {
                    cell = '<span class="bps-debug-none">no sensors</span>';
                } else {
                    cell = '<div class="bps-debug-readings">' + r.sensors.map(s => {
                        // Three states, worst to mildest: a real reading (live, green);
                        // "unavailable" — the entity/scanner is actually gone (bright
                        // orange-red, a real problem); "unknown"/empty — a matching
                        // sensor with no value yet (amber, usually just no BLE contact).
                        const st = (s.state === null || s.state === undefined) ? "" : String(s.state);
                        let cls, val;
                        if (linkingHasReading(s.state)) { cls = "is-live"; val = st; }
                        else if (st.toLowerCase() === "unavailable") { cls = "is-unavailable"; val = st; }
                        else { cls = "is-silent"; val = st === "" ? "—" : st; }
                        // Read through the probe's identity (s.kind says
                        // which name is stale, s.replaced that the sensor named
                        // after the receiver is another board's).
                        const linked = s.via === "identity";
                        const taken = s.replaced && s.kind !== "new_tracker"
                            ? " (the sensor named after this receiver is another board's, an old or replaced one)" : "";
                        const via = s.kind === "new_board"
                            ? ["new board", "a newer board took this probe's name, so Bermuda named its sensor differently"]
                            : s.kind === "new_tracker"
                                ? ["new tracker", "this device was added again under the same name, and the old device's sensor kept the receiver's name"]
                                : ["other name", "this device's sensor for the probe goes by another name than the receiver"];
                        const title = !linked ? s.entity_id
                            : "Read from " + s.entity_id + ": " + via[1] + taken + ", BPS matched it by the probe's identity";
                        return '<span class="bps-debug-reading ' + cls + '" title="' + escHtml(title) + '">'
                            + '<span class="bps-debug-dev">' + escHtml(s.device) + '</span>'
                            + (linked ? '<span class="bps-debug-via">' + via[0] + '</span>' : '')
                            + '<span class="bps-debug-val">' + escHtml(val) + '</span></span>';
                    }).join("") + '</div>';
                }
                html += '<tr class="bps-debug-row bps-status-' + status + '">'
                    + '<td class="bps-debug-name" title="' + escHtml(r.entity_id) + '">' + escHtml(r.entity_id) + '</td>'
                    + '<td>' + (r.floor ? escHtml(r.floor) : "—") + '</td>'
                    + '<td><span class="bps-linking-chip bps-chip-' + status + '">' + LINKING_STATUS_LABEL[status] + '</span></td>'
                    + '<td class="bps-debug-hw">' + (r.token ? escHtml(r.token) : "—") + '</td>'
                    + '<td>' + cell + '</td>'
                    + '</tr>';
            });
            html += '</tbody></table></div>';
        }

        const unplaced = (data.unplaced || []).slice().sort((a, b) => String(a.entity_id).localeCompare(String(b.entity_id)));
        if (unplaced.length) {
            html += '<h4 class="bps-debug-subtitle">Scanners with distance sensors but not placed on any floor</h4>'
                + '<div class="bps-debug-tablewrap"><table class="bps-debug-table"><thead><tr>'
                + '<th>Scanner</th><th>Hardware</th><th>Sensors</th><th>Reporting</th></tr></thead><tbody>';
            unplaced.forEach(u => {
                html += '<tr>'
                    + '<td class="bps-debug-name" title="' + escHtml(u.entity_id) + '">' + escHtml(u.entity_id) + '</td>'
                    + '<td class="bps-debug-hw">' + (u.token ? escHtml(u.token) : "—") + '</td>'
                    + '<td>' + (u.sensor_count || 0) + '</td>'
                    + '<td>' + (u.reporting_count || 0) + '</td>'
                    + '</tr>';
            });
            html += '</tbody></table></div>';
        }

        html += '<p class="bps-debug-help"><strong>No reading</strong> = the name matches a Bermuda distance sensor but it has no value right now — usually just no recent BLE contact, not a naming problem. '
            + '<strong>Unmatched</strong> = no distance sensor carries that name at all; fix it with the <em>Re-link</em> button in the Map view’s “Scanner issues” panel, or rename the entity in Bermuda.</p>';
        return html;
    }

    // Beacons sub-view: per tracked device, the receivers currently detecting
    // it, closest first (the inverse of the receivers view). Same table layout
    // as the receivers view — summary chips, header row, one row per beacon —
    // so the two read alike. Returns an HTML string.
    function debugBeaconsHtml(data) {
        const beacons = (data.beacons || []).slice().sort((a, b) => {
            // Undetected beacons first (the anomaly worth seeing), then by name —
            // mirrors the receivers view surfacing its problem rows at the top.
            const ad = (a.receivers || []).length ? 1 : 0;
            const bd = (b.receivers || []).length ? 1 : 0;
            return (ad - bd) || String(a.device || "").localeCompare(String(b.device || ""));
        });
        const detected = beacons.filter(b => (b.receivers || []).length).length;
        const undetected = beacons.length - detected;

        let html = '<div class="bps-debug-summary">'
            + '<span class="bps-linking-chip bps-chip-live">' + detected + ' Detected</span>'
            + '<span class="bps-linking-chip bps-chip-silent">' + undetected + ' Not detected</span>'
            + '</div>';

        if (!beacons.length) {
            html += '<p class="bps-debug-msg">No beacons yet — tracked devices appear here once Bermuda reports a distance to them.</p>';
            return html;
        }

        html += '<div class="bps-debug-tablewrap"><table class="bps-debug-table"><thead><tr>'
            + '<th>Beacon</th><th>Status</th><th>Receivers</th><th>Receivers detecting it (closest first)</th>'
            + '</tr></thead><tbody>';
        beacons.forEach(b => {
            const recs = b.receivers || [];
            const isDetected = recs.length > 0;
            const status = isDetected ? "live" : "silent";
            let cell;
            if (!isDetected) {
                cell = '<span class="bps-debug-none">No receiver currently detects this beacon.</span>';
            } else {
                // Each receiver has a current distance, so every pill is a live (green)
                // reading. The backend already sorts them closest first; keep that
                // order left-to-right, matching the receivers view's pill cell.
                cell = '<div class="bps-debug-readings">' + recs.map(r =>
                    '<span class="bps-debug-reading is-live" title="' + escHtml(r.scanner) + '">'
                    + '<span class="bps-debug-dev">' + escHtml(r.scanner) + '</span>'
                    + '<span class="bps-debug-val">' + escHtml(String(r.distance)) + ' ' + escHtml(r.unit || 'm') + '</span></span>'
                ).join("") + '</div>';
            }
            html += '<tr class="bps-debug-row bps-status-' + status + '">'
                + '<td class="bps-debug-name" title="' + escHtml(b.device) + '">' + escHtml(b.device) + '</td>'
                + '<td><span class="bps-linking-chip bps-chip-' + status + '">' + (isDetected ? "Detected" : "None") + '</span></td>'
                + '<td>' + recs.length + '</td>'
                + '<td>' + cell + '</td>'
                + '</tr>';
        });
        html += '</tbody></table></div>';
        html += '<p class="bps-debug-help">Each row is a tracked device (beacon) and the receivers reporting a live distance to it right now, closest first. '
            + '<strong>None</strong> = no receiver currently has a reading for it, usually because the device is off or out of range.</p>';
        return html;
    }

    function renderDebugView() {
        const host = document.getElementById("debuglinking");
        if (!host) return;
        if (scannerLinkingLoading && !scannerLinkingData) { host.innerHTML = '<p class="bps-debug-msg">Loading…</p>'; return; }
        const data = scannerLinkingData;
        if (!data) { host.innerHTML = '<p class="bps-debug-msg">No data yet. <button type="button" class="bps-btn bps-btn-outline" data-type="refreshlinking">Refresh</button></p>'; return; }

        // Two sub-tabs so each view is short: Receivers (per scanner) and
        // Beacons (per tracked device). Refresh is shared (one snapshot feeds both).
        const sub = debugSubtab === "beacons" ? "beacons" : "receivers";
        let html = '<div class="bps-debug-toolbar">'
            + '<div class="bps-subtabs">'
            + '<button type="button" class="bps-subtab' + (sub === "receivers" ? " active" : "") + '" data-type="debugsubtab" data-tab="receivers">Receivers</button>'
            + '<button type="button" class="bps-subtab' + (sub === "beacons" ? " active" : "") + '" data-type="debugsubtab" data-tab="beacons">Beacons</button>'
            + '</div>'
            + '<button type="button" class="bps-btn bps-btn-outline" data-type="refreshlinking">Refresh</button>'
            + '</div>';
        html += (sub === "beacons") ? debugBeaconsHtml(data) : debugReceiversHtml(data);
        host.innerHTML = html;
    }

    // Sidebar: one section per zone with the receivers placed inside it.
    function renderEntityTree(floor) {
        const tree = document.getElementById("entitytree");
        // Header "Colours" toggle: shown only when the floor has zones; label
        // reflects whether any zone is currently coloured.
        if (zoneColorsToggle) {
            const zs = (floor && floor.zones) || [];
            if (zs.length) {
                const anyColored = zs.some(z => !z.uncolored);
                zoneColorsToggle.style.display = "";
                zoneColorsToggle.textContent = anyColored ? "Colours: on" : "Colours: off";
            } else {
                zoneColorsToggle.style.display = "none";
            }
        }
        // A zone colour swatch is focused right now — its native colour picker
        // is likely open. Rebuilding the tree would replace that <input> and
        // slam the picker shut (it "appears and disappears"), so leave the tree
        // DOM intact this pass; a later render (after focus leaves the swatch)
        // refreshes it. The canvas still redraws around this.
        const active = document.activeElement;
        if (tree && active && active.classList && active.classList.contains("bps-zone-swatch") && tree.contains(active)) {
            return;
        }
        if (!floor) {
            tree.innerHTML = '<p class="bps-empty">Select a floor to see its zones and receivers.</p>';
            return;
        }
        const trashSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"></path><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"></path><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"></path></svg>';
        const pencilSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"></path><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"></path></svg>';
        // Vertical double-arrow: the receiver mount-height editor.
        const rulerSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v18"></path><path d="M8 7l4-4 4 4"></path><path d="M8 17l4 4 4-4"></path></svg>';
        const chevronSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"></path></svg>';
        // Toggle a zone's colour on/off: filled drop = add, slashed circle = remove.
        const colorOnSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24"><circle cx="12" cy="12" r="8" fill="currentColor"></circle></svg>';
        const colorOffSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="8"></circle><line x1="6" y1="18" x2="18" y2="6"></line></svg>';
        // No-entry sign: toggle a zone as no-go dead space (issue #60).
        // Hatched square — mirrors the grey diagonal hatching a no-go zone gets
        // on the map, and is unmistakably different from the colour-toggle's
        // slashed circle (they used to be two near-identical circles).
        const noGoSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"></rect><line x1="3" y1="14" x2="14" y2="3"></line><line x1="9" y1="21" x2="21" y2="9"></line></svg>';
        // Stable per-floor suffix so the two synthetic groups ("No zone" /
        // "Unlinked sub-zones") collapse independently on each floor, like real
        // zones do (those get globally-unique zone ids). Floor names don't churn,
        // so these keys stay stable and don't accumulate.
        const floorKey = floor.name || "";
        // Header for a collapsible zone group. `key` identifies the group in
        // expandedZones (groups are collapsed by default, so a key absent from
        // the set renders collapsed); `countHtml` is the "· N" badge (kept out of
        // the ellipsis-clipped title so it stays visible); `actionsHtml` is the
        // optional edit/remove button block.
        const groupOpen = (key, titleHtml, countHtml, actionsHtml, headBg) => {
            const collapsed = !expandedZones.has(key);
            // Overlay the zone's accent on its header (over the default accent).
            // A solid colour is wrapped into a flat translucent layer; a value
            // that is already an image/gradient (the no-go hatch) is layered
            // as-is — nesting a gradient inside linear-gradient() is invalid CSS
            // and the whole declaration would be dropped.
            let headStyle = '';
            if (headBg) {
                const layer = /gradient\(/.test(headBg) ? headBg : `linear-gradient(${headBg}, ${headBg})`;
                headStyle = ` style="background: ${layer}, hsl(var(--sidebar-accent))"`;
            }
            return '<div class="bps-zone-group' + (collapsed ? ' bps-collapsed' : '') + '">'
                + `<div class="bps-zone-head" data-type="togglezone" data-key="${escHtml(key)}"${headStyle}>`
                + `<span class="bps-caret">${chevronSvg}</span>`
                + `<span class="bps-zone-title">${titleHtml}</span>`
                + (countHtml || '')
                + (actionsHtml || '')
                + '</div>';
        };
        const subzones = (floor.subzones || []);
        const subRow = s => {
            const sid = s.sub_zone_id || s.entity_id;
            const dot = subZoneRenderColor(s, floor).color; // effective (contrast) colour, matches the map
            return `<li class="bps-subzone-row"><span class="bps-subzone-dot" style="background:${escHtml(dot)}"></span>`
                + `<span title="${escHtml(s.entity_id)}">${escHtml(s.entity_id)}</span>`
                + `<button class="bps-icon-btn" title="Edit sub-zone" data-type="editsubzone" data-id="${escHtml(sid)}">${pencilSvg}</button>`
                + `<button class="bps-icon-btn" title="Remove sub-zone" data-type="removesubzone" data-id="${escHtml(sid)}">${trashSvg}</button></li>`;
        };
        const receiverRow = r => {
            const off = isReceiverOffline(r.entity_id);
            const label = (off ? "(Offline) " : "") + r.entity_id;
            // The whole row focuses that receiver on the map (only it and its
            // circle stay visible), mirroring a click on its icon. The trash
            // button's handler runs first, so removing never focuses.
            const cls = "bps-rec-row" + (r.entity_id === focusedReceiver ? " bps-rec-focused" : "");
            // Mount height badge + editor. The ruler button prompts for the
            // height (m above this floor); the badge shows the current value.
            const hBadge = Number.isFinite(r.height)
                ? `<span class="bps-rec-height" title="Mount height above this floor">${escHtml(String(r.height))} m</span>` : "";
            // Badge + buttons live in an actions group (like zone rows) so the
            // height and delete buttons sit in a fixed right-hand column, no
            // matter the receiver name's length or whether a badge is shown.
            return `<li class="${cls}" data-type="focusrec" data-id="${escHtml(r.entity_id)}">`
                + `<span title="${escHtml(r.entity_id)}"${off ? ' style="color:#d32f2f"' : ''}>${escHtml(label)}</span>`
                + `<span class="bps-zone-actions">`
                + hBadge
                + `<button class="bps-icon-btn" title="Set mount height (m)" data-type="recheight" data-id="${escHtml(r.entity_id)}">${rulerSvg}</button>`
                + `<button class="bps-icon-btn" title="Remove receiver" data-type="removerec" data-id="${escHtml(r.entity_id)}">${trashSvg}</button>`
                + `</span></li>`;
        };

        const receivers = (floor.receivers || []).filter(r => r && r.entity_id && r.cords);
        const claimed = new Set();
        let html = "";
        (floor.zones || []).forEach((zone, zi) => {
            const pts = zonePerimeterPoints(zone);
            const inside = pts.length >= 3
                ? receivers.filter(r => !claimed.has(r.entity_id) && pointInPolygon(r.cords.x, r.cords.y, pts))
                : [];
            inside.forEach(r => claimed.add(r.entity_id));
            const zoneDomId = zone.zone_id || zone.entity_id;
            const subs = subzones.filter(s => s.parent === zoneDomId);
            const zoneColor = zoneDisplayColor(zone, zi);
            const uncolored = !!zone.uncolored;
            const noGo = !!zone.no_go;
            const zoneActions = '<span class="bps-zone-actions">'
                + `<input type="color" class="bps-zone-swatch${uncolored ? ' bps-swatch-off' : ''}" data-type="zonecolor" data-id="${escHtml(zoneDomId)}" value="${colorToHex(zoneColor)}" title="Pick zone colour">`
                + `<button class="bps-icon-btn" title="${uncolored ? 'Add colour' : 'Remove colour'}" data-type="zonetogglecolor" data-id="${escHtml(zoneDomId)}">${uncolored ? colorOnSvg : colorOffSvg}</button>`
                + `<button class="bps-icon-btn bps-nogo-btn${noGo ? ' bps-nogo-on' : ''}" title="${noGo ? 'Unmark no-go zone' : 'Mark as no-go (dead space — nothing can be here)'}" data-type="zonetogglenogo" data-id="${escHtml(zoneDomId)}">${noGoSvg}</button>`
                + `<button class="bps-icon-btn" title="Edit zone" data-type="editzone" data-id="${escHtml(zoneDomId)}">${pencilSvg}</button>`
                + `<button class="bps-icon-btn" title="Remove zone" data-type="removezone" data-id="${escHtml(zoneDomId)}">${trashSvg}</button>`
                + '</span>';
            // A no-go zone's header wears a grey hatched accent instead of its
            // room colour, matching the map (issue #60).
            const headBg = noGo
                ? "repeating-linear-gradient(45deg, hsla(0,0%,45%,0.28) 0 6px, transparent 6px 12px)"
                : (uncolored ? "" : colorToTranslucent(zoneColor, 0.35));
            html += groupOpen(zoneDomId,
                `<span title="${escHtml(zone.entity_id)}">${escHtml(zone.entity_id)}${noGo ? ' <span class="bps-nogo-tag">no-go</span>' : ''}</span>`,
                `<span class="bps-count"> · ${inside.length}</span>`,
                zoneActions,
                headBg);
            if (inside.length) {
                html += "<ul>" + inside.map(receiverRow).join("") + "</ul>";
            }
            if (subs.length) {
                html += '<ul class="bps-subzone-list">' + subs.map(subRow).join("") + "</ul>";
            }
            html += "</div>";
        });
        // Sub-zones whose parent zone no longer exists — still listed so they
        // can be edited or deleted.
        const zoneIds = new Set((floor.zones || []).map(z => z.zone_id || z.entity_id));
        const orphanSubs = subzones.filter(s => !zoneIds.has(s.parent));
        if (orphanSubs.length) {
            html += groupOpen(`__orphan_subs__::${floorKey}`, "Unlinked sub-zones",
                `<span class="bps-count"> · ${orphanSubs.length}</span>`)
                + '<ul class="bps-subzone-list">' + orphanSubs.map(subRow).join("") + "</ul></div>";
        }
        const unzoned = receivers.filter(r => !claimed.has(r.entity_id));
        if (unzoned.length) {
            html += groupOpen(`__unzoned__::${floorKey}`, "No zone",
                `<span class="bps-count"> · ${unzoned.length}</span>`)
                + "<ul>" + unzoned.map(receiverRow).join("") + "</ul></div>";
        }
        tree.innerHTML = html || '<p class="bps-empty">No zones or receivers on this floor yet.</p>';
    }

    // =================================================================
    // Trilateration distance circles toggle
    // =================================================================

    const circleToggle = document.getElementById("circleToggle");
    circleToggle.checked = localStorage.getItem("bpsCircles") === "on"; // off by default
    circleToggle.addEventListener("change", () => {
        localStorage.setItem("bpsCircles", circleToggle.checked ? "on" : "off");
        // The toggle is only shown while tracking, so redraw the tracking view
        // (circles + receiver tints) immediately instead of waiting for the next
        // poll tick. redrawAll is a no-op-safe full repaint.
        if (img.naturalWidth > 0) redrawAll();
    });

    // Trace-path toggle: same lifecycle as the circles toggle (revealed only
    // while tracking, persisted, off by default).
    const traceToggle = document.getElementById("traceToggle");
    traceToggle.checked = localStorage.getItem("bpsTracePath") === "on"; // off by default
    traceToggle.addEventListener("change", () => {
        localStorage.setItem("bpsTracePath", traceToggle.checked ? "on" : "off");
        if (img.naturalWidth > 0) redrawAll();
    });

    // Receiver-distances toggle: needs no tracking session (it compares the
    // latest calibration solve against the map), so it is always visible.
    // Switching it on re-polls calibration for the freshest matrix; the
    // overlay repaints when that lands (see pollCalibration).
    const recDistToggle = document.getElementById("recDistToggle");
    const recDistLegend = document.getElementById("recDistLegend"); // colour key overlay
    recDistToggle.checked = localStorage.getItem("bpsRecDist") === "on"; // off by default
    // How many of each receiver's closest links to draw (0 = all). Only shown
    // while the overlay is on — it has nothing to configure otherwise.
    const recDistCount = document.getElementById("recDistCount");
    recDistCount.value = localStorage.getItem("bpsRecDistCount") || "0";
    if (![...recDistCount.options].some(o => o.value === recDistCount.value)) recDistCount.value = "0";
    // Filter links by calibration colour (all | green | blue | red | offcolour).
    const recDistColor = document.getElementById("recDistColor");
    recDistColor.value = localStorage.getItem("bpsRecDistColor") || "all";
    if (![...recDistColor.options].some(o => o.value === recDistColor.value)) recDistColor.value = "all";
    // Which detected distance the pills show and the colour is judged on
    // (calibrated | raw). Default calibrated — the post-correction residual.
    const recDistMode = document.getElementById("recDistMode");
    recDistMode.value = localStorage.getItem("bpsRecDistMode") || "calibrated";
    if (![...recDistMode.options].some(o => o.value === recDistMode.value)) recDistMode.value = "calibrated";
    // The three selectors live in an indented sub-row under the toggle, shown
    // as one unit only while the overlay is on.
    const recDistOptions = document.getElementById("recDistOptions");
    const showRecDistControls = () => {
        recDistOptions.style.display = recDistToggle.checked ? "flex" : "none";
    };
    showRecDistControls();
    recDistCount.addEventListener("change", () => {
        localStorage.setItem("bpsRecDistCount", recDistCount.value);
        if (img.naturalWidth > 0 && !drawToolActive()) redrawAll();
    });
    recDistColor.addEventListener("change", () => {
        localStorage.setItem("bpsRecDistColor", recDistColor.value);
        if (img.naturalWidth > 0 && !drawToolActive()) redrawAll();
    });
    recDistMode.addEventListener("change", () => {
        localStorage.setItem("bpsRecDistMode", recDistMode.value);
        if (img.naturalWidth > 0 && !drawToolActive()) redrawAll();
    });
    recDistToggle.addEventListener("change", async () => {
        localStorage.setItem("bpsRecDist", recDistToggle.checked ? "on" : "off");
        showRecDistControls();
        focusedRecDistLink = null; // start a fresh session with nothing isolated
        if (recDistToggle.checked) {
            // Judge what we have only AFTER the re-poll, so a toggle right
            // after page load doesn't toast "no data" while the fetch is still
            // in flight — and use the painter's own link computation, so "a
            // result exists but nothing is drawable" (receivers re-linked or
            // renamed since the solve) gets called out instead of a silently
            // empty map.
            await pollCalibration();
            const { links, result, matchedCount } = receiverDistanceLinks();
            if (!result) {
                bpsToast("No calibration data for this floor yet — run a calibration from the Calibration tab first.");
            } else if (!matchedCount) {
                bpsToast("The floor's calibration data no longer matches its placed receivers (re-linked or renamed since the solve?) — run a new calibration.");
            } else if (!links.length) {
                bpsToast("No links match the current colour filter — pick a different colour or 'All colours'.");
            }
        }
        if (img.naturalWidth > 0 && !drawToolActive()) redrawAll();
    });

    // =================================================================
    // Distance grid overlay (toggleable, meters or feet)
    // =================================================================

    let gridUnit = localStorage.getItem("bpsGridUnit") || "off"; // off | m | ft
    const gridToggle = document.getElementById("gridToggle");

    function updateGridButton() {
        // Short units ("m"/"ft") keep every label narrow enough to sit on one
        // line; a fixed button width (CSS) stops it hopping to a new row as the
        // label changes.
        gridToggle.textContent = gridUnit === "off" ? "Grid: off"
            : gridUnit === "m" ? "Grid: m" : "Grid: ft";
    }
    updateGridButton();

    gridToggle.addEventListener("click", () => {
        gridUnit = gridUnit === "off" ? "m" : gridUnit === "m" ? "ft" : "off";
        localStorage.setItem("bpsGridUnit", gridUnit);
        updateGridButton();
        // Redraw only when a floor plan is actually loaded; the preference
        // itself always cycles and persists.
        if (img.naturalWidth > 0) {
            clearCanvas();
            drawElements();
        }
    });

    function drawGrid() {
        if (gridUnit === "off") return;
        const floor = finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
        const scale = floor && floor.scale; // pixels per meter
        if (!scale) return;
        const unitPx = gridUnit === "m" ? scale : scale * 0.3048;
        // Thin the grid out when single units would be too dense on screen
        // at the current zoom level.
        let step = unitPx;
        let unitsPerLine = 1;
        while (step * view.zoom < 45) {
            step += unitPx;
            unitsPerLine += 1;
        }
        // Labels pinned to the visible edges, constant size on screen.
        const topWorld = -view.y / view.zoom;
        const leftWorld = -view.x / view.zoom;
        ctx.save();
        ctx.strokeStyle = "rgba(30, 60, 120, 0.18)";
        ctx.lineWidth = 1 / view.zoom;
        ctx.fillStyle = "rgba(30, 60, 120, 0.75)";
        ctx.font = `${14 / view.zoom}px system-ui, sans-serif`;
        for (let gx = step, i = unitsPerLine; gx < canvas.width; gx += step, i += unitsPerLine) {
            ctx.beginPath();
            ctx.moveTo(gx, 0);
            ctx.lineTo(gx, canvas.height);
            ctx.stroke();
            ctx.fillText(`${i}${gridUnit}`, gx + 3 / view.zoom, topWorld + 16 / view.zoom);
        }
        for (let gy = step, i = unitsPerLine; gy < canvas.height; gy += step, i += unitsPerLine) {
            ctx.beginPath();
            ctx.moveTo(0, gy);
            ctx.lineTo(canvas.width, gy);
            ctx.stroke();
            ctx.fillText(`${i}${gridUnit}`, leftWorld + 3 / view.zoom, gy - 4 / view.zoom);
        }
        ctx.restore();
    }

    // Floor images are served only to logged-in users, from
    // /api/bps/map/<file> (until 2.2.4 they sat in www/bps_maps, which Home
    // Assistant serves to anyone at /local/). An <img> can't send the Bearer
    // token, so the file is fetched through bpsFetch and drawn from a blob:
    // URL. Resolves to null when it can't be fetched.
    async function fetchFloorImage(name) {
        const url = `/api/bps/map/${encodeURIComponent(name)}`;
        try {
            const res = await bpsFetch(url);
            if (!res.ok) {
                console.error(`Failed to fetch floor image ${name}: ${res.status}`);
                return null;
            }
            return URL.createObjectURL(await res.blob());
        } catch (e) {
            console.error(`Failed to fetch floor image ${name}:`, e);
            return null;
        }
    }

    // Point img at a new floor picture, freeing the blob: URL it showed before.
    // A newer picture can replace one that is still loading, and then the
    // older load never settles; freeing here instead of only after a load
    // means no floor plan stays pinned in memory that way.
    function showFloorImage(src, isObjectUrl) {
        if (floorObjectUrl && floorObjectUrl !== src) URL.revokeObjectURL(floorObjectUrl);
        floorObjectUrl = isObjectUrl ? src : null;
        img.src = src;
    }

    // Display selected map
    async function selectExistingMap(value) {
        cancelFloorPicture(false);   // a new picture on show goes with the floor it was for
        const seq = ++floorImageSeq;
        // Abandon any in-progress draw/edit so its handlers and half-built
        // polygon can't bleed onto the newly-selected floor.
        removeListeners();
        buttonreset();
        zonePoints = [];
        selectedVertex = null;
        draggingZone = false;
        editTarget = null;
        // The floor switches now, not when its picture arrives: anything that
        // asks which floor is selected meanwhile (Delete Floor, calibration
        // Reset, Save) must get the floor that was picked, and keep getting
        // it. That includes dropping an unsaved upload: a Save during the
        // download would otherwise send that image under this floor's name.
        imgfilename = value;
        mapname.value = removeExtension(value);
        SelMapName = mapname.value;
        new_floor = false;
        floorEditUpdate();
        const src = await fetchFloorImage(value);
        if (seq !== floorImageSeq) {
            // A newer pick, an upload or Clear Canvas came in meanwhile.
            if (src) URL.revokeObjectURL(src);
            return;
        }
        // An empty src fires the image's error event, so a failed download is
        // reported by the same onerror path as an image that won't decode.
        showFloorImage(src || "", !!src);
        const current = () => seq === floorImageSeq;
        try {
            await setupCanvasWithImage(img, canvas, current);
        } finally {
            // The decoded picture stays in img (and draws) after this; the
            // URL itself is only needed while it loads.
            if (src) URL.revokeObjectURL(src);
        }
        if (!current()) return; // cleared or replaced while it decoded
        drawElements();
        historyAfterFloorChange();
    }

    mapSelector.addEventListener('change', async () => {
        if (!mapSelector.value) return;
        await selectExistingMap(mapSelector.value);
    });

    upload.addEventListener('change', event => {
        const file = event.target.files[0];
        if (!file) return;

        // A new image switches floors: drop any open adjust preview so its
        // (previous-floor) ghost/bar can't linger or apply onto the new floor.
        cancelAdjust();
        cancelFloorPicture(false);

        // A new image invalidates any running tracking session (it iterates
        // the selected floor's receivers, which are about to change).
        stoptrackstat = true;

        // Switch the selection to the new floor right away. Leaving the
        // previous floor selected kept ITS receivers listed in the sidebar
        // under the new image, where deleting them silently edited that floor.
        mapname.value = removeExtension(file.name);
        SelMapName = mapname.value;

        // An existing floor still downloading must not land on top of this.
        const seq = ++floorImageSeq;
        const reader = new FileReader();
        reader.onload = function () {
            if (seq !== floorImageSeq) return; // another floor was picked meanwhile
            showFloorImage(reader.result, false);
            // A floor picked while this decodes must not get this picture
            // painted under its name (the pick only replaces img later, once
            // its own download is in).
            const current = () => seq === floorImageSeq;
            setupCanvasWithImage(img, canvas, current).then(() => {
                if (current()) drawElements();
            });
        };
        reader.readAsDataURL(file);
        new_floor = true;
        floorEditUpdate();
    });

    // isCurrent: false once the picture was cleared or replaced while it
    // decoded, so a late load doesn't paint over what came after it.
    function setupCanvasWithImage(img, canvas, isCurrent = () => true) {
        return new Promise((resolve) => {
            const ctx = canvas.getContext('2d');
            
            img.onload = () => {
                if (isCurrent()) {
                    floorImageLoadedSeq = floorImageSeq;
                    setupImageSize(img, canvas);
                }
                resolve(); // Resolve when completed
            };
            img.onerror = () => {
                // Settle the promise so callers (including the startup
                // auto-open) continue instead of hanging forever.
                if (isCurrent()) {
                    console.error(`Failed to load floor image: ${img.src}`);
                    messdiv.innerHTML = '<p class="text-sm text-gray-500">Could not load the floor image for this map. Re-select it or upload a new image.</p>';
                }
                resolve();
            };
    
            // Add the buttons
            drawAreaButton.className = 'inline-flex items-center justify-center gap-2 whitespace-nowrap rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 [&amp;_svg]:pointer-events-none [&amp;_svg]:size-4 [&amp;_svg]:shrink-0 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2';
            drawAreaButton.innerHTML = `
                <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-pencil w-4 h-4 mr-2" data-component-name="Pencil"><path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"></path><path d="m15 5 4 4"></path></svg>
                    Draw Zone
                `;
            drawAreaButton.setAttribute('data-active', 'false');

            drawSubZoneButton.className = drawAreaButton.className;
            drawSubZoneButton.innerHTML = `
                <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-box-select w-4 h-4 mr-2" data-component-name="SubZone"><rect x="3" y="3" width="18" height="18" rx="2"></rect><rect x="8" y="8" width="8" height="8" rx="1"></rect></svg>
                    Draw Sub-Zone
                `;
            drawSubZoneButton.setAttribute('data-active', 'false');

            addDeviceButton.className = 'inline-flex items-center justify-center gap-2 whitespace-nowrap rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 [&_svg]:pointer-events-none [&_svg]:size-4 [&_svg]:shrink-0 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2';
            addDeviceButton.innerHTML = `
                <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-radio w-4 h-4 mr-2" data-component-name="Radio"><path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9"></path><path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5"></path><circle cx="12" cy="12" r="2"></circle><path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5"></path><path d="M19.1 4.9C23 8.8 23 15.1 19.1 19"></path></svg>
                    Place Receiver
                `;
            addDeviceButton.setAttribute('data-active', 'false');

            SetScaleButton.className = 'inline-flex items-center justify-center gap-2 whitespace-nowrap rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 [&_svg]:pointer-events-none [&_svg]:size-4 [&_svg]:shrink-0 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2';
            SetScaleButton.innerHTML = `
                <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-ruler w-4 h-4 mr-2" data-component-name="Ruler"><path d="M21.3 15.3a2.4 2.4 0 0 1 0 3.4l-2.6 2.6a2.4 2.4 0 0 1-3.4 0L2.7 8.7a2.41 2.41 0 0 1 0-3.4l2.6-2.6a2.41 2.41 0 0 1 3.4 0Z"></path><path d="m14.5 12.5 2-2"></path><path d="m11.5 9.5 2-2"></path><path d="m8.5 6.5 2-2"></path><path d="m17.5 15.5 2-2"></path></svg>
                    Set Scale
                `;
            SetScaleButton.setAttribute('data-active', 'false');
            
            clearCanvasButton.className = 'inline-flex items-center justify-center gap-2 whitespace-nowrap rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 [&_svg]:pointer-events-none [&_svg]:size-4 [&_svg]:shrink-0 border border-input bg-background hover:bg-accent hover:text-accent-foreground h-10 px-4 py-2';
            clearCanvasButton.innerHTML = `
                <svg width="24px" height="24px" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M9 9L15 15" stroke="#000000" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M15 9L9 15" stroke="#000000" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><circle cx="12" cy="12" r="9" stroke="#000000" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
                    Clear Canvas
                `;
            
            saveButton.className = 'inline-flex items-center justify-center gap-2 whitespace-nowrap rounded-md text-sm font-medium ring-offset-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 disabled:pointer-events-none disabled:opacity-50 [&amp;_svg]:pointer-events-none [&amp;_svg]:size-4 [&amp;_svg]:shrink-0 bg-primary text-primary-foreground hover:bg-primary/90 h-10 px-4 py-2';
            saveButton.innerHTML = `
                <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-save w-4 h-4 mr-2" data-component-name="Save"><path d="M15.2 3a2 2 0 0 1 1.4.6l3.8 3.8a2 2 0 0 1 .6 1.4V19a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"></path><path d="M17 21v-7a1 1 0 0 0-1-1H8a1 1 0 0 0-1 1v7"></path><path d="M7 3v4a1 1 0 0 0 1 1h7"></path></svg>
                    Save Floor Plan
                `;
            
            adjustZonesButton.className = drawAreaButton.className;
            adjustZonesButton.innerHTML = `
                <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-wand w-4 h-4 mr-2" data-component-name="Wand"><path d="m3 21 9-9"></path><path d="M15 4V2"></path><path d="M15 16v-2"></path><path d="M8 9h2"></path><path d="M20 9h2"></path><path d="M17.8 11.8 19 13"></path><path d="M15 9h.01"></path><path d="M17.8 6.2 19 5"></path><path d="M12.2 6.2 11 5"></path></svg>
                    Adjust Zones
                `;
            adjustZonesButton.setAttribute('data-active', 'false');

            adjustSubZonesButton.className = drawAreaButton.className;
            adjustSubZonesButton.innerHTML = `
                <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-wand w-4 h-4 mr-2" data-component-name="WandSub"><path d="m3 21 9-9"></path><path d="M15 4V2"></path><path d="M15 16v-2"></path><path d="M8 9h2"></path><path d="M20 9h2"></path><path d="M17.8 11.8 19 13"></path><path d="M15 9h.01"></path><path d="M17.8 6.2 19 5"></path><path d="M12.2 6.2 11 5"></path></svg>
                    Adjust Sub-zones
                `;
            adjustSubZonesButton.setAttribute('data-active', 'false');

            mapbuttondiv.appendChild(addDeviceButton);
            mapbuttondiv.appendChild(drawAreaButton);
            mapbuttondiv.appendChild(drawSubZoneButton);
            mapbuttondiv.appendChild(SetScaleButton);
            mapbuttondiv.appendChild(adjustZonesButton);
            mapbuttondiv.appendChild(adjustSubZonesButton);
            mapbuttondiv.appendChild(clearCanvasButton);
        });
    }


    function setupImageSize(img, canvas, fixedWidth = 2000) {
        const ctx = canvas.getContext('2d');
    
        const imgratio = img.height / img.width;
        const newwidth = fixedWidth; // Fixed width in pixels
        const newheight = newwidth * imgratio; // Height based on aspect ratio
    
        // Update canvas size (this also resets the canvas transform)
        canvas.width = newwidth;
        canvas.height = newheight;

        // A new floor image starts from the default viewport.
        view.zoom = 1;
        view.x = 0;
        view.y = 0;
    
        // Draw image on canvas
        ctx.drawImage(img, 0, 0, newwidth, newheight);
    }
    

    function removeExtension(fileName) {
        const lastDotIndex = fileName.lastIndexOf('.');
        if (lastDotIndex === -1) {
            return fileName;
        }
        return fileName.substring(0, lastDotIndex);
    }

    // Save data
    saveButton.addEventListener('click', async () => {
        let saveresult = await savedata();
        if(saveresult){
            tmpfinalcords = finalcords;
            saveButton.remove();
            bpsToast('Saved successfully!');
            // A new floor's picture is in the list once this is back: it's a
            // saved floor then, with Rename… and Change picture….
            getSavedMaps().then(floorEditUpdate);
            // Placements changed: re-render the calibration report so its
            // missing-receiver block reconciles against the new data now
            // (the idle-state poll never fires on its own), and refresh the
            // linking snapshot the sidebar/Debugging tab read.
            pollCalibration();
            if (!scannerLinkingLoading) loadScannerLinking();
        }
    });

    // =================================================================
    // Edit a saved floor: rename it, change its picture (issue #134)
    // =================================================================
    // A floor has no id: its name keys its picture, its calibration, the
    // robot survey and the history. So once a floor is saved its name box is
    // read-only (typing there used to fork an empty copy of the floor on the
    // next edit), and Rename… moves everything on the server in one go.
    const floorEditRow = document.getElementById('floorEditRow');
    const floorRenameBtn = document.getElementById('floorRename');
    const floorPictureBtn = document.getElementById('floorPicture');
    const floorPictureFile = document.getElementById('floorPictureFile');
    let floorPicturePreview = null;   // {file, url, floor, w, h} while a new picture is shown
    let floorRenaming = false;
    let floorPictureSaving = false;   // a kept picture on its way to the server
    const floorMapPanel = document.querySelector('[data-tabpanel="map"]');

    // While a rename is on its way nothing on the map tab can be touched: an
    // edit made meanwhile would be dropped when the renamed layout is read
    // back (and a Save of it would write the old name back).
    function floorRenamingSet(on) {
        floorRenaming = on;
        if (floorMapPanel) {
            floorMapPanel.inert = on;
            if (on) floorMapPanel.setAttribute('aria-busy', 'true');
            else floorMapPanel.removeAttribute('aria-busy');
        }
        floorEditUpdate();
    }

    // The open floor's saved picture (its file in the floor list), or "".
    function savedFloorFile(name) {
        if (!name) return "";
        return Array.from(mapSelector.options).map(o => o.value)
            .find(v => v && sameFloorName(removeExtension(v), name)) || "";
    }

    // The buttons show for a saved floor only, and the name box is read-only then.
    function floorEditUpdate() {
        const saved = !!SelMapName && !new_floor && !!savedFloorFile(SelMapName)
            && (finalcords.floor || []).some(f => sameFloorName(f.name, SelMapName));
        floorEditRow.style.display = saved ? "" : "none";
        mapname.readOnly = saved;
        mapname.title = saved ? "Use Rename… to change a saved floor's name" : "";
        floorRenameBtn.disabled = floorPictureBtn.disabled = !!floorPicturePreview || floorRenaming;
    }

    // Why the floor can't be renamed or get a new picture just now, or "".
    // Unsaved edits would be lost by the reload after a rename, or saved
    // later under the old name.
    function floorEditBlocked() {
        if (saveInFlight) return "A save is still on its way. Try again in a moment.";
        if (saveButton.isConnected) return "Save Floor Plan first (or reload the page to drop the changes).";
        if (adjustPreview) return "Apply or cancel Adjust first.";
        if (floorPicturePreview) return "Keep or cancel the new picture first.";
        if (floorPictureSaving) return "The new picture is still on its way.";
        if (floorRenaming) return "The floor is being renamed.";
        return "";
    }

    // The server checks the same (floor_edit.validate_name); this says it in the dialog.
    function floorRenameProblem(name, current, floors) {
        const clean = String(name || "").trim();
        if (!clean) return "Give the floor a name.";
        if (clean.length > 60) return "Keep the name to 60 characters or fewer.";
        if (/[\\/:*?"<>|\u0000-\u001f\u007f]/.test(clean) || clean.startsWith(".") || clean.endsWith(".")) {
            return 'A floor name can\'t contain / \\ : * ? " < > |, a line break, or start or end with a dot.';
        }
        if (clean === current) return "That is already the floor's name.";
        const clash = (floors || []).find(f => sameFloorName(f.name, clean) && !sameFloorName(f.name, current));
        if (clash) return `There is already a floor named "${clash.name}".`;
        return "";
    }

    floorRenameBtn.addEventListener('click', async () => {
        const blocked = floorEditBlocked();
        if (blocked) { bpsToast(blocked); return; }
        // The layout's spelling (the open floor's is its picture's file name).
        const floorObj = (finalcords.floor || []).find(f => sameFloorName(f.name, SelMapName));
        const old = floorObj ? floorObj.name : SelMapName;
        const name = await bpsPromptText(
            `Rename "${old}" to:\n\nIts picture, receivers, zones, calibration, robot survey and history `
            + "come along. Outside BPS, update what names it yourself: a map card's floor: or map_file: "
            + "option, and automations that check a tracker's floor sensor (it reads the new name from now on).",
            { initial: old, confirmText: "Rename", maxLength: 60,
              check: text => floorRenameProblem(text, old, finalcords.floor) });
        if (name === undefined) return;
        // Something may have changed while the dialog was open.
        const again = floorEditBlocked() || (sameFloorName(SelMapName, old) ? "" : "Another floor is open now.");
        if (again) { bpsToast(again); return; }
        const asked = name.trim();
        floorRenamingSet(true);
        // Each trace's newest point now: a point under the new name from
        // after this is the renamed floor's (no tracker can be on a floor the
        // layout doesn't have).
        const traceMarks = new Map();
        tracePointsByDevice.forEach((points, ent) => traceMarks.set(ent, points[points.length - 1]));
        let res, data;
        // The map tab stays inert until the renamed layout is read back: an
        // edit made before then would be dropped by the read.
        try {
            try {
                res = await bpsFetch('/api/bps/rename_floor', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ old, new: asked }),
                });
                data = await res.json().catch(() => ({}));
            } catch (e) {
                console.error("Rename floor:", e);
                res = null;     // no answer
            }
            if (res && res.ok) {
                // The open floor is renamed here as on the server, so even a read
                // back that fails leaves nothing that would write the old name back.
                floorEditRenameLocal(old, data.name, data.renames, traceMarks);
                const warnings = Array.isArray(data.warnings) ? data.warnings : [];
                if (!await floorEditReload(SelMapName, true)) {
                    bpsToast(`Renamed to "${data.name}", but the panel couldn't read it back. Reload the page `
                        + "before changing anything.");
                    return;
                }
                bpsToast(`Renamed to "${data.name}".` + (warnings.length
                    ? ` Its ${warnings.join(", ")} kept the old name: the Home Assistant log says why.` : ""));
                return;
            }
            if (res && res.status < 500) {
                bpsToast(bpsDenied(res) ? BPS_DENIED_TEXT : (data.error || "Could not rename the floor."));
                return;
            }
            // No answer, or a proxy's (502, 504): it may have gone through. Read
            // the floors again, so this page never saves the old name back.
            const reread = await floorEditReread();
            const floors = finalcords.floor || [];
            // Whether it went through, from the layout read back alone (the
            // list may have failed): the asked name there and the old one gone
            // (spelled exactly, for a change of case only).
            const caseOnly = sameFloorName(old, asked);
            const now = floors.find(f => caseOnly ? f.name === asked : sameFloorName(f.name, asked));
            const oldThere = floors.some(f => caseOnly ? f.name === old : sameFloorName(f.name, old));
            if (reread.layout && now && !oldThere) {
                // It did: the open floor follows, as when the answer comes.
                floorEditRenameLocal(old, now.name, undefined, traceMarks);
                await floorEditReload(SelMapName, false);
                pollCalibration();
                if (!scannerLinkingLoading) loadScannerLinking();
                bpsToast(reread.list ? `Renamed to "${now.name}".`
                    : `Renamed to "${now.name}", but the panel couldn't read the floor list back. Reload the page `
                      + "before changing anything.");
                return;
            }
            bpsToast(!(reread.layout && reread.list)
                ? "No answer from Home Assistant. Reload the page before changing anything."
                : res ? (data.error || "Could not rename the floor.")
                : "No answer from Home Assistant: the floor list is read again. If the floor looks wrong, "
                  + "reload the page.");
        } finally {
            floorRenamingSet(false);
        }
    });

    // What this page keeps by floor name itself: its copy of the layout (and
    // the rename count the server gave it), the open floor, the session's
    // trace and the history trail already loaded.
    // traceMarks {device: its newest trace point when the rename started}:
    // only points up to it can be a deleted floor's. Without it, all can.
    function floorEditRenameLocal(old, name, renames, traceMarks) {
        (finalcords.floor || []).forEach(f => { if (sameFloorName(f.name, old)) f.name = name; });
        // Only the count one up from this page's: a higher one takes in
        // renames made elsewhere that this copy doesn't have, and a Save
        // from it must go on being refused until it's read back.
        if (Number.isInteger(renames) && renames === (Number(finalcords.floor_renames) || 0) + 1) {
            finalcords.floor_renames = renames;
        }
        if (sameFloorName(SelMapName, old)) {
            SelMapName = name;
            mapname.value = name;
        }
        // What was under the new name before was a floor deleted since (the
        // server drops its points): never drawn on the renamed floor.
        const leftover = n => !sameFloorName(old, name) && sameFloorName(n, name);
        const retired = "\u0000retired";
        tracePointsByDevice.forEach((points, ent) => {
            const last = traceMarks ? points.lastIndexOf(traceMarks.get(ent)) : points.length - 1;
            points.forEach((p, i) => {
                if (!p.floor) return;
                if (i <= last && leftover(p.floor)) p.floor = retired;
                else if (sameFloorName(p.floor, old)) p.floor = name;
            });
        });
        const floors = historyState.data && historyState.data.floors;
        if (Array.isArray(floors)) {
            floors.forEach((f, i) => {
                if (leftover(f)) floors[i] = retired;
                else if (sameFloorName(f, old)) floors[i] = name;
            });
            // That hides the renamed floor's own points loaded while the
            // rename ran too: the window is read again from the server, which
            // tells them apart by time.
            if (!sameFloorName(old, name)) {
                Promise.resolve().then(historyLoad).catch(e => console.error("History after a rename:", e));
            }
        }
    }

    // The floor list again (and the layout, after a rename), then the floor
    // under its name, with a fresh download of its picture. False when the
    // layout couldn't be read back. The picture isn't waited for: its
    // download can be overtaken by another pick, and never end.
    async function floorEditReload(name, layoutToo) {
        const ok = layoutToo ? await fetchBPSData() : true;
        const listed = await getSavedMaps().catch(e => { console.error("Floor list:", e); return false; });
        try { plForgetImages(); } catch (e) { /* the placement card isn't set up yet */ }
        const file = savedFloorFile(name);
        if (file) {
            mapSelector.value = file;
            selectExistingMap(file).catch(e => console.error("Floor edit: reopening the floor:", e));
        }
        if (layoutToo) {
            pollCalibration();
            if (!scannerLinkingLoading) loadScannerLinking();
        }
        floorEditUpdate();
        return ok !== false && listed !== false;
    }

    // The layout and the floor list again, after a rename whose answer
    // never came (or came from a proxy): {layout, list}, each true when read.
    async function floorEditReread() {
        const read = { layout: false, list: false };
        try {
            read.layout = (await fetchBPSData()) !== false;
            read.list = (await getSavedMaps()) !== false;
        } catch (e) {
            console.error("Floor edit: reading the floors again:", e);
        } finally {
            floorEditUpdate();
        }
        return read;
    }

    floorPictureBtn.addEventListener('click', () => {
        const blocked = floorEditBlocked();
        if (blocked) { bpsToast(blocked); return; }
        floorPictureFile.value = "";
        floorPictureFile.click();
    });

    floorPictureFile.addEventListener('change', () => {
        const file = floorPictureFile.files && floorPictureFile.files[0];
        if (!file || !SelMapName) return;
        const blocked = floorEditBlocked();
        if (blocked) { bpsToast(blocked); return; }
        const floor = SelMapName;
        const seqAtPick = floorImageSeq;
        const was = { w: img.naturalWidth, h: img.naturalHeight };
        const url = URL.createObjectURL(file);
        const probe = new Image();
        probe.onload = () => {
            // Another floor (or picture) came in while this one decoded.
            if (seqAtPick !== floorImageSeq || !sameFloorName(SelMapName, floor) || floorPicturePreview) {
                URL.revokeObjectURL(url);
                return;
            }
            if (!probe.naturalWidth || !probe.naturalHeight) {
                URL.revokeObjectURL(url);
                bpsToast("That picture has no size the browser can read.");
                return;
            }
            const seq = ++floorImageSeq;
            floorPicturePreview = { file, url, floor, w: probe.naturalWidth, h: probe.naturalHeight };
            removeListeners();
            buttonreset();
            showFloorImage(url, false);
            const current = () => seq === floorImageSeq && !!floorPicturePreview;
            setupCanvasWithImage(img, canvas, current).then(() => {
                if (!current()) return;
                drawElements();
                showFloorPictureBar(was);
            });
            floorEditUpdate();
        };
        probe.onerror = () => {
            URL.revokeObjectURL(url);
            bpsToast("That file isn't a picture the browser can show.");
        };
        probe.src = url;
    });

    // "" when the new picture has the old one's shape, else what to look for.
    function floorPictureAspectNote(was, now) {
        if (!was.w || !was.h || !now.w || !now.h) return "";
        const a = was.h / was.w, b = now.h / now.w;
        if (Math.abs(a - b) / a <= 0.01) return "";
        return ` Its shape isn't the old one's (${was.w}×${was.h} before, ${now.w}×${now.h} now): `
            + "the receivers and zones keep their place from its top-left corner, so check they still "
            + "sit where they should, and move them if not.";
    }

    // ✓ Keep / ✕ Cancel where the layout tools put theirs, and what the new
    // picture changes in the strip above the map.
    function showFloorPictureBar(was) {
        hideFloorPictureBar();
        const p = floorPicturePreview;
        const actions = document.createElement('div');
        actions.id = 'bpsPictureActions';
        actions.className = 'bps-adjust-actions bps-picture-actions';
        actions.innerHTML = `
            <button type="button" id="bpsPictureKeep">✓ Keep this picture</button>
            <button type="button" id="bpsPictureCancel">✕ Cancel</button>
        `;
        (document.querySelector('.bps-canvas-wrap') || document.body).appendChild(actions);
        actions.querySelector('#bpsPictureKeep').addEventListener('click', keepFloorPicture);
        actions.querySelector('#bpsPictureCancel').addEventListener('click', () => cancelFloorPicture(true));
        const controls = document.getElementById('bpsAdjustControls');
        if (controls) {
            controls.textContent = `The new picture for "${p.floor}", under its receivers and zones.`
                + floorPictureAspectNote(was, p) + " Nothing changes until you keep it.";
            controls.style.display = '';
        }
    }

    function hideFloorPictureBar() {
        const actions = document.getElementById('bpsPictureActions');
        if (actions) actions.remove();
        const controls = document.getElementById('bpsAdjustControls');
        if (controls && !adjustPreview) { controls.textContent = ''; controls.style.display = 'none'; }
    }

    // Drop the new picture. reload: show the saved one again (Cancel); not
    // when the floor is being switched, cleared or deleted anyway.
    async function cancelFloorPicture(reload) {
        const p = floorPicturePreview;
        if (!p) return;
        floorPicturePreview = null;
        hideFloorPictureBar();
        URL.revokeObjectURL(p.url);
        floorEditUpdate();
        if (reload && sameFloorName(SelMapName, p.floor)) {
            const file = savedFloorFile(p.floor);
            if (file) await selectExistingMap(file);
        }
    }

    async function keepFloorPicture() {
        const p = floorPicturePreview;
        if (!p || floorPictureSaving) return;
        // The floor is opened again afterwards, and an edit made meanwhile
        // would be left with no Save button.
        if (saveButton.isConnected) {
            bpsToast("Save Floor Plan first (or reload the page to drop the changes).");
            return;
        }
        // Cancel too: the saved picture shown again mid-write would be the old one.
        const keep = document.getElementById('bpsPictureKeep');
        const cancel = document.getElementById('bpsPictureCancel');
        const busy = on => { if (keep) keep.disabled = on; if (cancel) cancel.disabled = on; };
        busy(true);
        floorPictureSaving = true;
        const body = new FormData();
        body.append('floor', p.floor);
        body.append('file', p.file, p.file.name);
        try {
            const res = await bpsFetch('/api/bps/floor_picture', { method: 'POST', body });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                floorPictureSaving = false;
                bpsToast(bpsDenied(res) ? BPS_DENIED_TEXT : (data.error || "Could not save the new picture."));
                busy(false);
                return;
            }
            // Another floor may be open by now, with a new picture of its
            // own on show: that one stays.
            const stillHere = floorPicturePreview === p;
            // The layout is as it was: only the list and the picture are read
            // again. The floor is opened again whenever it's the one open with
            // no other new picture on show (the survey tab may have dropped
            // this one's preview while it was sent). The tools wait until
            // then: opening it would cut one off.
            try {
                if (stillHere) await cancelFloorPicture(false);
                if (sameFloorName(SelMapName, p.floor) && !floorPicturePreview) await floorEditReload(data.floor, false);
                else { await getSavedMaps(); try { plForgetImages(); } catch (e) { /* not set up yet */ } }
            } catch (e) {
                console.error("Floor picture: reading the floors again:", e);
            } finally {
                floorPictureSaving = false;
                floorEditUpdate();
            }
            bpsToast(`"${data.floor}" has its new picture.`);
        } catch (e) {
            floorPictureSaving = false;
            console.error("Floor picture:", e);
            bpsToast("Could not save the new picture.");
            busy(false);
        }
    }

    // =================================================================
    // Adjust zones — square boxy rooms, snap shared boundaries, remove
    // overlaps. Previews the backend proposal (green ghost) before applying.
    // =================================================================
    function currentFloor() {
        return finalcords.floor.find(f => sameFloorName(f.name, SelMapName));
    }

    adjustZonesButton.addEventListener('click', () => {
        // Same button toggles closed; the other switches the preview target.
        if (adjustPreview && adjustTarget === 'zones') { cancelAdjust(); return; }
        openAdjustPreview('zones');
    });
    adjustSubZonesButton.addEventListener('click', () => {
        if (adjustPreview && adjustTarget === 'subzones') { cancelAdjust(); return; }
        openAdjustPreview('subzones');
    });

    async function openAdjustPreview(target) {
        // Validate the target set BEFORE tearing down any open preview, so
        // clicking the other Adjust button on a floor that lacks that set is a
        // no-op + toast, not silent destruction of the current preview.
        const floor = currentFloor();
        if (!floor) { bpsToast('Select a floor first.'); return; }
        if (floorPicturePreview) { bpsToast('Keep or cancel the new picture first.'); return; }
        if (floorPictureSaving) { bpsToast('The new picture is still on its way.'); return; }
        if (target === 'subzones') {
            if (!Array.isArray(floor.subzones) || floor.subzones.length < 1) {
                bpsToast('Draw at least one sub-zone on this floor first.');
                return;
            }
        } else if (!Array.isArray(floor.zones) || floor.zones.length < 2) {
            bpsToast('Draw at least two zones on this floor first.');
            return;
        }
        buttonreset(); // leave any active draw tool / clear a stale preview
        adjustTarget = target;
        showAdjustBar(22); // ~27cm default at a typical scale
        await runAdjustPreview();
    }

    async function runAdjustPreview() {
        const floor = currentFloor();
        // #bpsAdjustActions is the "adjust UI open" sentinel; the knobs live in
        // the separate centered strip above the map.
        const open = document.getElementById('bpsAdjustActions');
        const tolEl = document.getElementById('bpsAdjustTol');
        const squareEl = document.getElementById('bpsAdjustSquare');
        const summary = document.getElementById('bpsAdjustSummary');
        if (!floor || !open || !tolEl || !squareEl || !summary) return;
        // Capture the run + floor + target so a slow response that arrives after
        // the user cancelled, switched floors/target, or moved the slider again
        // is dropped (no stale/wrong ghost; last change wins).
        const myFloor = SelMapName;
        const myTarget = adjustTarget;
        const myRun = ++adjustRunSeq;
        const tolPx = Number(tolEl.value);
        const square = squareEl.checked;
        summary.textContent = 'Computing…';
        try {
            const res = await bpsFetch('/api/bps/adjust_zones', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    target: myTarget,
                    zones: floor.zones,
                    subzones: floor.subzones || [],
                    options: { tolerance: tolPx, square },
                }),
            });
            const data = res.ok ? await res.json() : null;
            if (myRun !== adjustRunSeq || !document.getElementById('bpsAdjustActions')
                || !sameFloorName(SelMapName, myFloor)) {
                return; // superseded / cancelled / floor changed
            }
            if (!data) { summary.textContent = bpsDenied(res) ? BPS_DENIED_TEXT : 'Adjust failed.'; return; }
            adjustPreview = {
                target: myTarget,
                zones: data.zones || [],
                subzones: data.subzones || [],
                changes: data.changes || [],
                warnings: data.warnings || [],
            };
            summary.textContent = adjustSummaryText(adjustPreview);
            if (mapReady()) redrawAll();
        } catch (e) {
            if (myRun === adjustRunSeq && document.getElementById('bpsAdjustActions')) {
                summary.textContent = 'Adjust failed.';
            }
        }
    }

    function adjustSummaryText(p) {
        const noun = p.target === 'subzones' ? 'sub-zones' : 'zones';
        const squared = p.changes.filter(c => c.squared).length;
        const moved = p.changes.filter(c => c.max_move_px > 1).length;
        const scale = (currentFloor() || {}).scale;
        const maxMove = p.changes.reduce((m, c) => Math.max(m, c.max_move_px || 0), 0);
        const cm = scale ? ` (max ${(maxMove / scale * 100).toFixed(0)}cm)` : '';
        const tail = p.target === 'subzones' ? 'clamped to parents' : 'overlaps removed';
        let t = `${noun}: ${squared} squared · ${moved} nudged${cm} · ${tail}`;
        if (p.warnings.length) t += ` · ${p.warnings.length} note(s)`;
        return t;
    }

    function showAdjustBar(defaultPx) {
        hideAdjustBar();
        const scale = (currentFloor() || {}).scale;
        const cmFor = px => scale ? `${(px / scale * 100).toFixed(0)}cm` : `${px}px`;
        // ✓ Apply / ✕ Cancel pinned to the map's top-left corner, exactly where
        // the layout tools show ✓ Save / ✕ Cancel. #bpsAdjustActions doubles as
        // the "adjust UI open" sentinel (created here, removed in hideAdjustBar).
        const actions = document.createElement('div');
        actions.id = 'bpsAdjustActions';
        actions.className = 'bps-adjust-actions';
        actions.innerHTML = `
            <button type="button" id="bpsAdjustApply">✓ Apply</button>
            <button type="button" id="bpsAdjustCancel">✕ Cancel</button>
        `;
        (document.querySelector('.bps-canvas-wrap') || document.body).appendChild(actions);
        actions.querySelector('#bpsAdjustApply').addEventListener('click', applyAdjust);
        actions.querySelector('#bpsAdjustCancel').addEventListener('click', cancelAdjust);

        // Summary + tuning knobs go in a centered strip ABOVE the map (a static
        // container between the setup row and the canvas), so they never cover
        // the zones being adjusted.
        const controls = document.getElementById('bpsAdjustControls');
        if (controls) {
            controls.innerHTML = `
                <span id="bpsAdjustSummary" class="bps-adjust-summary">Computing…</span>
                <label class="bps-adjust-ctl">Snap
                    <input type="range" id="bpsAdjustTol" min="6" max="60" step="2" value="${defaultPx}">
                    <span id="bpsAdjustTolVal">${cmFor(defaultPx)}</span>
                </label>
                <label class="bps-adjust-ctl"><input type="checkbox" id="bpsAdjustSquare" checked> Square rooms</label>
            `;
            controls.style.display = '';
            const tol = controls.querySelector('#bpsAdjustTol');
            const tolVal = controls.querySelector('#bpsAdjustTolVal');
            let debounce = null;
            tol.addEventListener('input', () => {
                tolVal.textContent = cmFor(Number(tol.value));
                clearTimeout(debounce);
                debounce = setTimeout(runAdjustPreview, 250);
            });
            controls.querySelector('#bpsAdjustSquare').addEventListener('change', runAdjustPreview);
        }
    }

    function hideAdjustBar() {
        const actions = document.getElementById('bpsAdjustActions');
        if (actions) actions.remove();
        const controls = document.getElementById('bpsAdjustControls');
        // The strip says what the new picture on show changes: it stays.
        if (controls && !floorPicturePreview) { controls.innerHTML = ''; controls.style.display = 'none'; }
    }

    function cancelAdjust() {
        const had = adjustPreview || document.getElementById('bpsAdjustActions');
        adjustRunSeq++; // invalidate any in-flight preview response
        adjustPreview = null;
        hideAdjustBar();
        if (had && mapReady()) redrawAll();
    }

    function applyAdjust() {
        if (!adjustPreview) return;
        const floor = currentFloor();
        if (!floor) { cancelAdjust(); return; }
        // Apply only the set being adjusted into finalcords (not yet persisted —
        // Save Floor Plan writes it, reloading discards, matching every other
        // panel edit).
        const isSub = adjustPreview.target === 'subzones';
        if (isSub) {
            floor.subzones = adjustPreview.subzones;
        } else {
            floor.zones = adjustPreview.zones;
        }
        const warnings = adjustPreview.warnings;
        adjustPreview = null;
        hideAdjustBar();
        if (mapReady()) redrawAll();
        savebuttondiv.appendChild(saveButton);
        let msg = `${isSub ? 'Sub-zones' : 'Zones'} adjusted — review, then Save Floor Plan (reload to discard).`;
        if (warnings.length) msg += ` Note: ${warnings[0]}`;
        bpsToast(msg);
    }

    //When clicking the delete button, remove the floor and reset the canvas.
    deleteButton.addEventListener("click", async function () {
        const userConfirmed = await bpsConfirm(
            `Remove the floor "${SelMapName}"? This deletes its map, zones and sub-zones.`,
            { confirmText: "Delete floor", danger: true }
        );
        if (!userConfirmed) return;
        // Delete is greyed out while a save runs, but one can start while
        // this dialog is open. Bail out before touching anything.
        if (saveInFlight) {
            bpsToast("A save is still on its way. Try Delete Floor again in a moment.");
            return;
        }
        if (floorRenaming) {
            bpsToast("The floor is being renamed. Try Delete Floor again in a moment.");
            return;
        }
        if (floorPicturePreview || floorPictureSaving) {
            bpsToast("Keep or cancel the new picture first.");
            return;
        }

        // Keep the removed entries so a failed save can restore them.
        const removedFloors = finalcords.floor.filter(floor => sameFloorName(floor.name, SelMapName));
        finalcords.floor = finalcords.floor.filter(floor => !sameFloorName(floor.name, SelMapName));

        // Remove the map image belonging to the floor being deleted — not
        // whichever file the dropdown happened to point at last.
        const mapFile = Array.from(mapSelector.options)
            .map(option => option.value)
            .find(value => sameFloorName(removeExtension(value), SelMapName));
        imgfilename = mapFile || "";
        removefile = Boolean(mapFile);

        // A delete is never a new-floor save: without this, savedata would
        // suppress the 'remove' field and upload any pending image instead.
        new_floor = false;
        upload.value = "";

        // Another floor can be picked while the save is on its way; the toast
        // and the clean-up below are about the floor this delete removed.
        const deletedName = SelMapName;
        const seqAtDelete = floorImageSeq;

        // Deleting must not be blocked by the scale requirement of normal saves.
        let saveresult = false;
        try {
            saveresult = await savedata(true);
        } finally {
            if (!saveresult) {
                finalcords.floor = finalcords.floor.concat(removedFloors); //If not able to delete, restore the array
            }
            removefile = false;
        }
        if(saveresult){
            bpsToast("The floor named "+deletedName+" has been removed!");
            console.log("Updated data:", finalcords); // Control the updated data
            if (floorImageSeq === seqAtDelete) {
                floorImageSeq++; // a download of the deleted floor must not land now
                ctx.clearRect(0, 0, canvas.width, canvas.height);
                mapname.value = "";
                // Nothing may name the deleted floor now. img still holds its
                // picture, and mapReady() lets a zoom or redraw paint it again
                // for as long as SelMapName is set.
                SelMapName = "";
                imgfilename = "";
                deleteButton.remove();
            }
            // The floor list refreshes below, but not at once: drop the deleted
            // floor's entry now, so nothing picks it meanwhile (the robot
            // survey switches the map to its floor when none is shown).
            const gone = Array.from(mapSelector.options).findIndex(o => o.value === mapFile);
            if (mapFile && gone >= 0) mapSelector.remove(gone);
            floorEditUpdate();
            getSavedMaps().then(floorEditUpdate);
        }
    });

    async function savedata(skipScaleCheck = false){
        if (saveInFlight) {
            bpsToast("Still saving. Try again in a moment.");
            return;
        }
        // The rename saves the layout under the new name; this one still has
        // the old name, and would write it back.
        if (floorRenaming) {
            bpsToast("The floor is being renamed. Save again in a moment.");
            return;
        }
        if(!skipScaleCheck && myScaleVal == null){
            bpsToast("You have not added a scale, it won't work without it!");
            return;
        }

        removeListeners();
        const data = new FormData();
        data.append('coordinates', JSON.stringify(finalcords)); 
        data.append('new_floor', new_floor);

        if(removefile === true && new_floor === false){
            data.append('remove', imgfilename);
        }

        if(new_floor){ // Add filedata to variable 'data' if there is a new floor
            const file = upload.files[0];
            if (!file) {
                bpsToast("No floor image is selected — please choose the floor image again.");
                return;
            }
            // Lower case, as a rename and a new picture write it: a re-upload
            // of "Plan.JPG" must overwrite "Ground.jpg", not fork "Ground.JPG".
            const extension = file.name.substring(file.name.lastIndexOf('.')).toLowerCase();
            // Reuse the exact name of an already saved map for this floor so
            // re-uploads overwrite it instead of forking a case-variant file.
            const existingMap = Array.from(mapSelector.options)
                .map(option => option.value)
                .find(value => value && sameFloorName(removeExtension(value), SelMapName));
            // A picture saved as "Ground.JPG" (before uploads were lower-cased)
            // keeps its name, so the upload still replaces it.
            const sameKind = existingMap
                && existingMap.substring(existingMap.lastIndexOf('.')).toLowerCase() === extension;
            const newFileName = existingMap
                ? (sameKind ? existingMap : removeExtension(existingMap) + extension)
                : `${SelMapName}${extension}`; // Build the new filename
            const renamedFile = new File([file], newFileName, { type: file.type });

            if (renamedFile) {
                data.append('file', renamedFile);
            } else {
                console.log("No file uploaded.");
            }
        }

        // Every new floor picture bumps floorImageSeq. A floor picked or an
        // image uploaded while this save is on its way is newer than what it
        // sent: the clean-up below must leave that picture's tools and its
        // pending upload (new_floor) alone.
        const seqAtSave = floorImageSeq;
        saveInFlight = saveButton.disabled = deleteButton.disabled = true;
        try {
            const response = await bpsFetch('/api/bps/save_text', {
                method: 'POST',
                body: data,
            });
            if (response.ok) {
                if (floorImageSeq === seqAtSave) {
                    drawAreaButton.remove();
                    addDeviceButton.remove();
                    clearCanvasButton.remove();
                    SetScaleButton.remove();
                    saveButton.remove();
                    new_floor = false;
                }
                return true;
            } else {
                // 409: the server says why (a floor renamed since this page loaded).
                const why = response.status === 409 ? await response.text().catch(() => "") : "";
                bpsToast(bpsDenied(response) ? BPS_DENIED_TEXT : (why || 'Error saving data!'));
            }
        } catch (error) {
            console.error('Error saving data:', error);
            bpsToast('Error saving data!');
        } finally {
            saveInFlight = saveButton.disabled = deleteButton.disabled = false;
        }
    }

    // =================================================================
    // Receiver calibration
    // =================================================================

    const calibStart = document.getElementById('calibStart');
    const calibCancel = document.getElementById('calibCancel');
    const calibApply = document.getElementById('calibApply');
    const calibReset = document.getElementById('calibReset');
    const calibStatus = document.getElementById('calibStatus');
    const calibResults = document.getElementById('calibResults');
    const calibDuration = document.getElementById('calibDuration');
    const calibAuto = document.getElementById('calibAuto');
    const calibManualControls = document.getElementById('calibManualControls');
    const calibHold = document.getElementById('calibHold');
    let calibTimer = null;
    let calibLastResults = {};
    // {floor: {receiver: correction}} the backend tracks with right now; null
    // until it has said so.
    let calibInUse = null;
    let calibInUseSource = null;    // {floor: "robot"} when the robot survey set them

    // Calibration-tab callers key off the Floor-name box (mapname.value); the
    // map overlay passes SelMapName instead, so mid-rename typing can't detach
    // the overlay from the floor actually on screen.
    function selectedFloorResult(results, floorName = mapname.value) {
        for (const name of Object.keys(results || {})) {
            if (sameFloorName(name, floorName)) return results[name];
        }
        return null;
    }

    async function calibRequest(body) {
        const res = await bpsFetch('/api/bps/calibration', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.error || `Calibration request failed (${res.status})`);
        return data;
    }

    // The missing lists are baked into the solve-result snapshot, but
    // placements can change afterwards (re-link, add, remove + save).
    // Reconcile against the CURRENT floor data so a replaced receiver drops
    // out immediately instead of being reported missing until the next solve,
    // and anything placed since the solve is listed as pending, not missing.
    function calibMissingNow(result) {
        const floorNow = (finalcords.floor || []).find(f => sameFloorName(f.name, result.floor));
        const placedNow = floorNow
            ? new Set((floorNow.receivers || []).map(r => r && r.entity_id).filter(Boolean))
            : null;
        const still = list => placedNow ? list.filter(s => placedNow.has(s)) : list.slice();
        const missUnmatched = still(result.missing_unmatched || []);
        const missNoData = still(result.missing_no_data || []);
        let placedSince = [];
        if (placedNow) {
            const inReport = new Set([
                ...Object.keys(result.receivers || {}),
                ...(result.missing_unmatched || []),
                ...(result.missing_no_data || []),
            ]);
            placedSince = [...placedNow].filter(s => !inReport.has(s)).sort();
        }
        return { missUnmatched, missNoData, placedSince };
    }

    // The report is a snapshot of the last solve and outlives a reset, so on
    // its own it can't tell whether its corrections are the ones in use.
    function calibCorrectionsInUse(result) {
        return calibInUse ? selectedFloorResult(calibInUse, result.floor) : null;
    }

    function calibRobotNote(floorName) {
        const source = calibInUseSource ? selectedFloorResult(calibInUseSource, floorName) : null;
        return source === "robot"
            ? "The corrections in use came from the robot's runs (Robot survey tab, Calibrate from runs)." : "";
    }

    function calibNotInUseNote(result) {
        const inUse = calibCorrectionsInUse(result);
        if (inUse && !Object.keys(inUse).length) {
            return "No corrections in use on this floor: the table is the last solve's report.";
        }
        return inUse ? calibRobotNote(result.floor) : "";
    }

    function renderCalibrationResult(result) {
        const miss = calibMissingNow(result);
        const missingCount = miss.missUnmatched.length + miss.missNoData.length;
        calibStatus.textContent =
            `Floor ${result.floor}: ${result.pairs_used} pairs (${result.bidirectional_pairs} bidirectional), ` +
            `typical error ×${result.error_factor_before} → ×${result.error_factor_after} predicted after correction.` +
            (missingCount ? ` ${missingCount} placed receiver${missingCount > 1 ? "s" : ""} missing — see below.` : "");
        const notInUse = calibNotInUseNote(result);
        if (notInUse) calibStatus.textContent += ` ${notInUse}`;

        const slugs = Object.keys(result.receivers).sort();
        const cells = {};
        (result.matrix || []).forEach(m => { cells[`${m.tx}|${m.rx}`] = m; });
        const lowConfidence = result.low_confidence || [];

        let html = '<table style="border-collapse:collapse; font-size:11px; margin-top:8px">'
            + '<tr><th style="text-align:left; padding:2px 6px">tx \\ rx</th>';
        slugs.forEach(s => {
            html += `<th class="bps-calib-colhead"><div><span>${escHtml(s)}</span></div></th>`;
        });
        const inUse = calibCorrectionsInUse(result);
        html += '<th class="bps-calib-colhead"><div><span>solved correction</span></div></th>'
            + (inUse ? '<th class="bps-calib-colhead"><div><span>in use now</span></div></th>' : '') + '</tr>';
        slugs.forEach(tx => {
            html += `<tr><td style="padding:2px 6px; white-space:nowrap">${escHtml(tx)}${lowConfidence.includes(tx) ? ' ⚠' : ''}</td>`;
            slugs.forEach(rx => {
                const m = cells[`${tx}|${rx}`];
                if (!m) {
                    html += '<td style="background:#eee"></td>';
                    return;
                }
                // Blue = measuring short, green = accurate, red = measuring long.
                const p = Math.max(-1, Math.min(1, m.error_pct / 100));
                const hue = 240 - (p + 1) * 120;
                html += `<td title="true ${m.true_m} m · measured ${m.measured_m} m · corrected ${m.corrected_m} m · ${m.samples} samples" `
                    + `style="background:hsl(${hue},55%,55%); color:#fff; text-align:center; padding:2px 4px">`
                    + `${m.error_pct > 0 ? '+' : ''}${Math.round(m.error_pct)}%</td>`;
            });
            html += `<td style="text-align:center; padding:2px 6px">×${escHtml(String(result.receivers[tx]))}</td>`;
            if (inUse) {
                html += `<td style="text-align:center; padding:2px 6px">${inUse[tx] ? `×${escHtml(String(inUse[tx]))}` : 'none'}</td>`;
            }
            html += '</tr>';
        });
        html += '</table>';
        if (lowConfidence.length) {
            html += `<p class="text-sm text-gray-500" style="margin-top:6px">⚠ Low confidence (aggressive correction or few pairs): ${escHtml(lowConfidence.join(', '))} — verify those receivers before applying.</p>`;
        }
        // Placed receivers absent from the matrix, with WHY (issue #63): the
        // report is built only from scanners that produced matched samples, so
        // without this a drifted or silent scanner just vanished. Lists come
        // from calibMissingNow, reconciled against the current placements —
        // which include UNSAVED edits, so say so (and if unsaved edits emptied
        // the list, keep the block with just the note rather than silently
        // hiding a receiver the backend still reports missing).
        const unsavedEdits = savebuttondiv.contains(saveButton);
        const rawMissing = (result.missing_unmatched || []).length + (result.missing_no_data || []).length;
        if (miss.missUnmatched.length || miss.missNoData.length || miss.placedSince.length || (unsavedEdits && rawMissing)) {
            html += '<div class="bps-calib-missing">'
                + '<div class="bps-calib-missing-title">Placed on this floor but missing from this report</div>';
            if (miss.missUnmatched.length) {
                html += `<p><strong>No matching Bermuda scanner:</strong> ${escHtml(miss.missUnmatched.join(', '))} — `
                    + 'the device name no longer matches the placed id (usually a rename after moving the probe). '
                    + 'Check the <strong>Debugging</strong> tab, or rename the device/entity so they match.</p>';
            }
            if (miss.missNoData.length) {
                html += `<p><strong>Matched, but no beacon samples:</strong> ${escHtml(miss.missNoData.join(', '))} — `
                    + 'the scanner was found but produced no usable probe-to-probe adverts. '
                    + 'Check the probe is advertising its iBeacon (or sample longer).</p>';
            }
            if (miss.placedSince.length) {
                html += `<p><strong>Placed since this report:</strong> ${escHtml(miss.placedSince.join(', '))} — `
                    + 'will be included on the next calibration run (auto mode re-solves every 15 minutes).</p>';
            }
            if (unsavedEdits) {
                html += '<p class="bps-calib-missing-note">Reflects unsaved edits — Save Floor Plan to apply them.</p>';
            }
            html += '</div>';
        }
        calibResults.innerHTML = html;
    }

    function renderCalibration(status) {
        const auto = status.mode === 'auto';
        const manualSampling = status.mode === 'manual' && status.state === 'sampling';
        calibLastResults = status.results || {};
        calibInUse = status.in_use || null;
        calibInUseSource = status.in_use_source || null;
        calibAuto.checked = auto;
        calibManualControls.style.display = auto ? 'none' : '';
        calibStart.style.display = manualSampling ? 'none' : '';
        calibCancel.style.display = manualSampling ? '' : 'none';
        const result = selectedFloorResult(calibLastResults);
        // Auto mode applies by itself; the button is for manual runs only.
        calibApply.style.display = !auto && result ? '' : 'none';

        // A robot survey holds auto calibration for its whole run, so every
        // stop is scored under the same corrections; the backend refuses
        // start/apply/reset/auto meanwhile. Grey them out rather than let the
        // switch flip and bounce back with an error. Cancel stays: a manual
        // run already sampling may still be stopped.
        const hold = status.hold && typeof status.hold === 'object' ? status.hold : null;
        [calibAuto, calibDuration, calibStart, calibApply, calibReset].forEach(el => { el.disabled = !!hold; });
        if (calibHold) {
            calibHold.style.display = hold ? '' : 'none';
            // `since` is epoch seconds; anything else (e.g. a monotonic clock)
            // is left out rather than shown as a 1970 time.
            const since = hold && typeof hold.since === 'number' && hold.since > 1e9
                ? new Date(hold.since * 1000) : null;
            calibHold.textContent = hold
                ? 'Paused while the robot survey runs'
                    + (since
                        ? ` (since ${since.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })})` : '')
                    + '. Auto calibration and manual runs come back when it ends.'
                : '';
        }
        // The hold means a run is on: follow it (the map draws it) even if
        // the Robot survey tab was never opened, or was last seen idle (a run
        // started from another browser). surveyReady comes first: this can
        // run before the survey block below has initialised. Once the poll
        // sees the run, the survey's own 2 s polling takes over.
        if (hold && surveyReady && !surveyRunActive()) pollSurvey();

        const pairs = Object.keys(status.pair_counts || {}).length;
        if (auto) {
            if (result) renderCalibrationResult(result);
            else calibResults.innerHTML = '';
            // Set the status line AFTER rendering the result, which writes its
            // own summary into it; the auto line carries the result summary too.
            let line = `Auto calibration running · ${pairs} receiver pairs in the window`;
            if (status.error) line += ` · ${status.error}`;
            else if (status.last_solved_at) line += ` · last solve ${status.last_solved_at}`;
            else line += ' · first solve after a few minutes of data';
            if (result) {
                line += ` · floor ${result.floor}: ${result.pairs_used} pairs used, `
                    + `typical error ×${result.error_factor_before} → ×${result.error_factor_after}`;
                // Keep the missing-receiver pointer (issue #63) — this line
                // replaces the one renderCalibrationResult just wrote. Same
                // reconciled lists so a replaced receiver isn't counted.
                const m = calibMissingNow(result);
                const missing = m.missUnmatched.length + m.missNoData.length;
                if (missing) line += ` · ${missing} placed receiver${missing > 1 ? "s" : ""} missing — see below`;
                const notInUse = calibNotInUseNote(result);
                if (notInUse) line += ` · ${notInUse}`;
            } else if (calibRobotNote(mapname.value)) {
                line += ` · ${calibRobotNote(mapname.value)}`;
            }
            calibStatus.textContent = line;
            return;
        }
        if (manualSampling) {
            const total = status.duration || 1;
            const left = status.seconds_left || 0;
            const done = total - left;
            calibStatus.textContent =
                `Sampling floor ${status.floor}… ${Math.floor(done / 60)}:${String(done % 60).padStart(2, '0')}`
                + ` of ${Math.floor(total / 60)} min · ${pairs} receiver pairs heard so far.`;
            return;
        }
        if (status.state === 'error') {
            calibStatus.textContent = `Calibration failed: ${status.error}`;
            return;
        }
        if (result) {
            renderCalibrationResult(result);
            return;
        }
        const robotNote = calibRobotNote(mapname.value);
        calibStatus.textContent = 'Idle. Select a floor, then start a run — or enable auto calibration.'
            + (robotNote ? ` ${robotNote}` : '');
        calibResults.innerHTML = '';
    }

    async function pollCalibration() {
        try {
            const res = await bpsFetch('/api/bps/calibration');
            if (!res.ok) return;
            const status = await res.json();
            renderCalibration(status);
            // The receiver-distances overlay renders from these results, so a
            // fresh solve should show on the map without a manual repaint. Same
            // guards as fetchReceiverStatus: never mid-draw/edit (a repaint
            // would wipe the tool overlay), and never mid-tracking (that loop
            // repaints every tick and will pick the new results up on its own).
            if (recDistToggle.checked && mapReady() && !drawToolActive() && !editTarget && !pollTrackActive) redrawAll();
            // While a robot survey holds calibration, keep looking (also with
            // auto off): nothing else would notice the hold go, and the
            // controls would stay greyed out after the run.
            const hold = status.hold && typeof status.hold === 'object';
            const wantInterval = status.mode === 'auto' ? 10000
                : status.state === 'sampling' ? 3000 : hold ? 10000 : 0;
            if (calibTimer) { clearInterval(calibTimer); calibTimer = null; }
            if (wantInterval) calibTimer = setInterval(pollCalibration, wantInterval);
        } catch (e) {
            console.warn('Calibration status:', e);
        }
    }

    calibAuto.addEventListener('change', async () => {
        try {
            renderCalibration(await calibRequest({ action: 'auto', enabled: calibAuto.checked }));
            pollCalibration();
        } catch (e) {
            calibAuto.checked = !calibAuto.checked;
            bpsToast(e.message);
        }
    });

    // Switching floors should switch the displayed matrix too.
    mapSelector.addEventListener('change', () => {
        const result = selectedFloorResult(calibLastResults);
        if (result) renderCalibrationResult(result);
        else calibResults.innerHTML = '';
    });

    calibStart.addEventListener('click', async () => {
        if (!mapname.value) {
            bpsToast('Select a floor first.');
            return;
        }
        try {
            const started = await calibRequest({
                action: 'start',
                floor: mapname.value,
                duration: Number(calibDuration.value),
            });
            // Cleared only once the start is accepted: a refused start (not an
            // administrator) must leave the last report on screen.
            calibResults.innerHTML = '';
            renderCalibration(started);
            if (!calibTimer) calibTimer = setInterval(pollCalibration, 3000);
        } catch (e) {
            bpsToast(e.message);
        }
    });

    calibCancel.addEventListener('click', async () => {
        try {
            renderCalibration(await calibRequest({ action: 'cancel' }));
        } catch (e) {
            bpsToast(e.message);
        }
    });

    calibApply.addEventListener('click', async () => {
        // Applying reloads bpsdata.txt from disk (below), which would silently
        // discard any unsaved layout edit (moved receiver, height, zone colour)
        // while the sidebar kept showing it — the badge and Save button would
        // lie. Block instead of losing work; heights in particular route users
        // here ("recalibrate after changing it").
        if (savebuttondiv.contains(saveButton)) {
            bpsToast("Save Floor Plan first — applying reloads the floor data and would discard your unsaved edits.");
            return;
        }
        try {
            const data = await calibRequest({ action: 'apply', floor: mapname.value });
            bpsToast(`Corrections applied to ${data.applied} receiver(s).`);
            // The backend edited bpsdata.txt; reload so a later panel save
            // does not overwrite the corrections with stale data.
            await fetchBPSData();
            renderCalibration(data);
        } catch (e) {
            bpsToast(e.message);
        }
    });

    calibReset.addEventListener('click', async () => {
        if (!mapname.value) {
            bpsToast('Select a floor first.');
            return;
        }
        // Same reload-from-disk hazard as Apply: don't discard unsaved edits.
        if (savebuttondiv.contains(saveButton)) {
            bpsToast("Save Floor Plan first — resetting reloads the floor data and would discard your unsaved edits.");
            return;
        }
        const warning = calibAuto.checked
            ? `Remove calibration corrections from floor "${mapname.value}"? Auto calibration is on and will learn and re-apply them again.`
            : `Remove calibration corrections from floor "${mapname.value}"?`;
        if (!(await bpsConfirm(warning, { confirmText: "Remove", danger: true }))) return;
        try {
            const data = await calibRequest({ action: 'reset', floor: mapname.value });
            bpsToast(data.reset
                ? `Corrections removed from ${data.reset} receiver(s).`
                : 'No corrections to remove: none are in use on this floor.');
            await fetchBPSData();
            renderCalibration(data);
        } catch (e) {
            bpsToast(e.message);
        }
    });

    pollCalibration();

    // =================================================================
    // Robot survey
    // =================================================================
    // The backend (survey.py) does all of it: lines the robot's map up with a
    // floor, plans spots, drives the robot through them under its own
    // calibration hold, and scores every stop. This tab only POSTs actions to
    // /api/bps/survey and polls GET /api/bps/survey, and draws that status on
    // the Map section's canvas (the tab shows that section; see the CSS).

    // `var`, not let/const, for the same reason as historyReady: drawElements,
    // the map's mouse handlers and renderCalibration all reach into this block
    // and can run before it has initialised. A var is hoisted as undefined, so
    // every entry point checks it first and simply no-ops until the end of
    // this block sets it, where a const read would throw on the dead zone.
    var surveyReady = false;
    const surveyPanel = document.getElementById('surveyPanel');
    const surveyNotice = document.getElementById('surveyNotice');
    const surveyVacuumSel = document.getElementById('surveyVacuum');
    const surveyMapSel = document.getElementById('surveyMap');
    const surveyTrackerSel = document.getElementById('surveyTracker');
    const surveyFloorField = document.getElementById('surveyFloorField');
    const surveyFloorSel = document.getElementById('surveyFloor');
    const surveyTagWarn = document.getElementById('surveyTagWarn');
    const surveyRobotInfo = document.getElementById('surveyRobotInfo');
    const surveyRegisterBtn = document.getElementById('surveyRegister');
    const surveyPinModeBtn = document.getElementById('surveyPinMode');
    const surveyFixScale = document.getElementById('surveyFixScale');
    const surveyRotationIn = document.getElementById('surveyRotation');
    const surveyScaleIn = document.getElementById('surveyScale');
    const surveyRegStatus = document.getElementById('surveyRegStatus');
    const surveyRegProblems = document.getElementById('surveyRegProblems');
    const surveyRegTable = document.getElementById('surveyRegTable');
    const surveyPins = document.getElementById('surveyPins');
    const surveySpacing = document.getElementById('surveySpacing');
    const surveyPerRoom = document.getElementById('surveyPerRoom');
    const surveyEdgeMargin = document.getElementById('surveyEdgeMargin');
    const surveyNewSpots = document.getElementById('surveyNewSpots');
    const surveyPlanBtn = document.getElementById('surveyPlan');
    const surveyPlanStatus = document.getElementById('surveyPlanStatus');
    const surveyPlanSkipped = document.getElementById('surveyPlanSkipped');
    const surveyOffPlaces = document.getElementById('surveyOffPlaces');
    const surveyOffPlacesText = document.getElementById('surveyOffPlacesText');
    const surveyForgetPlaces = document.getElementById('surveyForgetPlaces');
    const surveyDwell = document.getElementById('surveyDwell');
    const surveyMaxSpots = document.getElementById('surveyMaxSpots');
    const surveyRevisit = document.getElementById('surveyRevisit');
    const surveyAllowNight = document.getElementById('surveyAllowNight');
    const surveyIgnoreDock = document.getElementById('surveyIgnoreDock');
    const surveyCheckBtn = document.getElementById('surveyCheck');
    const surveyStartBtn = document.getElementById('surveyStart');
    const surveyStopBtn = document.getElementById('surveyStop');
    const surveyCheckResult = document.getElementById('surveyCheckResult');
    const surveyRunBox = document.getElementById('surveyRun');
    const surveyInterrupted = document.getElementById('surveyInterrupted');
    const surveyInterruptedText = document.getElementById('surveyInterruptedText');
    const surveyHomeBtn = document.getElementById('surveyHome');
    const surveyDismissBtn = document.getElementById('surveyDismiss');
    const surveyRunPicker = document.getElementById('surveyRunPicker');
    const surveyDownloadBtn = document.getElementById('surveyDownload');
    const surveyDeleteBtn = document.getElementById('surveyDeleteRun');
    const surveyResultSummary = document.getElementById('surveyResultSummary');
    const surveyResultStops = document.getElementById('surveyResultStops');
    const surveyResultReceivers = document.getElementById('surveyResultReceivers');
    const surveyCalibOn = document.getElementById('surveyCalibOn');
    const surveyCalibStatus = document.getElementById('surveyCalibStatus');
    const surveyCalibDetail = document.getElementById('surveyCalibDetail');
    const surveyCalibCheckBtn = document.getElementById('surveyCalibCheck');
    const surveyCalibUndoBtn = document.getElementById('surveyCalibUndo');
    const surveySchedOn = document.getElementById('surveySchedOn');
    const surveySchedIgnoreDock = document.getElementById('surveySchedIgnoreDock');
    const surveySchedDays = document.getElementById('surveySchedDays');
    const surveySchedStart = document.getElementById('surveySchedStart');
    const surveySchedEnd = document.getElementById('surveySchedEnd');
    const surveySchedStatus = document.getElementById('surveySchedStatus');

    // Mirrors survey_core's SURVEY_DWELL_S, only for the time estimate: the
    // backend applies its own default when the field is left empty.
    const SURVEY_DEFAULT_DWELL_S = 90;
    // Time per spot on top of the listening, for the estimate: driving there,
    // settling, the position reads on each side (design: N*(dwell+90)/60).
    const SURVEY_TRAVEL_S = 90;
    // Error that paints a spot fully red on the map; 0 m is green. Same hue
    // ramp as the calibration matrix (240 - (p+1)*120), p from 0 to 1 here.
    const SURVEY_ERROR_RED_M = 2;

    let surveyStatus = null;       // last status from GET or any POST
    let surveySchedChain = Promise.resolve();   // the schedule card's sends, in turn
    let surveySchedOut = [];           // its sends still out, oldest first: [{fields}]
    let surveySchedPending = null;     // what those set, shown over the server's until they answer
    let surveyError = "";          // why the last poll failed (shown in the notice)
    let surveySeq = 0;             // bumped per poll AND per applied POST: drops stale polls
    let surveyTimer = null;
    let surveyBusy = "";           // the action in flight ("" = none); never "stop"
    let surveyStopping = false;    // a Stop request is in flight (apart from surveyBusy)
    let surveyPinMode = false;     // the next map click places a pin
    let surveyMaxTouched = false;  // "Only the first N" was edited by hand
    let surveyCheckState = null;   // last preflight answer, or a start refusal
    let surveyRegError = "";       // last Line-up failure (says which rooms found no zone)
    // The last failed fit's room match ({rooms, unmatched, aliases sent,
    // map_entity, floor}): with no registration it is all the alias table has.
    let surveyRegFail = null;
    let surveyRegSeen;             // registration.created last seen in a status
    // Rotation / Scale holds (status.fit). The two fields follow the stored
    // holds except while they are the user's: focused, a send waiting out its
    // debounce or in flight, or an entry that was refused, kept as typed
    // until the next status comes in.
    const SURVEY_FIT_DEBOUNCE_MS = 400;
    // Each field: the key of its hold in status.fit, and its step's decimals
    // (index.html: step 0.1 and 0.001).
    const surveyFitFields = new Map([
        [surveyRotationIn, { key: "rotation_deg", digits: 1 }],
        [surveyScaleIn, { key: "scale", digits: 3 }],
    ]);
    let surveyFitTimer = null;     // a debounced send of the holds is pending
    // The robot, map and floor the panel showed when a hold not sent yet was
    // typed: the send names them, not the ones a poll since may show.
    let surveyFitShownAt = null;
    const surveyFitTyping = new Set();  // fields typed in since their last commit
    let surveyFitSending = false;  // a Line up carrying the typed holds is in flight
    let surveyFitKeep = false;     // the last send failed: keep the fields as typed
    // What a field read when the user last committed it (Enter, leaving it, a
    // spinner step): {raw, badInput}. Sends carry these, or the stored hold
    // for a field with none: never the text of a field still being typed in.
    // A field shown from the status again has none.
    const surveyFitDraft = new Map();
    let surveyFitError = null;     // {el, text}: a committed entry that couldn't be sent, and why
    // The fitted values the empty fields' placeholders show (null: none).
    let surveyFitAuto = { rotation_deg: null, scale: null };
    const surveyFitLastText = new Map();  // each field's text as last seen: tells a spinner step from ""
    let surveyFloorSwitching = false;
    let surveyResultId = "";       // run shown in Results
    // How it was picked: "" follows the newest run; "idle" / "run" picked by
    // hand with no run on / during one. A pick made before a run is about the
    // older runs, so once that run ends its results come up; one made while
    // it ran stands.
    let surveyResultPick = "";
    let surveyResultLoading = "";
    const surveyRunDetails = new Map();   // run id -> GET ?run=id (a 2xx, or a 404's error)
    // A load that failed for a passing reason (auth backoff, offline, a 401
    // or 5xx): its message, and when it may be tried again. Never cached as
    // the run's result, and never retried straight from its own failure.
    const surveyRunErrors = new Map();    // run id -> message
    const surveyRunRetryAt = new Map();   // run id -> Date.now() it may retry at
    const SURVEY_RUN_RETRY_MS = 5000;
    const surveyRendered = {};             // section -> key it was last rendered for

    function surveyTabShown() {
        return document.body.dataset.tab === "survey";
    }
    function surveyRunActive(st = surveyStatus) {
        return !!st && (st.state === "running" || st.state === "stopping");
    }
    function surveyNum(v) {
        return typeof v === "number" && Number.isFinite(v);
    }
    function surveyPt(p) {
        return Array.isArray(p) && p.length >= 2 && surveyNum(p[0]) && surveyNum(p[1]);
    }
    // Metres in the grid's unit, like the receiver-distance pills.
    function surveyMetres(m, digits = 1) {
        if (!surveyNum(m)) return "–";
        return gridUnit === "ft" ? `${(m * 3.28084).toFixed(digits)} ft` : `${m.toFixed(digits)} m`;
    }
    // Times arrive as epoch seconds (HA's clock, like BPS's fix "updated");
    // ISO strings and epoch milliseconds are read too.
    function surveyWhen(t) {
        if (surveyNum(t)) return new Date(t < 1e12 ? t * 1000 : t);
        if (typeof t === "string" && t) {
            const d = new Date(t);
            return isNaN(d.getTime()) ? null : d;
        }
        return null;
    }
    // timeZone (an IANA name, Home Assistant's): shown in that zone, not the browser's.
    function surveyFmtTime(t, withDate = false, timeZone = null) {
        const d = surveyWhen(t);
        if (!d) return "–";
        const opts = withDate
            ? { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }
            : { hour: "2-digit", minute: "2-digit", second: "2-digit" };
        if (timeZone) {
            try {
                return d.toLocaleString([], Object.assign({ timeZone }, opts));
            } catch (e) { /* a zone this browser doesn't know: its own */ }
        }
        return withDate ? d.toLocaleString([], opts) : d.toLocaleTimeString([], opts);
    }
    function surveyAgo(t) {
        const d = surveyWhen(t);
        if (!d) return "";
        const s = Math.max(0, Math.round((Date.now() - d.getTime()) / 1000));
        return s < 90 ? `${s} s ago` : `${Math.round(s / 60)} min ago`;
    }
    // bpsFetch answers a synthetic 503 while it backs off after an auth
    // failure: no data this cycle, not an answer from the backend.
    function surveyAuthStall(res) {
        return res.status === 503 && String(res.statusText || "").startsWith("BPS auth");
    }

    // Robot millimetres -> floor-plan pixels, exactly as survey_core's
    // apply_registration: px = a*z + b, z the robot point as a complex number
    // with y mirrored when `flip` (robot maps are y-up, floor plans y-down).
    function surveyMmToPx(reg, mm) {
        if (!reg || !surveyPt(reg.a) || !surveyPt(reg.b) || !surveyPt(mm)) return null;
        const zx = mm[0], zy = reg.flip ? -mm[1] : mm[1];
        const x = reg.a[0] * zx - reg.a[1] * zy + reg.b[0];
        const y = reg.a[0] * zy + reg.a[1] * zx + reg.b[1];
        return Number.isFinite(x) && Number.isFinite(y) ? [x, y] : null;
    }

    // The floor the survey draws on: the registration's (spots, rooms and
    // stops are all in that floor's pixels), else a running run's, else the
    // settings' (a floor picked since the last run), else the last run's.
    function surveyFloorName(st = surveyStatus) {
        if (!st) return "";
        if (st.registration && st.registration.floor) return st.registration.floor;
        const runFloor = (st.run && st.run.floor) || "";
        if (runFloor && surveyRunActive(st)) return runFloor;
        return (st.settings && st.settings.floor) || runFloor;
    }

    // The run's results belong on the map only on its own floor, and only
    // over its own plan: a later plan reuses the labels (`<zone>-N`) for
    // spots that weren't measured. A plan made before the run started is the
    // one it drove (a new plan can't be made while a run is on).
    function surveyRunShown(st, floorName) {
        const run = st && st.run;
        if (!run || !run.floor || !sameFloorName(run.floor, floorName)) return false;
        if (surveyRunActive(st)) return true;
        const plan = st.plan;
        if (!plan) return false;
        return !surveyNum(plan.created) || !surveyNum(run.started) || plan.created <= run.started;
    }

    function surveyIntInput(el, min, max) {
        const raw = String(el.value || "").trim();
        if (raw === "") return { value: null, bad: false };
        const v = Number(raw);
        if (!Number.isFinite(v) || v < min || v > max) return { value: null, bad: true };
        return { value: v, bad: false };
    }
    function surveyMaxSpotsValue() {
        const r = surveyIntInput(surveyMaxSpots, 1, 1000);
        return r.value ? Math.floor(r.value) : null;
    }
    // The backend takes 60-600 s (survey.py DWELL_MIN_S): the first 30 s of
    // a stop only settle, so a shorter dwell would leave nothing to score.
    const SURVEY_MIN_DWELL_S = 60;
    function surveyDwellValue() {
        const r = surveyIntInput(surveyDwell, SURVEY_MIN_DWELL_S, 600);
        return r.value || SURVEY_DEFAULT_DWELL_S;
    }

    // A run's spot labels in driving order, the revisit's "-again" stop
    // included: the backend's run.targets. Null when the status has none.
    function surveyRunLabels(run) {
        if (!run || !Array.isArray(run.targets)) return null;
        return run.targets.map(t => (t && typeof t === "object" ? t.label : t))
            .filter(l => typeof l === "string" && l);
    }

    // The plan's spots with what the panel needs to draw and count them:
    // enabled ones are numbered in driving order (the order the robot takes
    // them). While a run is on, the spots in it are the run's own (another
    // browser, or a reload, has no idea what "first N" it was started with);
    // otherwise the "Only the first N" field previews the next run.
    function surveyTargets(st = surveyStatus) {
        const plan = st && st.plan;
        if (!plan || !Array.isArray(plan.targets)) return [];
        const off = new Set(Array.isArray(plan.disabled) ? plan.disabled : []);
        const run = surveyRunActive(st) ? st.run : null;
        const labels = surveyRunLabels(run);
        const inRunSet = labels ? new Set(labels.map(l => l.replace(/-again$/, ""))) : null;
        let max;
        if (run && !labels) {
            // An older backend: the first run.total enabled spots, less the
            // revisit's stop once one shows it was on.
            const again = [run.label].concat((run.stops || []).map(s => s && s.label))
                .some(l => typeof l === "string" && /-again$/.test(l));
            max = surveyNum(run.total) ? Math.max(0, run.total - (again ? 1 : 0)) : null;
        } else if (!run) {
            max = surveyMaxSpotsValue();
        }
        let n = 0;
        return plan.targets.filter(t => t && surveyPt(t.px)).map(t => {
            const enabled = !off.has(t.label);
            const order = enabled ? ++n : null;
            const inRun = inRunSet ? enabled && inRunSet.has(t.label) : enabled && (max == null || order <= max);
            return { t, enabled, order, inRun };
        });
    }

    // A run's stop for a spot: same label, or the revisit's "-again" copy.
    function surveyStopFor(run, label) {
        const stops = (run && Array.isArray(run.stops)) ? run.stops : [];
        return stops.find(s => s && s.label === label) || null;
    }
    function surveyErrorHue(m) {
        const p = surveyNum(m) ? Math.max(0, Math.min(1, m / SURVEY_ERROR_RED_M)) : 1;
        return 240 - (p + 1) * 120;
    }
    // A scored stop's colour: hue by error; wrong floor red; not kept grey.
    function surveyStopColor(s, light) {
        if (s.valid === false) return "#8a8a8a";
        if (s.floor_ok === false) return "#c62828";
        if (!surveyNum(s.error_m)) return "#8a8a8a";
        return `hsl(${surveyErrorHue(s.error_m)}, 80%, ${light ? 42 : 32}%)`;
    }

    // ---- map overlay ------------------------------------------------------
    // Small text with a white halo at constant on-screen size.
    function surveyText(text, x, y, color, px = 14) {
        const z = view.zoom || 1;
        ctx.font = `600 ${px / z}px system-ui, sans-serif`;
        ctx.lineJoin = "round";
        ctx.lineWidth = 4 / z;
        ctx.strokeStyle = "rgba(255, 255, 255, 0.9)";
        ctx.strokeText(text, x, y);
        ctx.fillStyle = color;
        ctx.fillText(text, x, y);
    }

    // Called at the end of drawElements, so it is on every repaint (floor
    // switches included). Draws in world pixels with fixed colours (the map
    // wrap stays white in both themes); every size is divided by the zoom so
    // marks keep their on-screen size. Only on the registration's floor, and
    // only while the survey tab is shown or a run is on.
    function drawSurveyOverlay() {
        if (!surveyReady || !surveyStatus) return;
        const st = surveyStatus;
        const onTab = surveyTabShown();
        const active = surveyRunActive(st);
        if (!onTab && !active) return;
        const floorName = surveyFloorName(st);
        if (!floorName || !sameFloorName(floorName, SelMapName)) return;
        const z = view.zoom || 1;
        const reg = st.registration;
        const run = st.run;
        // Its stops and the spot colours from them: on its floor and plan only.
        const shownRun = surveyRunShown(st, floorName) ? run : null;
        ctx.save();
        ctx.textAlign = "start";
        ctx.textBaseline = "alphabetic";

        // Robot room boxes (set-up only: during a run on the Map tab they'd
        // just be clutter). Dashed; amber when the room found no zone.
        if (onTab && reg && Array.isArray(reg.rooms_px)) {
            reg.rooms_px.forEach(room => {
                const poly = (room && Array.isArray(room.poly) ? room.poly : []).filter(surveyPt);
                if (poly.length < 3) return;
                ctx.beginPath();
                poly.forEach((p, i) => (i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])));
                ctx.closePath();
                ctx.setLineDash([10 / z, 7 / z]);
                ctx.lineWidth = 2 / z;
                ctx.strokeStyle = room.matched ? "#5f6b7a" : "#c77700";
                ctx.stroke();
                ctx.setLineDash([]);
                const minX = Math.min(...poly.map(p => p[0]));
                const minY = Math.min(...poly.map(p => p[1]));
                const name = String(room.name || "");
                surveyText(room.matched ? name : `${name} (no zone)`, minX + 6 / z, minY + 18 / z,
                    room.matched ? "#3d4752" : "#a35f00", 13);
            });
        }
        // Pins: where the robot stood when each was placed.
        if (onTab && Array.isArray(st.pins)) {
            st.pins.forEach((pin, i) => {
                if (!pin || !surveyPt(pin.px)) return;
                const [x, y] = pin.px;
                const s = 9 / z;
                ctx.beginPath();
                ctx.moveTo(x, y - s); ctx.lineTo(x + s, y); ctx.lineTo(x, y + s); ctx.lineTo(x - s, y);
                ctx.closePath();
                ctx.fillStyle = "#1f4e9e";
                ctx.fill();
                ctx.lineWidth = 2 / z;
                ctx.strokeStyle = "#ffffff";
                ctx.stroke();
                surveyText(`pin ${i + 1}`, x + s + 4 / z, y + 5 / z, "#1f4e9e", 13);
            });
        }

        // Earlier runs' stops the plan kept away from: small grey dots under
        // the plan, while setting up (a run draws its own stops).
        const earlier = (onTab && !active && st.plan && Array.isArray(st.plan.earlier_px))
            ? st.plan.earlier_px.filter(surveyPt) : [];
        earlier.forEach(([x, y]) => {
            ctx.beginPath();
            ctx.arc(x, y, 5 / z, 0, Math.PI * 2);
            ctx.fillStyle = "rgba(120, 120, 120, 0.75)";
            ctx.fill();
            ctx.lineWidth = 1.5 / z;
            ctx.strokeStyle = "#ffffff";
            ctx.stroke();
        });
        // The places switched off, which every plan keeps a metre clear of:
        // red crosses under the plan, while setting up (an admin's click
        // forgets one).
        ((onTab && !active) ? surveyOffPlacesPx(st) : []).forEach(([x, y]) => {
            const s = 6 / z;
            ctx.beginPath();
            ctx.moveTo(x - s, y - s); ctx.lineTo(x + s, y + s);
            ctx.moveTo(x + s, y - s); ctx.lineTo(x - s, y + s);
            ctx.lineCap = "round";
            ctx.lineWidth = 4.5 / z;
            ctx.strokeStyle = "#ffffff";
            ctx.stroke();
            ctx.lineWidth = 2.5 / z;
            ctx.strokeStyle = "#c92a2a";
            ctx.stroke();
            ctx.lineCap = "butt";
        });

        // The plan: the tour from the dock (plan_svg's colours), then the
        // spots on top, numbered in driving order.
        const spots = surveyTargets(st);
        const r = 16 / z;
        if (spots.length) {
            // The status carries the dock already placed (dock_px); the local
            // fit is only the fallback for a status without it.
            const dockPx = surveyPt(st.plan.dock_px) ? st.plan.dock_px
                : (st.plan.dock_mm ? surveyMmToPx(reg, st.plan.dock_mm) : null);
            // A running run's tour in its own order (the revisit's leg back to
            // spot 1 included); otherwise the next run's spots in plan order.
            const runLabels = active ? surveyRunLabels(run) : null;
            const pxOf = new Map(spots.map(s => [s.t.label, s.t.px]));
            const legs = runLabels
                ? runLabels.map(l => pxOf.get(l.replace(/-again$/, ""))).filter(Boolean)
                : spots.filter(s => s.inRun).map(s => s.t.px);
            const route = (dockPx ? [dockPx] : []).concat(legs);
            if (route.length > 1) {
                ctx.beginPath();
                route.forEach((p, i) => (i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])));
                ctx.setLineDash([12 / z, 8 / z]);
                ctx.lineWidth = 3 / z;
                ctx.strokeStyle = "#d9822b";
                ctx.stroke();
                ctx.setLineDash([]);
            }
            if (dockPx) {
                const d = 9 / z;
                ctx.fillStyle = "#2b8a3e";
                ctx.fillRect(dockPx[0] - d, dockPx[1] - d, 2 * d, 2 * d);
                surveyText("dock", dockPx[0] + d + 4 / z, dockPx[1] + 5 / z, "#2b8a3e", 13);
            }
            const current = active && run ? String(run.label || "").replace(/-again$/, "") : "";
            spots.forEach(s => {
                const [x, y] = s.t.px;
                const stop = surveyStopFor(shownRun, s.t.label);
                let fill = "#d9822b", stroke = "#ffffff", text = "#ffffff", alpha = 1;
                if (stop) {
                    fill = surveyStopColor(stop, true);
                } else if (!s.enabled) {
                    fill = "#bdbdbd"; text = "#555555"; alpha = 0.7;
                } else if (!s.inRun) {
                    fill = "#ffffff"; stroke = "#d9822b"; text = "#b5651d";
                }
                ctx.save();
                ctx.globalAlpha = alpha;
                if (s.t.label === current) {
                    // The spot the robot is on its way to, or listening at.
                    ctx.beginPath();
                    ctx.arc(x, y, r + 6 / z, 0, Math.PI * 2);
                    ctx.lineWidth = 4 / z;
                    ctx.strokeStyle = "#111111";
                    ctx.stroke();
                }
                ctx.beginPath();
                ctx.arc(x, y, r, 0, Math.PI * 2);
                ctx.fillStyle = fill;
                ctx.fill();
                ctx.lineWidth = 2.5 / z;
                ctx.strokeStyle = stroke;
                ctx.stroke();
                ctx.font = `700 ${15 / z}px system-ui, sans-serif`;
                ctx.textAlign = "center";
                ctx.textBaseline = "middle";
                ctx.fillStyle = text;
                ctx.fillText(s.enabled ? String(s.order) : "–", x, y + 1 / z);
                ctx.restore();
            });
        }

        // Each scored stop: where the robot really stood (truth) and an arrow
        // to where BPS put the tag (median fix), labelled with the error.
        const stops = (shownRun && Array.isArray(shownRun.stops)) ? shownRun.stops : [];
        stops.forEach(s => {
            if (!s || !surveyPt(s.truth_px)) return;
            const [tx, ty] = s.truth_px;
            const col = surveyStopColor(s, false);
            if (surveyPt(s.fix_px)) {
                const [fx, fy] = s.fix_px;
                const len = Math.hypot(fx - tx, fy - ty);
                ctx.beginPath();
                ctx.moveTo(tx, ty);
                ctx.lineTo(fx, fy);
                ctx.lineWidth = 3 / z;
                ctx.strokeStyle = col;
                ctx.stroke();
                if (len > 1e-6) {
                    const ux = (fx - tx) / len, uy = (fy - ty) / len;
                    const h = Math.min(14 / z, len * 0.6);
                    ctx.beginPath();
                    ctx.moveTo(fx, fy);
                    ctx.lineTo(fx - ux * h - uy * h * 0.5, fy - uy * h + ux * h * 0.5);
                    ctx.lineTo(fx - ux * h + uy * h * 0.5, fy - uy * h - ux * h * 0.5);
                    ctx.closePath();
                    ctx.fillStyle = col;
                    ctx.fill();
                }
            }
            ctx.beginPath();
            ctx.arc(tx, ty, 5 / z, 0, Math.PI * 2);
            ctx.fillStyle = "#ffffff";
            ctx.fill();
            ctx.lineWidth = 2.5 / z;
            ctx.strokeStyle = col;
            ctx.stroke();
            const label = s.valid === false ? "not kept"
                : s.floor_ok === false ? "wrong floor"
                : surveyNum(s.error_m) ? surveyMetres(s.error_m) : null;
            if (label) {
                const mx = surveyPt(s.fix_px) ? (tx + s.fix_px[0]) / 2 : tx;
                const my = surveyPt(s.fix_px) ? (ty + s.fix_px[1]) / 2 : ty - 26 / z;
                drawLabelPill(label, mx, my, 0, col);
            }
        });

        // Live: the robot's last position read, and the tag's BPS fix.
        if (active && run) {
            const tag = run.tag || {};
            if (surveyPt(tag.px) && (!tag.floor || sameFloorName(tag.floor, SelMapName))) {
                const hue = trackedDevices.includes(run.tracker) ? deviceBaseHue(run.tracker) : 200;
                ctx.beginPath();
                ctx.arc(tag.px[0], tag.px[1], 8 / z, 0, Math.PI * 2);
                ctx.fillStyle = `hsl(${hue}, 85%, 50%)`;
                ctx.fill();
                ctx.lineWidth = 3 / z;
                ctx.strokeStyle = "#ffffff";
                ctx.stroke();
                surveyText("tag", tag.px[0] + 11 / z, tag.px[1] - 9 / z, `hsl(${hue}, 85%, 32%)`, 13);
            }
            const robot = run.robot || {};
            if (surveyPt(robot.px)) {
                const [x, y] = robot.px;
                ctx.beginPath();
                ctx.arc(x, y, 11 / z, 0, Math.PI * 2);
                ctx.fillStyle = "#263238";
                ctx.fill();
                ctx.lineWidth = 3 / z;
                ctx.strokeStyle = "#ffffff";
                ctx.stroke();
                ctx.beginPath();
                ctx.arc(x, y, 3.5 / z, 0, Math.PI * 2);
                ctx.fillStyle = "#ffffff";
                ctx.fill();
            }
        }
        ctx.restore();
    }

    // What a map click would take: the plan spot under it ({label, plan}, the
    // plan shown now, so a poll before the button comes up can't pair the
    // label with a newer plan), or the place switched off under it ({place:
    // [x, y]}: forget it), whichever is nearer (a spot sitting on its own
    // place wins: switching it on forgets the place); null for neither.
    // Survey tab, admin, no run, nothing in flight, on the plan's floor.
    function surveyHitSpot(pos) {
        if (!surveyReady || !surveyStatus || !surveyTabShown() || !pos) return null;
        if (!surveyStatus.is_admin || surveyRunActive() || surveyBusy || surveyPinMode) return null;
        if (!sameFloorName(surveyFloorName(), SelMapName)) return null;
        const hitR = 24 / (view.zoom || 1);   // the drawn circle plus slack
        let best = null, bestD = Infinity;
        surveyTargets().forEach(s => {
            const d = Math.hypot(s.t.px[0] - pos.x, s.t.px[1] - pos.y);
            if (d <= hitR && d < bestD) { best = s; bestD = d; }
        });
        const placeR = 14 / (view.zoom || 1);
        let place = null, placeD = Infinity;
        surveyOffPlacesPx(surveyStatus).forEach(p => {
            const d = Math.hypot(p[0] - pos.x, p[1] - pos.y);
            if (d <= placeR && d < placeD) { place = p; placeD = d; }
        });
        if (place && placeD < bestD) return { place };
        if (!best) return null;
        const plan = surveyStatus.plan;
        return { label: best.t.label, plan: plan && plan.id ? plan.id : null };
    }
    function surveyPinArmed() {
        return !!surveyReady && surveyPinMode && surveyTabShown();
    }
    // A plain click on the map (mouseup): places the armed pin, or toggles
    // the spot under it. True when it was ours, so it isn't also taken as a
    // receiver/beacon click.
    function surveyMapClick(spotLabel, pos) {
        if (!surveyReady || !surveyTabShown()) return false;
        if (surveyPinMode && pos) {
            surveyPlacePin(pos);
            return true;
        }
        if (spotLabel && spotLabel.place) {
            surveyForgetPlace(spotLabel.place);
            return true;
        }
        if (spotLabel && spotLabel.label) {
            surveyToggleSpot(spotLabel.label, spotLabel.plan);
            return true;
        }
        return false;
    }

    // ---- requests -----------------------------------------------------------
    async function surveyRequest(body) {
        const res = await bpsFetch('/api/bps/survey', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            const err = new Error(data.error || (surveyAuthStall(res)
                ? "Not signed in to Home Assistant just now; try again in a moment."
                : `Survey request failed (${res.status})`));
            err.data = data;
            throw err;
        }
        return data;
    }

    // One action at a time (the buttons grey out while it runs), except Stop,
    // which must always get through: it has its own flag and never touches
    // surveyBusy, so whichever answers first can't leave the other's state
    // behind. Any answer shaped like a status replaces the shown one;
    // preflight's {ok, problems, notes} goes back to the caller. A refusal's
    // JSON body rides on the error as e.data (surveyRequest).
    // The set-up actions name the robot, map and floor the panel showed: one
    // changed since (the robot switched maps by itself) is refused, to look
    // again, rather than taken as meant for the new one.
    const SURVEY_SHOWN_ACTIONS = new Set(["settings", "register", "pin"]);
    function surveyShown(body) {
        const s = surveyStatus && surveyStatus.settings;
        if (!SURVEY_SHOWN_ACTIONS.has(body.action) || !s || "shown" in body) return body;
        return Object.assign({}, body, {
            shown: { vacuum: s.vacuum || null, map_entity: s.map_entity || null, floor: s.floor || null },
        });
    }

    async function surveyAction(body, opts = {}) {
        const stop = body.action === "stop";
        if (stop ? surveyStopping : surveyBusy) return null;
        body = surveyShown(body);
        if (stop) surveyStopping = true;
        else surveyBusy = body.action;
        renderSurvey();
        try {
            const data = await surveyRequest(body);
            if (data && typeof data === "object" && "state" in data) surveyApply(data);
            return data;
        } catch (e) {
            if (opts.onError) opts.onError(e);
            // Refused for what the panel showed (a line-up since set aside, a
            // robot or map since changed): look again now, not at the next
            // poll, so the buttons on it go grey. An onError that polls
            // anyway says so (surveyToggleSpot's).
            if (e && e.data && e.data.look_again && !opts.polls) pollSurvey();
            bpsToast(e.message);
            return null;
        } finally {
            if (stop) surveyStopping = false;
            else surveyBusy = "";
            renderSurvey();
        }
    }

    // A fresh status (poll or POST). Bumping the sequence makes any poll
    // already in flight stale, so an older answer can't overwrite this one.
    function surveyApply(st) {
        const prev = surveyStatus;
        surveySeq++;
        surveyStatus = st;
        surveyError = "";
        const wasActive = surveyRunActive(prev), isActive = surveyRunActive(st);
        // A pick already there when a run starts was made before it.
        if (!wasActive && isActive && surveyResultPick) surveyResultPick = "idle";
        if (wasActive && !isActive && surveyResultPick === "idle") surveyResultPick = "";
        // A new fit (Line up, or a pin/unpin re-fit) answers the last failure.
        const regCreated = st && st.registration ? st.registration.created : null;
        if (prev && regCreated !== null && regCreated !== surveyRegSeen) {
            surveyRegError = "";
            surveyRegFail = null;
        }
        surveyRegSeen = regCreated;
        // Rotation / Scale kept as typed after a refusal: this status answers it.
        surveyFitKeep = false;
        renderSurvey();
        surveyEnsureFloor();
        surveyRepaint();
        surveySchedule();
        // The Calibration tab greys out under the survey's hold and, with auto
        // calibration off, nothing else would poll it again: look as soon as
        // the hold comes or goes, or a run ends.
        if (prev && (!!prev.calibration_hold !== !!(st && st.calibration_hold) || (wasActive && !isActive))) {
            pollCalibration();
        }
    }

    // Same guards as the other pollers' repaints: never mid-draw/edit (it
    // would wipe the tool's overlay), never while tracking (that loop repaints
    // every tick and picks the overlay up on its own).
    function surveyRepaint() {
        if (mapReady() && !drawToolActive() && !editTarget && !pollTrackActive) redrawAll();
    }

    // Every 2 s while a run is on (wherever the panel is), every 15 s while
    // this tab is shown, otherwise not at all.
    function surveySchedule() {
        if (surveyTimer) { clearTimeout(surveyTimer); surveyTimer = null; }
        // A calibration check runs for seconds: its outcome is worth a quick look.
        const checking = !!(surveyStatus && surveyStatus.robot_calibration
                            && surveyStatus.robot_calibration.checking);
        const ms = surveyRunActive() || checking ? 2000 : surveyTabShown() ? 15000 : 0;
        if (ms) surveyTimer = setTimeout(pollSurvey, ms);
    }

    async function pollSurvey() {
        if (!surveyReady) return;
        if (surveyTimer) { clearTimeout(surveyTimer); surveyTimer = null; }
        const seq = ++surveySeq;
        try {
            const res = await bpsFetch('/api/bps/survey');
            if (seq !== surveySeq) return;          // a newer poll or a POST answered meanwhile
            if (res.ok) {
                surveyApply(await res.json());
                return;
            }
            if (!surveyAuthStall(res)) {
                const data = await res.json().catch(() => ({}));
                surveyError = data.error || (res.status === 404
                    ? "This BPS backend has no robot survey (HTTP 404). Update BPS and restart Home Assistant."
                    : `Could not load the robot survey (HTTP ${res.status}).`);
                renderSurvey();
            }
        } catch (e) {
            console.warn('Robot survey status:', e);
        } finally {
            if (seq === surveySeq) surveySchedule();
        }
    }

    // A floor image uploaded on Map & Setup and not saved yet: switching
    // floors would drop it (selectExistingMap replaces the image), so the
    // survey leaves the map alone until it is saved or another floor picked.
    // new_floor alone isn't it: it is also true before any floor is opened.
    function surveyUnsavedUpload() {
        return !!new_floor && !!(upload.files && upload.files.length);
    }
    // The floor the survey wants on the map, when the map shows another one.
    function surveyWantedFloor() {
        if (!surveyStatus) return "";
        let target = surveyFloorName();
        const floors = (surveyStatus.candidates && surveyStatus.candidates.floors) || [];
        if (!target && floors.length === 1) target = floors[0];
        return target && !sameFloorName(target, SelMapName) ? target : "";
    }

    // The survey's floor on the map: spots, rooms and stops are that floor's
    // pixels, and the floor picker is on the Map tab, hidden here.
    async function surveyEnsureFloor() {
        if (!surveyTabShown() || surveyFloorSwitching || !surveyStatus) return;
        const target = surveyWantedFloor();
        if (!target) return;
        if (surveyUnsavedUpload()) return;   // renderSurveyNotice says so
        const opt = [...mapSelector.options]
            .find(o => o.value && sameFloorName(removeExtension(o.value), target));
        if (!opt) return;   // renderSurveyNotice says so
        surveyFloorSwitching = true;
        try {
            mapSelector.value = opt.value;
            await selectExistingMap(opt.value);
        } finally {
            surveyFloorSwitching = false;
        }
        surveyRepaint();
    }

    // ---- rendering ------------------------------------------------------------
    // Fill a select, rebuilding it only when its options change: a poll every
    // 2 s rebuilding an open dropdown would snap it shut under the pointer.
    function surveySetOptions(sel, options, value, placeholder) {
        const opts = options.slice();
        if (value && !opts.some(o => o.value === value)) {
            opts.push({ value, label: `${value} (not found)` });
        }
        const key = JSON.stringify([placeholder || "", opts]);
        if (sel.dataset.key !== key) {
            sel.innerHTML = (placeholder ? `<option value="">${escHtml(placeholder)}</option>` : "")
                + opts.map(o => `<option value="${escHtml(o.value)}">${escHtml(o.label)}</option>`).join("");
            sel.dataset.key = key;
        }
        sel.value = value || "";
    }

    function surveyVacuum(st, id) {
        const list = (st && st.candidates && st.candidates.vacuums) || [];
        return list.find(v => v && v.entity_id === id) || null;
    }

    function renderSurveyNotice() {
        const st = surveyStatus;
        const parts = [];
        if (surveyError) parts.push(surveyError);
        else if (!st) parts.push("Loading the robot survey…");
        if (st && !st.is_admin) {
            parts.push("You can watch a survey, stop it and send the robot home. Setting one up and "
                + "starting it needs an administrator.");
        }
        const target = surveyFloorName(st);
        if (st && target && mapSelector.options.length
            && ![...mapSelector.options].some(o => o.value && sameFloorName(removeExtension(o.value), target))) {
            parts.push(`Floor "${target}" has no floor plan image in BPS, so nothing can be drawn on it.`);
        }
        const wanted = st ? surveyWantedFloor() : "";
        if (wanted && surveyUnsavedUpload()) {
            parts.push(`The map shows the floor image you uploaded ("${SelMapName}"), which isn't saved yet. `
                + `Save it on Map & Setup, or pick floor "${wanted}" there, to see the survey on the map.`);
        }
        // Backend errors may come without a full stop; the parts are sentences.
        surveyNotice.textContent = parts.map(t => (/[.!?…]$/.test(t) ? t : t + ".")).join(" ");
    }

    function renderSurveyRobot(st, lock) {
        const s = st.settings || {};
        const cands = st.candidates || {};
        const vacuums = Array.isArray(cands.vacuums) ? cands.vacuums : [];
        surveySetOptions(surveyVacuumSel,
            vacuums.map(v => ({ value: v.entity_id, label: v.name || v.entity_id })),
            s.vacuum, "-- choose the robot --");
        const vac = surveyVacuum(st, s.vacuum);
        const maps = (vac && Array.isArray(vac.maps)) ? vac.maps : [];
        surveySetOptions(surveyMapSel,
            maps.map(m => ({ value: m.entity_id, label: (m.name || m.entity_id) + (m.selected ? " (current)" : "") })),
            s.map_entity, maps.length ? "-- choose its map --" : "-- no maps --");
        const trackers = Array.isArray(cands.trackers) ? cands.trackers : [];
        surveySetOptions(surveyTrackerSel,
            trackers.map(t => ({
                value: t.ent,
                label: `${t.ent} · ${surveyNum(t.height) ? `height ${t.height} m` : "height not set"}`,
            })),
            s.tracker, "-- choose the tag --");
        const floors = Array.isArray(cands.floors) ? cands.floors : [];
        surveySetOptions(surveyFloorSel, floors.map(f => ({ value: f, label: f })), s.floor,
            floors.length > 1 ? "-- choose the floor --" : "");
        // One floor needs no picker, unless the saved one is gone (renamed in
        // Map & Setup): the backend keeps it, so the picker must show to fix it.
        surveyFloorField.style.display = floors.length > 1 || (s.floor && !floors.includes(s.floor)) ? "" : "none";
        [surveyVacuumSel, surveyMapSel, surveyTrackerSel, surveyFloorSel].forEach(el => { el.disabled = lock; });

        // A tag carried at 1 m (BPS's default) on a robot 10 cm off the floor
        // reads every receiver's vertical leg wrong.
        const tag = trackers.find(t => t.ent === s.tracker);
        if (tag && (!surveyNum(tag.height) || tag.height > 0.3)) {
            surveyTagWarn.textContent = `This tag's height is ${surveyNum(tag.height) ? `${tag.height} m` : "not set (BPS then uses 1.0 m)"}. `
                + "Set this tag's height to about 0.1 m in Map & Setup → Tracker height.";
            surveyTagWarn.style.display = "";
        } else {
            surveyTagWarn.style.display = "none";
        }

        let info = "";
        if (!vacuums.length) {
            info = "No robot vacuum that can drive to a point was found. The survey needs a Roborock on "
                + "Home Assistant's own Roborock integration.";
        } else if (vac) {
            const robot = (st.run && surveyRunActive(st) && st.run.robot) || {};
            const status = robot.status || vac.status;
            // A candidate's battery may be the sensor's state string.
            const battery = surveyNum(robot.battery) ? robot.battery
                : (vac.battery === null || vac.battery === undefined || vac.battery === "") ? NaN : Number(vac.battery);
            info = `Robot: ${status || "unknown"}` + (Number.isFinite(battery) ? ` · battery ${Math.round(battery)}%` : "");
        }
        surveyRobotInfo.textContent = info;
    }

    function surveyFloorZones(floorName) {
        const floor = (finalcords.floor || []).find(f => sameFloorName(f.name, floorName));
        return ((floor && floor.zones) || [])
            .filter(z => z && !z.no_go && z.entity_id)
            .map(z => String(z.entity_id))
            .sort((a, b) => a.localeCompare(b));
    }

    // The last failed fit, while it still speaks for the chosen map and floor.
    function surveyRegFailFor(st = surveyStatus) {
        const f = surveyRegFail;
        const s = (st && st.settings) || {};
        if (!f || (s.map_entity || "") !== f.map_entity || !sameFloorName(s.floor || "", f.floor)) return null;
        return f;
    }
    // The aliases in force: a failed Line up's (the backend saved them,
    // though the status shown may predate that), else the status's.
    function surveyAliases(st = surveyStatus) {
        const f = surveyRegFailFor(st);
        const a = f ? f.aliases : (st && st.aliases);
        return Object.assign({}, a && typeof a === "object" ? a : {});
    }

    // The Rotation / Scale holds the backend keeps: {rotation_deg, scale},
    // each a number (held there) or null (fitted from the rooms and pins).
    function surveyFitStored(st = surveyStatus) {
        const f = (st && st.fit && typeof st.fit === "object") ? st.fit : {};
        return {
            rotation_deg: surveyNum(f.rotation_deg) ? f.rotation_deg : null,
            scale: surveyNum(f.scale) ? f.scale : null,
        };
    }
    // The holds to send: each field's committed entry (an empty one is null),
    // or its stored hold when it has none: {rotation_deg, scale}; or {bad:
    // why, el} when a committed entry can't be sent. A number field reads ""
    // for text it can't parse too, so badInput tells that from a cleared field.
    function surveyFitTyped() {
        const stored = surveyFitStored();
        const read = (el, label, min, max) => {
            const draft = surveyFitDraft.get(el);
            if (!draft) return { value: stored[surveyFitFields.get(el).key] };
            const raw = draft.raw;
            if (raw === "") {
                return draft.badInput ? { bad: `${label} must be a number.`, el } : { value: null };
            }
            const v = Number(raw);
            if (!Number.isFinite(v)) return { bad: `${label} must be a number.`, el };
            if (min !== undefined && (v < min || v > max)) return { bad: `${label} must be between ${min} and ${max}.`, el };
            return { value: v };
        };
        const rot = read(surveyRotationIn, "Rotation");
        const scale = read(surveyScaleIn, "Scale", 0.5, 2);
        const bad = rot.bad ? rot : scale.bad ? scale : null;
        if (bad) return { bad: bad.bad, el: bad.el };
        return { rotation_deg: rot.value, scale: scale.value };
    }
    // The user is done with a field's entry (Enter, leaving it, a step): the
    // next send carries it.
    function surveyFitCommit(el) {
        surveyFitDraft.set(el, {
            raw: String(el.value || "").trim(),
            badInput: !!(el.validity && el.validity.badInput),
        });
        surveyFitLastText.set(el, String(el.value || ""));
        surveyFitTyping.delete(el);
    }
    // Typing starts: the hold is for the robot, map and floor shown now, not
    // the ones a poll may show by the time it's committed.
    function surveyFitTypingStarts(el) {
        if (surveyFitShownAt === null) surveyFitShownAt = surveyShown({ action: "register" }).shown || null;
        surveyFitTyping.add(el);
    }
    // An empty field shows the fitted value as its placeholder, but the
    // browser steps it from 0 (Scale: from its minimum, 0.5): a nudge would
    // hold a value far from the fit. An arrow key first fills in the fitted
    // value (to the field's step), so the step goes from there.
    function surveyFitSeed(el) {
        const auto = surveyFitAuto[surveyFitFields.get(el).key];
        if (String(el.value || "") !== "" || (el.validity && el.validity.badInput) || auto === null) return;
        el.value = String(Number(auto.toFixed(surveyFitFields.get(el).digits)));
        surveyFitLastText.set(el, el.value);
    }
    // A step from an empty field that no key announced (the spinner, the
    // wheel) has already happened: move it to the fitted value, one step its
    // way. Up and down both land Scale on its minimum, so there the way is
    // unknown and it lands on the fitted value itself.
    function surveyFitStepped(el, event) {
        const was = surveyFitLastText.has(el) ? surveyFitLastText.get(el) : "";
        surveyFitLastText.set(el, String(el.value || ""));
        // Typed, pasted, deleted (those say how), or stepped from a value.
        if ((event && event.inputType) || was !== "" || String(el.value || "") === "") return;
        const { key, digits } = surveyFitFields.get(el);
        const auto = surveyFitAuto[key];
        if (auto === null) return;
        const v = Number(el.value);
        const min = el.min === undefined || el.min === "" ? null : Number(el.min);
        const way = min !== null && v === min ? 0 : Math.sign(v);
        el.value = String(Number((Number(auto.toFixed(digits)) + way * 10 ** -digits).toFixed(digits)));
        surveyFitLastText.set(el, el.value);
    }
    // A held value as its field shows it (no float noise), "" for none.
    function surveyFitText(v) {
        return v === null ? "" : String(Number(v.toFixed(6)));
    }
    // A signed number to read, with a real minus sign ("−2.14"); never "−0.00".
    function surveySigned(v, digits) {
        const s = v.toFixed(digits);
        return /^-[0.]+$/.test(s) ? s.slice(1) : s.replace(/^-/, "\u2212");
    }
    // The Rotation / Scale fields and the "Keep the floor's scale" toggle
    // (= Scale held at 1). Each field shows its hold, or is left empty with
    // the fitted value as its placeholder.
    function renderSurveyFit(st, lock) {
        const reg = st.registration;
        const held = surveyFitStored(st);
        // A field the user is in stays usable through a send it didn't start
        // (keys typed into a field disabled under them are lost); a run, or
        // not being an administrator, locks it all the same.
        const hard = !st.is_admin || surveyRunActive(st);
        surveyFitFields.forEach((_f, el) => { el.disabled = lock && (hard || document.activeElement !== el); });
        surveyFixScale.disabled = lock;
        // What the rooms give for a value that isn't held: this fit's own,
        // unless this fit held it (a hold just cleared): then the free fit's.
        const free = (reg && reg.fit_free && typeof reg.fit_free === "object") ? reg.fit_free : {};
        const rotAuto = reg ? (reg.rotation_set ? free.rotation_deg : reg.rotation_deg) : null;
        const scaleAuto = reg ? (reg.scale_set || reg.fixed_scale ? free.scale_ratio : reg.scale_ratio) : null;
        surveyFitAuto = { rotation_deg: surveyNum(rotAuto) ? rotAuto : null, scale: surveyNum(scaleAuto) ? scaleAuto : null };
        surveyRotationIn.placeholder = surveyNum(rotAuto) ? `auto (${surveySigned(rotAuto, 2)})` : "auto";
        surveyScaleIn.placeholder = surveyNum(scaleAuto) ? `auto (${scaleAuto.toFixed(3)})` : "auto";
        const mine = surveyFitTimer !== null || surveyFitSending || surveyFitKeep;
        if (!mine) surveyFitShowStored(held);
        // The toggle is Scale ×1: the stored hold, or the Scale entry the user has.
        const typed = String(surveyScaleIn.value || "").trim();
        surveyFixScale.checked = surveyFitDraft.has(surveyScaleIn) || document.activeElement === surveyScaleIn
            ? typed !== "" && Number(typed) === 1 : held.scale === 1;
    }

    // Nothing of the user's pending: the fields show the stored holds again
    // (but one being edited), and the pair a typed hold was typed under goes
    // with the last of it.
    function surveyFitShowStored(held) {
        surveyFitFields.forEach(({ key }, el) => {
            if (document.activeElement === el) return;   // being edited: leave it be
            el.value = surveyFitText(held[key]);
            surveyFitLastText.set(el, el.value);
            surveyFitDraft.delete(el);
            surveyFitTyping.delete(el);
            // It shows the stored hold again: a refusal of it no longer applies.
            if (surveyFitError && surveyFitError.el === el) surveyFitError = null;
        });
        surveyFitPairDone();
    }

    function renderSurveyRegistration(st, lock) {
        const reg = st.registration;
        const admin = !!st.is_admin;
        // Not lined up, and the last try found too few names in common: its
        // room list gives the alias table (reg.rooms_px needs a fit).
        const fail = reg ? null : surveyRegFailFor(st);
        const failRooms = fail && Array.isArray(fail.rooms) && fail.rooms.length ? fail.rooms : null;
        surveyRegisterBtn.disabled = lock;
        surveyPinModeBtn.disabled = lock && !surveyPinMode;
        surveyPinModeBtn.classList.toggle("is-armed", surveyPinMode);
        surveyPinModeBtn.textContent = surveyPinMode ? "Cancel the pin" : "Add a pin";
        renderSurveyFit(st, lock);

        let line;
        if (surveyBusy === "register") line = "Lining up…";
        else if (surveyBusy === "pin") line = "Reading where the robot is (this can take half a minute)…";
        else if (surveyBusy === "unpin") line = "Removing the pin and lining up again…";
        else if (!reg) {
            line = surveyRegError || "Not lined up yet. Pick the robot and its map above, then Line up.";
            if (failRooms && admin) {
                line += `${/[.!?…]$/.test(line) ? "" : "."} Pick the BPS zone for each robot room below, or add pins.`;
            }
        }
        else {
            const pairs = Array.isArray(reg.pairs) ? reg.pairs : [];
            const rooms = pairs.filter(p => p && p.room).length;
            const pins = pairs.length - rooms;
            const rotHeld = !!reg.rotation_set;
            const scaleHeld = !!(reg.scale_set || reg.fixed_scale);
            line = `${rooms} room${rooms === 1 ? "" : "s"}${pins ? ` and ${pins} pin${pins === 1 ? "" : "s"}` : ""} on floor ${reg.floor}: `
                + `rooms disagree by ${surveyMetres(reg.rms_m, 2)} (RMS)`
                + (surveyNum(reg.rotation_deg) ? ` · turned ${surveySigned(reg.rotation_deg, 2)}°${rotHeld ? " (held)" : ""}` : "")
                + (surveyNum(reg.scale_ratio) ? ` · scale ×${reg.scale_ratio.toFixed(3)}${scaleHeld ? " (held)" : ""}` : "")
                + (surveyNum(reg.px_per_m) && surveyNum(reg.floor_scale)
                    ? ` (${reg.px_per_m.toFixed(1)} px/m; the floor says ${reg.floor_scale.toFixed(1)})` : "")
                + ".";
            if (rotHeld || scaleHeld) {
                // What the rooms say on their own, to compare the held fit with.
                const free = reg.fit_free;
                line += free && surveyNum(free.rotation_deg) && surveyNum(free.scale_ratio)
                    ? ` Rooms alone: ${surveySigned(free.rotation_deg, 2)}° · ×${free.scale_ratio.toFixed(3)} · ${surveyMetres(free.rms_m, 2)}.`
                    : " The rooms alone make no fit.";
            }
            const problems = Array.isArray(reg.problems) ? reg.problems : [];
            if (!problems.some(p => /mirrored/i.test(String(p)))) {
                line += " Mirror check: the plan isn't flipped.";
            }
            if (surveyRegError) line += ` Last Line up failed: ${surveyRegError}`;
        }
        if (surveyFitError && !surveyBusy) {
            line += `${/[.!?…]$/.test(line) ? "" : "."} Not sent: ${surveyFitError.text}`;
        }
        surveyRegStatus.textContent = line;

        const problems = (reg && Array.isArray(reg.problems)) ? reg.problems : [];
        const probKey = JSON.stringify(problems);
        if (surveyRendered.regProblems !== probKey) {
            surveyRendered.regProblems = probKey;
            surveyRegProblems.innerHTML = problems.length
                ? '<div class="bps-calib-missing"><div class="bps-calib-missing-title">This line-up doesn\'t hold up</div>'
                    + `<ul class="bps-survey-list">${problems.map(p => `<li>${escHtml(p)}</li>`).join("")}</ul>`
                    + '<p>Spots planned from it could land in the wrong place, so Plan and Start stay off until it does. Check the room matches, add a pin, fix the floor\'s scale (or tick Keep the floor\'s scale), or set or clear the Rotation and Scale above.</p></div>'
                : "";
        }

        // Robot room -> BPS zone, with the fit error per room. A room with no
        // zone of its name (or one matched through an alias) gets a zone
        // picker; picking one lines up again with it as an alias.
        const aliases = surveyAliases(st);
        const zones = reg ? surveyFloorZones(reg.floor) : failRooms ? surveyFloorZones(fail.floor) : [];
        let rooms = (reg && Array.isArray(reg.rooms_px)) ? reg.rooms_px : [];
        if (failRooms) {
            const unmatched = new Set(fail.unmatched);
            rooms = failRooms.map(name => ({
                name, matched: !unmatched.has(name),
                zone: aliases[name] || zones.find(z => sameFloorName(z, name)) || name,
            }));
        }
        const pairs = (reg && Array.isArray(reg.pairs)) ? reg.pairs : [];
        const tableKey = JSON.stringify([reg && reg.created, rooms.map(r => [r.name, r.zone, r.matched]),
            pairs.map(p => [p.room, p.residual_m]), aliases, zones, lock]);
        if (surveyRendered.regTable !== tableKey) {
            surveyRendered.regTable = tableKey;
            if (!rooms.length) {
                surveyRegTable.innerHTML = "";
            } else {
                let html = '<div class="bps-debug-tablewrap"><table class="bps-debug-table"><thead><tr>'
                    + '<th>Robot room</th><th>BPS zone</th><th>Fit error</th></tr></thead><tbody>';
                rooms.forEach(room => {
                    const name = String(room.name || "");
                    const pair = pairs.find(p => p && p.room === name);
                    const aliased = Object.prototype.hasOwnProperty.call(aliases, name);
                    let zoneCell;
                    if (admin && (!room.matched || aliased)) {
                        const current = aliased ? String(aliases[name]) : "";
                        const opts = zones.includes(current) || !current ? zones : zones.concat([current]);
                        zoneCell = `<select class="bps-input" data-type="surveyalias" data-room="${escHtml(name)}"${lock ? " disabled" : ""}>`
                            + `<option value="">${room.matched ? "-- no alias --" : "-- no zone --"}</option>`
                            + opts.map(z => `<option value="${escHtml(z)}"${z === current ? " selected" : ""}>${escHtml(z)}</option>`).join("")
                            + "</select>";
                    } else {
                        zoneCell = room.matched ? escHtml(room.zone || "") : '<span class="bps-survey-bad">no zone</span>';
                    }
                    const fit = pair && surveyNum(pair.residual_m) ? surveyMetres(pair.residual_m, 2) : "–";
                    const title = pair && surveyNum(pair.loo_m) ? ` title="Left out of the fit, it lands ${surveyMetres(pair.loo_m, 2)} away"` : "";
                    html += `<tr><td>${escHtml(name)}</td><td>${zoneCell}</td><td class="bps-num"${title}>${fit}</td></tr>`;
                });
                html += "</tbody></table></div>";
                surveyRegTable.innerHTML = html;
            }
        }

        // Pins, matched to their fit rows by the backend's names (pin 1, 2…).
        const pins = Array.isArray(st.pins) ? st.pins : [];
        const pinKey = JSON.stringify([pins, pairs.filter(p => p && !p.room).map(p => [p.name, p.residual_m]), lock, admin]);
        if (surveyRendered.pins !== pinKey) {
            surveyRendered.pins = pinKey;
            surveyPins.innerHTML = pins.map((pin, i) => {
                const fitRow = pairs.find(p => p && !p.room && p.name === `pin ${i + 1}`);
                const mm = surveyPt(pin.mm) ? `${Math.round(pin.mm[0])}, ${Math.round(pin.mm[1])} mm` : "?";
                const px = surveyPt(pin.px) ? `${Math.round(pin.px[0])}, ${Math.round(pin.px[1])} px` : "?";
                const fit = fitRow && surveyNum(fitRow.residual_m) ? ` · fit error ${surveyMetres(fitRow.residual_m, 2)}` : "";
                return `<div class="bps-survey-pin"><span>Pin ${i + 1}: robot at ${mm} → map ${px}${fit}</span>`
                    + (admin ? `<button type="button" class="bps-btn bps-btn-outline" data-type="surveyunpin" data-index="${i}"${lock ? " disabled" : ""}>Remove</button>` : "")
                    + "</div>";
            }).join("");
        }
    }

    // How many of the plan's spots are new, when it was planned away from
    // earlier runs' stops (plan.earlier_px); "" for a plan without them. A
    // room whose search finished has no set of as many spots with more new
    // ones; one that ran out of budget (t.cut) may, and the line says so.
    // Counted when it was planned: once a run has kept stops from it, those
    // spots are not new any more, so with New spots ticked (wantNew) the line
    // says to plan again instead, or says nothing while the plan drives again
    // (the list holds the finished runs, never the one driving). During a run
    // the earlier stops aren't drawn.
    function surveyNewSpotsText(st, spots, wantNew) {
        const plan = st.plan;
        const earlier = Array.isArray(plan.earlier_px) ? plan.earlier_px.length : 0;
        const active = surveyRunActive(st);
        const driven = surveyNum(plan.created) && (Array.isArray(st.runs) ? st.runs : [])
            .some(r => r && surveyNum(r.started) && r.started >= plan.created && r.kept > 0);
        if (driven) return wantNew && !active ? " · a run has driven it since: press Plan spots for new ones" : "";
        // Spots a plan BPS made by itself switched off for being within a
        // metre of a place the user switched off (t.off_near): those places
        // aren't drawn, so they're said apart from the grey stops.
        const mine = spots.filter(s => s.t.off_near === true).length;
        const theirs = mine ? `${mine} left out, within a metre of places you switched off` : "";
        const rest = spots.filter(s => s.t.off_near !== true);
        if (!earlier || !rest.length) return theirs ? ` · ${theirs}` : "";
        const fresh = rest.filter(s => s.t.new !== false).length;
        const near = rest.length - fresh;
        const stops = `${earlier} earlier stop${earlier === 1 ? "" : "s"}${active ? "" : " (grey)"}`;
        // Rooms whose search ran out of budget (t.cut) while more new spots
        // could still fit there.
        const cut = new Set(rest.filter(s => s.t.cut === true).map(s => s.t.zone)).size;
        const rooms = `${cut} room${cut === 1 ? "" : "s"} whose search ran out of time (fewer spots per room searches deeper)`;
        const also = theirs ? `; ${theirs}` : "";
        if (fresh === rest.length) {
            return ` · ${mine ? `${fresh} new` : "all new"}, away from ${stops}`
                + (cut ? `; more may fit in ${rooms}` : "") + also;
        }
        return ` · ${fresh} new, ${near} within a metre of the ${stops}, where no more new ones fit`
            + (cut ? `, except maybe in ${rooms}` : "") + also;
    }

    // The places switched off on the floor in view, as the status gives them.
    function surveyOffPlacesPx(st) {
        return st && Array.isArray(st.off_places) ? st.off_places.filter(surveyPt) : [];
    }

    // How many places switched off to show Forget for: admins only.
    function surveyOffPlacesShown(st) {
        return st && st.is_admin ? surveyOffPlacesPx(st).length : 0;
    }

    async function surveyForgetPlace(px) {
        const ok = await bpsConfirm("Forget this place you switched off? Plans from now on may put a "
            + "spot here again.", { confirmText: "Forget", danger: true });
        if (ok) await surveyAction({ action: "forget_places", px });
    }

    async function surveyForgetPlacesClick() {
        const n = surveyOffPlacesShown(surveyStatus);
        if (!n) return;
        const ok = await bpsConfirm(`Forget the ${n} place${n === 1 ? "" : "s"} you switched off? `
            + "Plans from now on may put spots there again; the spots switched off in this plan stay off.",
            { confirmText: "Forget", danger: true });
        if (ok) await surveyAction({ action: "forget_places" });
    }

    // running: no crosses are drawn, and none can be clicked or forgotten.
    function surveyOffPlacesLine(n, running) {
        if (!n) return "";
        const kept = `${n} place${n === 1 ? "" : "s"} you switched off ${n === 1 ? "is" : "are"} kept out of `
            + "every plan on this floor, a metre clear";
        return running ? `${kept}.`
            : `${kept} (the crosses on the map). Click one to forget it, or forget them all to plan there again.`;
    }

    // The places switched off on this floor, which every plan keeps a metre
    // clear of until they're forgotten: their line and Forget them.
    function renderSurveyOffPlaces(st, lock) {
        const offN = surveyOffPlacesShown(st);
        surveyOffPlaces.style.display = offN ? "" : "none";
        surveyOffPlacesText.textContent = surveyOffPlacesLine(offN, surveyRunActive(st));
        surveyForgetPlaces.disabled = lock;
    }

    function renderSurveyPlan(st, lock) {
        const reg = st.registration;
        const plan = st.plan;
        [surveySpacing, surveyPerRoom, surveyEdgeMargin, surveyNewSpots].forEach(el => { el.disabled = lock || !reg; });
        // A fit that fails its own checks plans nothing (the backend refuses too).
        const unsound = !!reg && Array.isArray(reg.problems) && reg.problems.length > 0;
        surveyPlanBtn.disabled = lock || !reg || unsound;
        const spots = surveyTargets(st);
        let line;
        if (surveyBusy === "plan") line = "Reading the dock and planning…";
        else if (!reg) line = "Line up the map first.";
        else if (unsound) line = "The line-up above doesn't hold up yet: fix it to plan spots.";
        else if (!plan) line = "No plan yet.";
        else {
            const on = spots.filter(s => s.enabled).length;
            const n = spots.filter(s => s.inRun).length;
            const off = spots.length - on;
            const mins = Math.ceil(n * (surveyDwellValue() + SURVEY_TRAVEL_S) / 60);
            line = `${spots.length} spot${spots.length === 1 ? "" : "s"}`
                + (off ? ` (${off} left out)` : "")
                + (surveyNum(plan.tour_m) ? ` · tour ${surveyMetres(plan.tour_m)}` : "")
                + surveyNewSpotsText(st, spots, surveyNewSpots.checked)
                + (surveyRunActive(st)
                    ? ` · this run drives ${n}${n !== on ? ` of ${on}` : ""}.`
                    : ` · the next run drives ${n}${n !== on ? ` of ${on}` : ""}, about ${mins} min.`)
                + (st.is_admin && !surveyRunActive(st) ? " Click a spot on the map to leave it out or put it back." : "")
                + (plan.dock_mm ? "" : " The dock's position wasn't known when planning: the tour starts at the first spot.");
        }
        surveyPlanStatus.textContent = line;
        renderSurveyOffPlaces(st, lock);
        const skipped = (plan && Array.isArray(plan.skipped)) ? plan.skipped : [];
        const key = JSON.stringify(skipped);
        if (surveyRendered.skipped !== key) {
            surveyRendered.skipped = key;
            surveyPlanSkipped.innerHTML = skipped.length
                ? '<div class="bps-calib-missing"><div class="bps-calib-missing-title">Rooms without a spot</div>'
                    + `<ul class="bps-survey-list">${skipped.map(s => `<li><strong>${escHtml(s.zone)}</strong>: ${escHtml(s.why)}</li>`).join("")}</ul></div>`
                : "";
        }
    }

    function renderSurveyDrive(st, lock) {
        const active = surveyRunActive(st);
        const runs = Array.isArray(st.runs) ? st.runs : [];
        // The very first run defaults to one spot: see it work once before
        // sending the robot round the whole house.
        if (!surveyMaxTouched) surveyMaxSpots.value = runs.length ? "" : "1";
        [surveyDwell, surveyMaxSpots, surveyRevisit, surveyAllowNight, surveyIgnoreDock]
            .forEach(el => { el.disabled = lock; });
        const spots = surveyTargets(st);
        surveyCheckBtn.disabled = lock || !st.plan;
        surveyStartBtn.disabled = lock || !st.plan || !spots.some(s => s.inRun);
        surveyStartBtn.style.display = active ? "none" : "";
        surveyCheckBtn.style.display = active ? "none" : "";
        surveyStopBtn.style.display = active ? "" : "none";
        surveyStopBtn.disabled = st.state === "stopping" || surveyStopping;
        surveyStopBtn.textContent = st.state === "stopping" ? "Stopping…" : "Stop and send home";

        const chk = surveyCheckState;
        const chkKey = JSON.stringify([chk, surveyBusy === "preflight"]);
        if (surveyRendered.check !== chkKey) {
            surveyRendered.check = chkKey;
            let html = "";
            if (surveyBusy === "preflight") {
                html = '<div class="bps-calib-status">Checking…</div>';
            } else if (chk) {
                const problems = Array.isArray(chk.problems) ? chk.problems : [];
                const warnings = Array.isArray(chk.warnings) ? chk.warnings : [];
                const notes = Array.isArray(chk.notes) ? chk.notes : [];
                if (problems.length) {
                    html += '<div class="bps-calib-missing"><div class="bps-calib-missing-title">Not ready</div>'
                        + `<ul class="bps-survey-list">${problems.map(p => `<li>${escHtml(p)}</li>`).join("")}</ul></div>`;
                } else if (chk.ok) {
                    html += '<div class="bps-calib-status bps-survey-ok">Ready to go.</div>';
                }
                // Receivers BPS can't hear the tag through: no refusal (that is
                // how BPS tracks the tag today), but the run measures without them.
                if (warnings.length) {
                    html += '<div class="bps-scanner-issues"><div class="bps-issues-title">'
                        + `BPS can't hear this tag through ${warnings.length} receiver${warnings.length === 1 ? "" : "s"}</div>`
                        + `<ul class="bps-survey-list">${warnings.map(w => `<li>${escHtml(w)}</li>`).join("")}</ul></div>`;
                }
                if (notes.length) {
                    html += `<ul class="bps-survey-list bps-survey-muted">${notes.map(n => `<li>${escHtml(n)}</li>`).join("")}</ul>`;
                }
            }
            surveyCheckResult.innerHTML = html;
        }

        const run = st.run;
        let html = "";
        if (run) {
            const counts = run.counts || {};
            const tally = `Kept ${counts.kept || 0} · not kept ${counts.invalid || 0} · refused ${counts.rejected || 0}`;
            if (active) {
                const robot = run.robot || {};
                const tag = run.tag || {};
                html += `<div class="bps-survey-run-head">${st.state === "stopping" ? "Stopping: sending the robot home" : `Spot ${run.index || 0} of ${run.total || 0}`}`
                    + (run.label && st.state !== "stopping" ? ` · ${escHtml(run.label)}` : "")
                    + (run.phase ? ` · ${escHtml(run.phase)}` : "") + "</div>";
                html += `<div class="bps-survey-run-line">Robot: ${escHtml(robot.status || "unknown")}`
                    + (surveyNum(robot.battery) ? ` · battery ${Math.round(robot.battery)}%` : "")
                    + (robot.read_at ? ` · position read ${escHtml(surveyAgo(robot.read_at))}` : "") + "</div>";
                html += `<div class="bps-survey-run-line">Tag ${escHtml(run.tracker || "")}: `
                    + (tag.zone ? escHtml(tag.zone) : "no fix")
                    + (tag.floor ? ` (${escHtml(tag.floor)})` : "")
                    + (tag.updated ? ` · ${escHtml(surveyAgo(tag.updated))}` : "") + "</div>";
                html += `<div class="bps-survey-run-line">${tally}</div>`;
            } else {
                html += `<div class="bps-survey-run-head">Last run (${escHtml(surveyFmtTime(run.started, true))}) ended: ${escHtml(run.ended || "unknown")}</div>`;
                html += `<div class="bps-survey-run-line">${tally}</div>`;
            }
            if (run.changed_mid_run) {
                html += '<div class="bps-calib-missing">Calibration changed during this run: its stops were not all scored under the same corrections.</div>';
            }
            const log = Array.isArray(run.log) ? run.log.slice(-8) : [];
            if (log.length) {
                html += '<div class="bps-survey-log">' + log.map(l =>
                    `<div><span class="bps-survey-muted">${escHtml(surveyFmtTime(l && l.t))}</span>${escHtml((l && l.msg) || "")}</div>`).join("") + "</div>";
            }
        }
        // Only touch the DOM on change: the log box keeps its text selectable.
        if (surveyRendered.run !== html) {
            surveyRendered.run = html;
            surveyRunBox.innerHTML = html;
        }

        // A run cut off by a restart, an unload/reload or HA stopping: the
        // robot may still be out. BPS never sends it anything at startup on
        // its own; a person decides. `reason` says which (backend extra).
        const intr = st.interrupted;
        surveyInterrupted.style.display = intr ? "" : "none";
        if (intr) {
            const why = intr.reason ? String(intr.reason).replace(/[.\s]+$/, "") : "Home Assistant restarted";
            surveyInterruptedText.textContent = `The survey started ${surveyFmtTime(intr.started, true)}`
                + (intr.vacuum ? ` with ${intr.vacuum}` : "")
                + ` was cut off (${why}). The robot may still be out where it stopped.`;
            surveyHomeBtn.disabled = active || !!surveyBusy;
            surveyDismissBtn.style.display = st.is_admin ? "" : "none";
            surveyDismissBtn.disabled = !!surveyBusy;
        }
    }

    // Results: the run picker, then the picked run's stored summary (fetched
    // once per run; a finished run never changes).
    function surveyRunSummaryOf(detail) {
        const summ = (detail && detail.summary) || {};
        // score_stops' per-tracker summary; accept it keyed by tracker too.
        if (summ && (summ.ratios || "error_median" in summ || "stops" in summ)) return summ;
        return (detail && detail.tracker && summ[detail.tracker]) || {};
    }

    // Loads a run's details once. Only a 2xx, or a 404 (no such run: that
    // won't change), is kept as the run's result. Anything else (bpsFetch's
    // auth backoff, a network error, a 401 or a 5xx while BPS reloads) waits
    // SURVEY_RUN_RETRY_MS before the next render may try again, so a failure
    // never re-renders straight into another load: bpsFetch's backoff answers
    // without a real await, and that loop would never yield.
    async function surveyLoadRun(id) {
        if (!id || surveyRunDetails.has(id) || surveyResultLoading === id) return;
        if (Date.now() < (surveyRunRetryAt.get(id) || 0)) return;
        surveyResultLoading = id;
        let changed = false;
        const later = (msg) => {
            surveyRunRetryAt.set(id, Date.now() + SURVEY_RUN_RETRY_MS);
            if (msg && surveyRunErrors.get(id) !== msg) {
                surveyRunErrors.set(id, msg);
                changed = true;
            }
        };
        try {
            const res = await bpsFetch(`/api/bps/survey?run=${encodeURIComponent(id)}`);
            if (res.ok) {
                surveyRunDetails.set(id, await res.json());
                surveyRunErrors.delete(id);
                surveyRunRetryAt.delete(id);
                changed = true;
            } else if (surveyAuthStall(res)) {
                later("");
            } else {
                const data = await res.json().catch(() => ({}));
                const msg = data.error || `Could not load this run (HTTP ${res.status}).`;
                if (res.status === 404) {
                    surveyRunDetails.set(id, { error: msg });
                    surveyRunErrors.delete(id);
                    changed = true;
                } else {
                    later(msg);
                }
            }
        } catch (e) {
            console.warn('Robot survey run:', e);
            later("");
        } finally {
            if (surveyResultLoading === id) surveyResultLoading = "";
            if (changed && surveyStatus) renderSurveyResults(surveyStatus);
        }
    }

    function renderSurveyResults(st) {
        const runs = Array.isArray(st.runs) ? st.runs : [];
        if (!surveyResultPick || !runs.some(r => r && r.id === surveyResultId)) {
            // Not picked by hand, or the pick is gone: the newest run (a run
            // that just ended is the first; the status leaves out a running one).
            surveyResultId = runs.length ? runs[0].id : "";
            surveyResultPick = "";
        }
        surveySetOptions(surveyRunPicker, runs.map(r => ({
            value: r.id,
            label: `${surveyFmtTime(r.started, true)} · ${r.kept ?? 0}/${r.stops ?? 0} kept`
                + (surveyNum(r.error_median) ? ` · ${surveyMetres(r.error_median, 2)}` : ""),
        })), surveyResultId, runs.length ? "" : "-- no runs yet --");
        surveyRunPicker.disabled = !runs.length;
        surveyDownloadBtn.disabled = !surveyResultId;
        surveyDeleteBtn.style.display = st.is_admin ? "" : "none";
        surveyDeleteBtn.disabled = !surveyResultId || !!surveyBusy;

        const entry = runs.find(r => r && r.id === surveyResultId) || null;
        const detail = surveyResultId ? surveyRunDetails.get(surveyResultId) : null;
        if (surveyResultId && !detail) surveyLoadRun(surveyResultId);
        // A passing failure is shown, not kept: the load retries later.
        const failed = !detail && surveyResultId ? surveyRunErrors.get(surveyResultId) || "" : "";
        const key = JSON.stringify([surveyResultId, !!detail, failed, entry, gridUnit]);
        if (surveyRendered.results === key) return;
        surveyRendered.results = key;
        if (!entry) {
            surveyResultSummary.textContent = "No finished runs yet.";
            surveyResultStops.innerHTML = "";
            surveyResultReceivers.innerHTML = "";
            return;
        }
        const error = (detail && detail.error) || (failed ? `${failed.replace(/[.\s]+$/, "")}. Trying again shortly.` : "");
        if (error) {
            surveyResultSummary.textContent = error;
            surveyResultStops.innerHTML = "";
            surveyResultReceivers.innerHTML = "";
            return;
        }
        const summ = surveyRunSummaryOf(detail);
        const counts = (detail && detail.counts) || {};
        const kept = counts.kept ?? entry.kept;
        const total = (detail && Array.isArray(detail.stops)) ? detail.stops.length : entry.stops;
        const med = summ.error_median ?? entry.error_median;
        const p90 = summ.error_p90 ?? entry.error_p90;
        const acc = summ.zone_accuracy ?? entry.zone_accuracy;
        let line = `${kept ?? 0} of ${total ?? 0} stops kept`
            + (surveyNum(med) ? ` · error median ${surveyMetres(med, 2)}` : "")
            + (surveyNum(p90) ? `, p90 ${surveyMetres(p90, 2)}` : "")
            + (surveyNum(acc) ? ` · right room ${Math.round(acc * 100)}%` : "")
            + (surveyNum(summ.wrong_floor_stops) ? ` · wrong floor ${summ.wrong_floor_stops}` : "")
            + `. Ended: ${(detail && detail.ended) || entry.ended || "unknown"}.`;
        if ((detail && detail.changed_mid_run) || entry.changed_mid_run) {
            line += " Calibration changed during this run: not every stop was scored under the same corrections.";
        }
        const unlinked = (detail && Array.isArray(detail.unlinked)) ? detail.unlinked : [];
        if (unlinked.length) {
            line += ` BPS couldn't hear the tag through ${unlinked.length} receiver${unlinked.length === 1 ? "" : "s"}`
                + ` when this run started (${unlinked.join(", ")}): it was measured without them for as long as that lasted.`;
        }
        const misread = (detail && Array.isArray(detail.misread)) ? detail.misread : [];
        if (misread.length) {
            line += ` BPS read another probe's distances in place of ${misread.length} receiver${misread.length === 1 ? "" : "s"}`
                + ` when this run started (${misread.join(", ")}), for as long as that lasted.`;
        }
        surveyResultSummary.textContent = detail ? line : line + " Loading the stops…";

        const stops = (detail && Array.isArray(detail.stops)) ? detail.stops : [];
        if (stops.length) {
            let html = '<div class="bps-debug-tablewrap"><table class="bps-debug-table bps-survey-results"><thead><tr>'
                + '<th>Stop</th><th>Room: truth → BPS</th><th>Error</th><th>Floor</th><th>Kept</th></tr></thead><tbody>';
            stops.forEach(s => {
                const err = s.error_m ?? s.error;
                const zoneCls = s.zone_ok === true ? "bps-survey-ok" : s.zone_ok === false ? "bps-survey-bad" : "bps-survey-muted";
                const floor = s.floor_ok === true ? '<span class="bps-survey-ok">✓</span>'
                    : s.floor_ok === false ? '<span class="bps-survey-bad">wrong</span>' : "–";
                const timedOut = String(s.outcome || "").startsWith("timed_out");
                const single = s.single_read === true && s.valid !== false;
                const keptCell = s.valid === false ? '<span class="bps-survey-bad">no</span>'
                    : "yes" + (timedOut ? "*" : "") + (single ? "¹" : "");
                html += `<tr><td>${escHtml(s.label || "")}</td>`
                    + `<td class="${zoneCls}">${escHtml(s.zone_truth || "–")} → ${escHtml(s.zone_reported || "–")}</td>`
                    + `<td class="bps-num">${surveyMetres(err, 2)}</td><td>${floor}</td><td>${keptCell}</td></tr>`;
                // Why a stop wasn't kept (or that it timed out) is a sentence:
                // its own row, so the narrow panel's columns stay readable.
                const why = s.valid === false ? (s.reason || "not kept")
                    : [timedOut ? "* the robot was still going at the time limit and was stopped there" : "",
                       single ? "¹ its position couldn't be read at the end: kept on the arrival read, as the robot reported stopped throughout" : ""]
                        .filter(Boolean).join(" ");
                if (why) html += `<tr class="bps-survey-why"><td colspan="5">${escHtml(why)}</td></tr>`;
            });
            surveyResultStops.innerHTML = html + "</tbody></table></div>";
        } else {
            surveyResultStops.innerHTML = "";
        }

        // Per receiver, its reading against the true distance over the run's
        // stops (score_stops' median ratios, dB at BPS's attenuation 3).
        // Biggest correction still needed first.
        const ratios = (summ.ratios && typeof summ.ratios === "object") ? summ.ratios : {};
        const rows = Object.entries(ratios).filter(([, r]) => r && typeof r === "object");
        rows.sort((a, b) => Math.abs(b[1].applied_db ?? 0) - Math.abs(a[1].applied_db ?? 0));
        if (rows.length) {
            const sign = v => (surveyNum(v) ? `${v > 0 ? "+" : ""}${v.toFixed(1)}` : "–");
            let html = '<div class="bps-debug-tablewrap"><table class="bps-debug-table bps-survey-results"><thead><tr>'
                + '<th>Receiver</th><th>Reads</th><th>dB</th><th title="After BPS\'s correction">Fixed dB</th><th>Stops</th></tr></thead><tbody>';
            let noHeight = false;
            rows.forEach(([name, r]) => {
                if (r.height_known === false) noHeight = true;
                const mark = r.height_known === false
                    ? ' <span class="bps-survey-muted" title="No mount height set: the truth is the horizontal distance only">†</span>' : "";
                // Wrap long scanner slugs at their underscores, not mid-word.
                html += `<tr><td class="bps-debug-name">${escHtml(name).replace(/_/g, "_<wbr>")}${mark}</td>`
                    + `<td class="bps-num">${surveyNum(r.ratio) ? `×${r.ratio.toFixed(2)}` : "–"}</td>`
                    + `<td class="bps-num">${sign(r.db)}</td><td class="bps-num">${sign(r.applied_db)}</td>`
                    + `<td class="bps-num">${r.stops ?? "–"}</td></tr>`;
            });
            surveyResultReceivers.innerHTML = html + "</tbody></table></div>"
                + '<p class="bps-hint">Above ×1 (positive dB) a receiver reads long. "Fixed dB" is after BPS\'s correction: what it actually solves with.'
                + (noHeight ? " † No mount height set: judged on the horizontal distance only." : "") + "</p>";
        } else {
            surveyResultReceivers.innerHTML = "";
        }
    }

    function renderSurvey() {
        if (!surveyReady) return;
        renderSurveyNotice();
        const st = surveyStatus;
        if (!st) {
            surveyPanel.querySelectorAll("button, select, input").forEach(el => { el.disabled = true; });
            return;
        }
        // Set-up controls: an administrator, no run on, nothing in flight.
        const lock = !st.is_admin || surveyRunActive(st) || !!surveyBusy;
        renderSurveyRobot(st, lock);
        renderSurveyRegistration(st, lock);
        renderSurveyPlan(st, lock);
        renderSurveyDrive(st, lock);
        renderSurveyResults(st);
        renderSurveyCalibration(st);
        renderSurveySchedule(st);
    }

    // ---- the schedule (survey.py: schedule_tick) --------------------------------
    // The line under the fields: what it does, then what came of its last try.
    function surveyScheduleText(sc, fmtTime) {
        if (!sc) return "";
        // Runs don't start at night: a window reaching into it is cut to the day.
        const day = Array.isArray(sc.day) && sc.day.length === 2 ? sc.day : null;
        const cut = day && (sc.start < day[0] || sc.end > day[1])
            ? `, not before ${day[0]} or after ${day[1]} as runs don't start at night` : "";
        let text = sc.enabled
            ? `Every ${sc.every_days} day${sc.every_days === 1 ? "" : "s"}, between ${sc.start} and ${sc.end}`
              + ` (Home Assistant's time)${cut}, once the robot is docked and charged`
              + `${sc.ignore_dock_error ? ", even with a dock error" : ""}: it looks every ${sc.look_min} minutes.`
            : "Off. Automations can still start a run with the bps.start_survey action.";
        const last = sc.last;
        if (last && surveyNum(last.at)) {
            text += last.run
                ? ` Last started ${fmtTime(last.at, true, sc.tz)}.`
                : ` Last try ${fmtTime(last.at, true, sc.tz)}: ${last.why || "not started"}`;
        }
        return text;
    }

    // From and Until go together, once both are left (or on Enter): a time
    // field changes with each digit typed, and its other end may be next.
    // Returns null (nothing to send), {error}, or the action's body.
    function surveyScheduleWindowBody(start, end, sc) {
        if (!sc || (start === sc.start && end === sc.end)) return null;
        if (!/^\d\d:\d\d$/.test(start) || !/^\d\d:\d\d$/.test(end)) {
            return { error: "From and Until need a time of day each." };
        }
        return { action: "schedule", start, end };
    }
    // The pair as typed, against what the card shows: one still on its way
    // counts as there.
    function surveyScheduleWindowCheck() {
        return surveyScheduleWindowBody(surveySchedStart.value, surveySchedEnd.value,
            surveyScheduleShown(surveyStatus && surveyStatus.schedule, surveySchedPending));
    }
    function surveyScheduleWindowSend() {
        const body = surveyScheduleWindowCheck();
        if (!body) return;
        if (body.error) { bpsToast(body.error); renderSurvey(); return; }
        surveyScheduleSend(body);
    }
    // Enter leaves the field, and leaving sends: once, either way. A pair
    // that isn't whole yet stays as typed, with the field, to finish.
    function surveyScheduleKey(ev, el) {
        if (ev.key !== "Enter") return;
        ev.preventDefault();
        const body = surveyScheduleWindowCheck();
        if (body && body.error) { bpsToast(body.error); return; }
        el.blur();
    }
    // Whether focus going to `next` leaves the pair (not just From to Until).
    function surveyScheduleLeavesPair(next, startEl, endEl) {
        return next !== startEl && next !== endEl;
    }

    // The schedule as the card shows it: the server's, with what the card's
    // sends still out set on top.
    function surveyScheduleShown(sc, pending) {
        return sc ? Object.assign({}, sc, pending || {}) : null;
    }

    // The card's own sends go one after another, outside surveyBusy: no other
    // action drops one, none waits on them, and the fields stay open, so a
    // click that blurs From or Until (and so sends them) isn't lost on a
    // field disabled under it. The server takes them in turn too.
    function surveyScheduleSend(body) {
        const entry = { fields: Object.assign({}, body) };
        delete entry.fields.action;
        const recount = () => {
            surveySchedPending = surveySchedOut.length
                ? Object.assign({}, ...surveySchedOut.map(x => x.fields)) : null;
        };
        surveySchedOut.push(entry);
        recount();
        renderSurvey();                // the line under the fields says what they now say
        const send = async () => {
            try {
                const data = await surveyRequest(body);
                if (data && typeof data === "object" && "state" in data) surveyApply(data);
            } catch (e) {
                bpsToast(e.message);
            }
            // Answered, taken or refused: what it set shows as the server has it now.
            surveySchedOut = surveySchedOut.filter(x => x !== entry);
            recount();
            renderSurvey();
        };
        surveySchedChain = surveySchedChain.catch(() => {}).then(send);
        return surveySchedChain;
    }

    function renderSurveySchedule(st) {
        const sc = st.schedule || null;
        const shown = surveyScheduleShown(sc, surveySchedPending);
        const can = !!st.is_admin && !!sc;
        surveySchedOn.checked = !!(shown && shown.enabled);
        surveySchedIgnoreDock.checked = !!(shown && shown.ignore_dock_error);
        // A field being typed in keeps what's typed until it's sent; From and
        // Until are sent as a pair, so both keep theirs while either has focus.
        const inPair = document.activeElement === surveySchedStart || document.activeElement === surveySchedEnd;
        const put = (el, value, keep) => { if (!keep && document.activeElement !== el) el.value = value; };
        put(surveySchedDays, shown ? String(shown.every_days) : "");
        put(surveySchedStart, shown ? shown.start : "", inPair);
        put(surveySchedEnd, shown ? shown.end : "", inPair);
        if (sc && surveyNum(sc.days_max)) surveySchedDays.max = String(sc.days_max);
        [surveySchedOn, surveySchedDays, surveySchedStart, surveySchedEnd].forEach(el => { el.disabled = !can; });
        // A BPS from before 2.9.1 still running (files updated, Home
        // Assistant not restarted yet) doesn't know the switch: it would take
        // the change and forget it, and the switch would flip back unexplained.
        const knowsDock = !!sc && typeof sc.ignore_dock_error === "boolean";
        surveySchedIgnoreDock.disabled = !(can && knowsDock);
        surveySchedIgnoreDock.title = sc && !knowsDock ? "Restart Home Assistant to use this" : "";
        surveySchedStatus.textContent = surveyScheduleText(shown, surveyFmtTime);
    }

    // ---- calibration from runs (robot_calibration.py) ---------------------------
    // The line under the switch: what the last check decided, and why, in
    // the words of its numbers. `metres` formats a distance (surveyMetres).
    function surveyCalibText(rc, metres) {
        if (!rc) return "";
        if (!rc.enabled) return "Off: runs only measure, and change no correction or trim.";
        if (rc.checking) return "Checking the robot's stops…";
        const last = rc.last;
        const kept = rc.stops ? `${rc.stops} stop${rc.stops === 1 ? "" : "s"} kept from `
            + `${rc.runs} run${rc.runs === 1 ? "" : "s"}` : "";
        const joint = rc.joint ? " Auto calibration keeps the robot's stops in its solve." : "";
        if (!last) {
            return kept ? `${kept}; not checked yet.` : "No stops kept yet: each run's stops will calibrate BPS.";
        }
        const cands = Array.isArray(last.candidates) ? last.candidates : [];
        const chosen = cands.find(c => c && c.kind === last.chosen) || null;
        const when = surveyFmtTime(last.checked_at, true);
        if (last.decision === "applied" && chosen) {
            // The trims in use now: a joint re-solve moves them after the check.
            const now = rc.trims_now && typeof rc.trims_now === "object" ? rc.trims_now : (last.trims_db || {});
            const trims = Object.entries(now).filter(([, db]) => surveyNum(db))
                .map(([t, db]) => `${t} ${db > 0 ? "+" : ""}${Number(db).toFixed(1)} dB`);
            return `Applied ${when}: ${chosen.label}. On places it wasn't fitted on, the tag lands `
                + `${metres(chosen.error_m, 2)} from the truth instead of ${metres(chosen.in_use_m, 2)}, `
                + `closer at ${chosen.wins} of ${chosen.places}.`
                + (trims.length ? ` Trim now: ${trims.join(", ")}.` : "") + joint;
        }
        if (last.decision === "undone") {
            return `Undone ${surveyFmtTime(last.undone_at, true)}: the corrections and trim from before `
                + "the last change are back." + joint;
        }
        if (last.decision === "kept") {
            // Built here from the candidates, so it's in the grid's unit; a
            // kept check without them (off mid-check, no fit) says its why.
            const tried = cands.filter(c => c && c.kind !== "in_use" && surveyNum(c.error_m));
            const top = tried.length ? tried.reduce((a, b) => (b.error_m < a.error_m ? b : a)) : null;
            const why = top && !last.chosen && !cands.some(c => c && c.passes)
                ? `Best was ${metres(top.error_m, 2)} against ${metres(top.in_use_m, 2)} in use, better at `
                  + `${top.wins} of ${top.places} places; a change needs `
                  + `${metres(surveyNum(rc.margin_m) ? rc.margin_m : 0.03, 2)} better at most places.`
                : (last.why || "");
            return `Checked ${when}: kept what's in use. ${why}`.trim() + joint;
        }
        return (last.why || "") + joint;
    }

    function renderSurveyCalibration(st) {
        const rc = st.robot_calibration || null;
        const busy = !!surveyBusy, admin = !!st.is_admin, active = surveyRunActive(st);
        surveyCalibOn.checked = !!(rc && rc.enabled);
        // Not mid-check: the check's outcome would land after the switch.
        surveyCalibOn.disabled = !admin || busy || !rc || !!rc.checking;
        surveyCalibCheckBtn.style.display = admin ? "" : "none";
        surveyCalibUndoBtn.style.display = admin && rc && rc.can_undo ? "" : "none";
        surveyCalibCheckBtn.disabled = busy || active || !rc || !rc.enabled || !!rc.checking;
        surveyCalibUndoBtn.disabled = busy || active || !!(rc && rc.checking);
        const key = JSON.stringify([rc, gridUnit]);
        if (surveyRendered.calib === key) return;
        surveyRendered.calib = key;
        surveyCalibStatus.textContent = surveyCalibText(rc, surveyMetres);
        const cands = rc && rc.last && Array.isArray(rc.last.candidates) ? rc.last.candidates : [];
        if (!rc || !rc.enabled || !cands.length) {
            surveyCalibDetail.innerHTML = "";
            return;
        }
        let html = '<div class="bps-debug-tablewrap"><table class="bps-debug-table"><thead><tr>'
            + '<th>Tried</th><th>Held-out error</th><th>Closer at</th></tr></thead><tbody>';
        cands.forEach(c => {
            const err = surveyNum(c.error_m) ? surveyMetres(c.error_m, 2) : escHtml(c.error || "–");
            const at = c.kind === "in_use" || !surveyNum(c.wins) ? "–" : `${c.wins} of ${c.places}`;
            const cls = rc.last.decision === "applied" && c.kind === rc.last.chosen ? ' class="bps-survey-ok"' : "";
            html += `<tr${cls}><td>${escHtml(c.label || c.kind || "")}</td><td class="bps-num">${err}</td>`
                + `<td class="bps-num">${at}</td></tr>`;
        });
        surveyCalibDetail.innerHTML = html + "</tbody></table></div>";
    }

    // ---- actions ---------------------------------------------------------------
    // Only what changed is sent. The status's settings carry the backend's
    // defaults filled in (the only robot, its current map, the only floor);
    // echoing them back would pin those defaults for good, and one stale
    // value (a renamed floor, a robot gone for now) would get every other
    // change refused along with it.
    function surveySettingsBody(over) {
        return Object.assign({ action: "settings" }, over);
    }
    surveyVacuumSel.addEventListener("change", () => {
        // Another robot: the backend drops the old map, so it starts from
        // its own current one (and keeps following it).
        surveyAction(surveySettingsBody({ vacuum: surveyVacuumSel.value }));
    });
    surveyMapSel.addEventListener("change", () => {
        // With the robot: a map is checked against that robot's maps.
        const s = (surveyStatus && surveyStatus.settings) || {};
        surveyAction(surveySettingsBody({ vacuum: s.vacuum || "", map_entity: surveyMapSel.value }));
    });
    surveyTrackerSel.addEventListener("change", () => {
        surveyAction(surveySettingsBody({ tracker: surveyTrackerSel.value }));
    });
    surveyFloorSel.addEventListener("change", () => {
        surveyAction(surveySettingsBody({ floor: surveyFloorSel.value }));
    });

    // A failed fit, kept for the alias table: the backend's room match from
    // its refusal (e.data: rooms, unmatched...) and the aliases it was sent,
    // which the backend saved all the same.
    function surveyNoteFitFailure(e, aliases) {
        const d = (e && e.data) || {};
        const s = (surveyStatus && surveyStatus.settings) || {};
        surveyRegError = e.message;
        // Only a refusal that carries the room match replaces the table. A
        // request that never got an answer (offline, auth backoff, a proxy's
        // 502) says nothing about the rooms: keep the table already shown.
        if (!Array.isArray(d.rooms)) return;
        surveyRegFail = {
            rooms: Array.isArray(d.rooms) ? d.rooms.map(String) : null,
            unmatched: Array.isArray(d.unmatched) ? d.unmatched.map(String) : [],
            aliases: Object.assign({}, aliases || {}),
            map_entity: s.map_entity || "",
            floor: s.floor || "",
        };
    }
    // Every Line up (the button, a zone picked for a room, the Rotation /
    // Scale fields, the scale toggle) sends both holds as the user left them
    // (surveyFitTyped): a number holds it, null (an empty field) lets the
    // rooms decide. True when the line-up went through.
    async function surveyRegister(aliases) {
        if (surveyBusy) return false;
        if (surveyFitTimer) { clearTimeout(surveyFitTimer); surveyFitTimer = null; }
        const holds = surveyFitTyped();
        if (holds.bad) {
            // Nothing is sent: the field keeps what was typed, with why.
            surveyFitError = { el: holds.el, text: holds.bad };
            surveyFitKeep = true;
            if (aliases) {
                // Nor the zone just picked: its picker goes back to the saved one.
                surveyRendered.regTable = null;
                bpsToast(`Zone pick not saved: ${holds.bad}`);
            } else {
                bpsToast(holds.bad);
            }
            renderSurvey();
            return false;
        }
        surveyFitError = null;
        const sent = aliases || surveyAliases();
        surveyFitSending = true;
        let data = null;
        try {
            const shown = surveyFitShownAt;
            data = await surveyAction(Object.assign({
                action: "register",
                aliases: sent,
                rotation_deg: holds.rotation_deg,
                scale: holds.scale,
            }, shown ? { shown } : {}), {
                onError: (e) => {
                    if (e && e.data && e.data.look_again) {
                        // Typed for what the panel showed, which has changed
                        // since: let it go, with any newer entry waiting to
                        // go after it, and show what's there now
                        // (surveyAction looks again; the toast says why).
                        if (surveyFitTimer) { clearTimeout(surveyFitTimer); surveyFitTimer = null; }
                        // (A field still typed in keeps the pair its typing
                        // started under: its send is refused the same way.)
                        if (!surveyFitTyping.size) surveyFitShownAt = null;
                        surveyFitDraft.clear();
                        surveyFitKeep = false;
                        if (aliases) surveyRendered.regTable = null;
                        return;
                    }
                    surveyNoteFitFailure(e, sent);
                    surveyFitKeep = true;
                    // The backend let go of the old line-up and its plan:
                    // show that now, not the old fit until the next poll.
                    if (e && e.data && e.data.fit_dropped) pollSurvey();
                },
            });
        } finally {
            surveyFitSending = false;
        }
        if (data) {
            surveyRegError = "";
            surveyRegFail = null;
        }
        renderSurvey();
        surveyFitPairDone();
        return !!data;
    }
    surveyRegisterBtn.addEventListener("click", () => surveyRegister());
    // A Rotation / Scale entry not sent yet (waiting out the debounce, or
    // refused and kept as typed) goes first: Plan, Check and Start work
    // through the line-up the fields show, never the one before it. False
    // when it didn't go through.
    async function surveyFitSettle() {
        if (surveyFitTimer === null && !surveyFitDraft.size) return true;
        return surveyRegister();
    }
    // A change to Rotation or Scale (Enter, leaving the field, the spinner)
    // lines up again once the typing settles. Another action in flight (the
    // fields grey out meanwhile) holds the send until it is done.
    function surveyFitFlush() {
        surveyFitTimer = null;
        if (surveyBusy) {
            surveyFitTimer = setTimeout(surveyFitFlush, SURVEY_FIT_DEBOUNCE_MS);
            return;
        }
        // A run started meanwhile (or the status says no admin): the line-up
        // is locked and the backend would refuse it, so the fields go back
        // to the stored holds instead.
        if (!surveyStatus || !surveyStatus.is_admin || surveyRunActive()) {
            surveyFitShownAt = null;
            renderSurvey();
            return;
        }
        surveyRegister();
    }
    // The pair a typed hold was typed under goes with the last of it: nothing
    // waiting to go, going, kept after a refusal, or typed and not sent.
    function surveyFitPairDone() {
        if (surveyFitTimer === null && !surveyFitSending && !surveyFitKeep && !surveyFitDraft.size
            && !surveyFitTyping.size) {
            surveyFitShownAt = null;
        }
    }
    function surveyFitChanged(el) {
        if (surveyFitShownAt === null) surveyFitShownAt = surveyShown({ action: "register" }).shown || null;
        surveyFitCommit(el);
        if (surveyFitTimer) clearTimeout(surveyFitTimer);
        surveyFitTimer = setTimeout(surveyFitFlush, SURVEY_FIT_DEBOUNCE_MS);
    }
    surveyFitFields.forEach((_f, el) => {
        el.addEventListener("change", () => surveyFitChanged(el));
        el.addEventListener("keydown", (e) => {
            if (e.key === "Enter") surveyFitChanged(el);
            else if (e.key === "ArrowUp" || e.key === "ArrowDown") surveyFitSeed(el);
        });
        el.addEventListener("input", (e) => { surveyFitTypingStarts(el); surveyFitStepped(el, e); });
        // Leaving a field shows the stored holds again if nothing of the
        // user's is pending (a change was committed just before).
        el.addEventListener("blur", () => { surveyFitTyping.delete(el); renderSurvey(); });
    });
    // The toggle is Scale ×1: on holds the floor's own scale, off lets the
    // rooms fit it again.
    surveyFixScale.addEventListener("change", () => {
        surveyScaleIn.value = surveyFixScale.checked ? "1" : "";
        surveyFitCommit(surveyScaleIn);
        surveyRegister();
    });
    surveyRegTable.addEventListener("change", (event) => {
        const sel = event.target.closest('[data-type="surveyalias"]');
        if (!sel) return;
        const aliases = surveyAliases();
        const room = sel.getAttribute("data-room");
        if (sel.value) aliases[room] = sel.value;
        else delete aliases[room];
        surveyRegister(aliases);
    });

    // The floor a pin is for: the one picked (or the only one), known as the
    // backend needs it, not the one the survey falls back to drawing on.
    function surveyPinFloor() {
        return (surveyStatus && surveyStatus.settings && surveyStatus.settings.floor) || null;
    }
    function surveySetPinMode(on) {
        surveyPinMode = !!on;
        renderSurvey();
        canvas.style.cursor = surveyPinArmed() ? "crosshair" : "";
    }
    function surveyPinModeClick() {
        if (surveyPinMode) { surveySetPinMode(false); return; }
        const floor = surveyPinFloor();
        if (!floor || !sameFloorName(floor, SelMapName)) {
            bpsToast("Pick the robot's floor first (Robot → Floor).");
            return;
        }
        surveySetPinMode(true);
        bpsToast("Click where the robot is on the map (Esc cancels). It must be standing still or on its dock.");
    }
    surveyPinModeBtn.addEventListener("click", surveyPinModeClick);
    document.addEventListener("keydown", (e) => {
        if (e.key !== "Escape" || !surveyPinMode) return;
        if (document.querySelector(".bps-modal-overlay")) return;
        surveySetPinMode(false);
    });
    async function surveyPlacePin(pos) {
        surveySetPinMode(false);
        const round1 = v => Math.round(v * 10) / 10;
        await surveyAction({ action: "pin", px: [round1(pos.x), round1(pos.y)] }, { onError: surveyPinFailed });
    }
    // A pin or unpin whose re-fit failed (too little to stand on, a held
    // rotation the rooms can't take): the backend dropped the fit, so show
    // its room match (if any) like a failed Line up, and fetch the status now
    // rather than show the dropped fit until the poll.
    function surveyPinFailed(e) {
        const d = (e && e.data) || {};
        if (Array.isArray(d.rooms)) surveyNoteFitFailure(e, surveyAliases());
        if (Array.isArray(d.rooms) || d.fit_dropped) pollSurvey();
    }
    // shownPlan: the id of the plan the click was on (surveyHitSpot).
    function surveyToggleSpot(label, shownPlan) {
        const plan = surveyStatus && surveyStatus.plan;
        if (!plan) return;
        const off = new Set(Array.isArray(plan.disabled) ? plan.disabled : []);
        // Named by the plan shown: one BPS made since is refused, and looked at.
        surveyAction({ action: "spot", label, enabled: off.has(label),
                       plan: shownPlan === undefined ? (plan.id || null) : shownPlan },
                     { onError: () => pollSurvey(), polls: true });
    }

    // Buttons inside the JS-built survey HTML, from the page's single
    // delegated click handler. True when the click was ours.
    function surveyHandleClick(event) {
        if (!surveyReady) return false;
        const unpin = event.target.closest('[data-type="surveyunpin"]');
        if (unpin) {
            surveyAction({ action: "unpin", index: Number(unpin.getAttribute("data-index")) }, { onError: surveyPinFailed });
            return true;
        }
        return false;
    }

    // Empty fields are left out so the backend's own defaults apply.
    function surveyNumbers(fields) {
        const body = {};
        for (const [key, el, min, max, label] of fields) {
            const r = surveyIntInput(el, min, max);
            if (r.bad) {
                bpsToast(`${label} must be between ${min} and ${max}.`);
                el.focus();
                return null;
            }
            if (r.value !== null) body[key] = r.value;
        }
        return body;
    }
    surveyPlanBtn.addEventListener("click", async () => {
        const body = surveyNumbers([
            ["spacing", surveySpacing, 0.5, 10, "Spacing"],
            ["per_room", surveyPerRoom, 1, 10, "Spots per room"],
            ["edge_margin", surveyEdgeMargin, 0, 3, "Edge margin"],
        ]);
        if (!body) return;
        if (body.per_room) body.per_room = Math.floor(body.per_room);
        body.new_spots = surveyNewSpots.checked;
        if (!(await surveyFitSettle())) return;
        surveyAction(Object.assign({ action: "plan" }, body));
    });
    surveyForgetPlaces.addEventListener("click", surveyForgetPlacesClick);
    [surveyDwell, surveyMaxSpots].forEach(el => el.addEventListener("input", () => {
        if (el === surveyMaxSpots) surveyMaxTouched = true;
        renderSurvey();
        surveyRepaint();   // the spots outside the first N are drawn apart
    }));
    // The plan line's "plan again for new ones" follows the box.
    surveyNewSpots.addEventListener("change", () => renderSurvey());

    function surveyDriveBody(forStart) {
        const body = surveyNumbers([
            ["max_spots", surveyMaxSpots, 1, 1000, "Only the first N spots"],
            ["dwell", surveyDwell, SURVEY_MIN_DWELL_S, 600, "Listen at each spot"],
        ]);
        if (!body) return null;
        if (body.max_spots) body.max_spots = Math.floor(body.max_spots);
        body.ignore_dock_error = surveyIgnoreDock.checked;
        body.allow_night = surveyAllowNight.checked;
        // Preflight takes the same dwell and revisit as start (the backend
        // shares the checks), so its "N spots, about M minutes" note matches.
        body.revisit = surveyRevisit.checked;
        if (!forStart) {
            const tracker = surveyStatus && surveyStatus.settings && surveyStatus.settings.tracker;
            if (tracker) body.tracker = tracker;
        }
        return body;
    }
    surveyCheckBtn.addEventListener("click", async () => {
        const body = surveyDriveBody(false);
        if (!body) return;
        if (!(await surveyFitSettle())) return;
        surveyCheckState = null;
        const data = await surveyAction(Object.assign({ action: "preflight" }, body));
        if (data && !("state" in data)) surveyCheckState = data;
        renderSurvey();
    });
    surveyStartBtn.addEventListener("click", async () => {
        if (!surveyStatus || !surveyStatus.plan) return;
        const body = surveyDriveBody(true);
        if (!body) return;
        if (!(await surveyFitSettle())) return;
        const st = surveyStatus;
        if (!st || !st.plan) {
            // The Rotation / Scale just sent changed the line-up: its plan went with it.
            bpsToast("The line-up changed, so the plan went with it: plan the spots again.");
            return;
        }
        const n = surveyTargets(st).filter(s => s.inRun).length + (body.revisit ? 1 : 0);
        const mins = Math.ceil(n * (surveyDwellValue() + SURVEY_TRAVEL_S) / 60);
        const ok = await bpsConfirm(
            "Before the robot sets off, check that:\n"
            + "• the tag lies flat on top of the robot\n"
            + "• the doors between the planned rooms are open\n"
            + "• the floor is clear (cables, socks, toys)\n"
            + "• someone is home to keep an eye on it\n"
            + "• no cleaning schedule in the Roborock app starts during the survey\n\n"
            + `Start the survey: ${n} spot${n === 1 ? "" : "s"}, about ${mins} min?`,
            { confirmText: "Start survey" });
        if (!ok) return;
        surveyCheckState = null;
        // The plan the dialog counted: BPS may plan again by itself meanwhile.
        body.plan = st.plan.id || null;
        await surveyAction(Object.assign({ action: "start" }, body), {
            onError: (e) => {
                const d = e.data || {};
                surveyCheckState = {
                    ok: false,
                    problems: Array.isArray(d.problems) && d.problems.length ? d.problems : [e.message],
                    warnings: Array.isArray(d.warnings) ? d.warnings : [],
                    notes: Array.isArray(d.notes) ? d.notes : [],
                };
            },
        });
    });
    surveyStopBtn.addEventListener("click", () => surveyAction({ action: "stop" }));
    surveyHomeBtn.addEventListener("click", () => surveyAction({ action: "home" }));
    surveyDismissBtn.addEventListener("click", () => surveyAction({ action: "dismiss" }));
    surveyCalibOn.addEventListener("change", () => {
        surveyAction({ action: "calibrate_enable", enabled: surveyCalibOn.checked });
    });
    surveyCalibCheckBtn.addEventListener("click", () => surveyAction({ action: "calibrate_check" }));
    surveySchedOn.addEventListener("change", () => {
        surveyScheduleSend({ action: "schedule", enabled: surveySchedOn.checked });
    });
    surveySchedIgnoreDock.addEventListener("change", () => {
        surveyScheduleSend({ action: "schedule", ignore_dock_error: surveySchedIgnoreDock.checked });
    });
    surveySchedDays.addEventListener("change", () => {
        const days = Number(surveySchedDays.value);
        if (!Number.isInteger(days)) { bpsToast("Every (days) must be a whole number."); renderSurvey(); return; }
        surveyScheduleSend({ action: "schedule", every_days: days });
    });
    [surveySchedStart, surveySchedEnd].forEach(el => {
        el.addEventListener("blur", (ev) => {
            if (surveyScheduleLeavesPair(ev.relatedTarget, surveySchedStart, surveySchedEnd)) {
                surveyScheduleWindowSend();
            }
        });
        el.addEventListener("keydown", (ev) => surveyScheduleKey(ev, el));
    });
    surveyCalibUndoBtn.addEventListener("click", async () => {
        const ok = await bpsConfirm("Put back the receivers' corrections and the tag's trim from "
            + "before the last change? The next run checks again.", { confirmText: "Undo" });
        if (ok) surveyAction({ action: "calibrate_undo" });
    });

    surveyRunPicker.addEventListener("change", () => {
        surveyResultId = surveyRunPicker.value;
        surveyResultPick = surveyRunActive() ? "run" : "idle";
        if (surveyStatus) renderSurveyResults(surveyStatus);
    });
    surveyDownloadBtn.addEventListener("click", async () => {
        const id = surveyResultId;
        if (!id) return;
        try {
            const res = await bpsFetch(`/api/bps/survey?run=${encodeURIComponent(id)}&raw=1`);
            if (!res.ok) {
                const data = await res.json().catch(() => ({}));
                bpsToast(data.error || `Download failed (HTTP ${res.status}).`);
                return;
            }
            const blob = new Blob([await res.blob()], { type: "application/json" });
            const url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url;
            a.download = `bps-survey-${String(id).replace(/[^\w.-]+/g, "_")}.json`;
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (e) {
            bpsToast("Download failed.");
        }
    });
    surveyDeleteBtn.addEventListener("click", async () => {
        const id = surveyResultId;
        if (!id) return;
        const ok = await bpsConfirm(`Delete the run of ${surveyFmtTime((surveyStatus.runs || []).find(r => r.id === id)?.started, true)}? `
            + "Its results and its recording are removed for good, and its stops no longer calibrate BPS.",
            { confirmText: "Delete", danger: true });
        if (!ok) return;
        const data = await surveyAction({ action: "delete_run", id });
        if (data) {
            surveyRunDetails.delete(id);
            surveyRunErrors.delete(id);
            surveyRunRetryAt.delete(id);
            if (surveyResultId === id) {
                surveyResultId = "";
                surveyResultPick = "";
            }
            renderSurvey();
        }
    });

    // Tab switches (from the tab handler below). Nothing edits the layout on
    // this tab, so any layout tool or adjust preview is cancelled on the way
    // in; the status is fetched fresh each time the tab is shown.
    function surveyOnTab(name) {
        if (!surveyReady) return;
        if (name === "survey") {
            cancelActiveTool();
            if (adjustPreview || document.getElementById('bpsAdjustActions')) cancelAdjust();
            endReceiverDrag();
            pollSurvey();
            // A new picture not kept goes: the survey draws on the saved one.
            if (floorPicturePreview) cancelFloorPicture(true).finally(() => surveyEnsureFloor());
            else surveyEnsureFloor();
        } else {
            if (surveyPinMode) surveySetPinMode(false);
            surveySchedule();   // idle polling is only for this tab
        }
        renderSurvey();
        surveyRepaint();        // the overlay follows the tab
    }

    document.body.dataset.tab = "map";
    surveyReady = true;
    renderSurvey();

    // --- Receiver placement (Receiver Calibration tab, issue #81) ------------
    // Expected-error heat map per floor and the best spots for one or two more
    // receivers (GET /api/bps/placement: admin only, changes nothing). Adapted
    // from the placement advisor in upstream Hogster/BPS (MIT).
    const PL_CHOICE_KEY = "bpsPlacementTrackers";
    const PL_TICK_DELAY_MS = 700;   // ticking several trackers runs one analysis
    let plData = null;
    let plSeq = 0;          // newest run
    let plRenderSeq = 0;    // newest render
    let plRunning = false;
    let plAbort = null;
    let plTickTimer = null;
    const plImgCache = {};
    // A floor's picture changed or was renamed (floor edit): fetch it afresh.
    function plForgetImages() {
        for (const name of Object.keys(plImgCache)) delete plImgCache[name];
    }

    function plColor(err, alpha) {
        // 0.5 m green -> 1.75 m yellow -> 3 m + red (the legend's gradient)
        const t = Math.max(0, Math.min(1, (err - 0.5) / 2.5));
        const hue = 140 - 140 * t;
        return `hsla(${hue}, ${70 + 20 * t}%, ${42 + 8 * Math.sin(Math.PI * t)}%, ${alpha})`;
    }

    // The user's own tracker choices, saved in this browser: trackers they
    // unticked (off), and `_unfiltered` twins or robot survey tags they ticked
    // (on). Every other tracker keeps the server's default, so a tracker that
    // is not in the history right now keeps its choice, and a twin that shows
    // up later stays out instead of counting a tag twice.
    function plSavedChoice() {
        const list = (a) => (Array.isArray(a) ? a.filter(x => typeof x === "string") : []);
        try {
            const v = JSON.parse(localStorage.getItem(PL_CHOICE_KEY));
            return v && typeof v === "object" ? { off: list(v.off), on: list(v.on) } : { off: [], on: [] };
        } catch (e) {
            return { off: [], on: [] };
        }
    }

    function plSaveChoice(entity, ticked) {
        const choice = plSavedChoice();
        const off = choice.off.filter(e => e !== entity);
        const on = choice.on.filter(e => e !== entity);
        const t = ((plData && plData.trackers) || []).find(x => x.entity === entity);
        if (t && (t.twin_of || t.robot)) {
            if (ticked) on.push(entity);
        } else if (!ticked) {
            off.push(entity);
        }
        try { localStorage.setItem(PL_CHOICE_KEY, JSON.stringify({ off, on })); } catch (e) { /* private mode */ }
    }

    // The floor's file in the map list. Floor plans need a login since 2.2.4,
    // so the picture comes through fetchFloorImage (a blob: URL), never a
    // plain <img> pointed at /local/ or the API.
    function plFloorImageName(floorName) {
        const opt = Array.from(mapSelector.options)
            .find(o => o.value && sameFloorName(floorName, removeExtension(o.value)));
        return opt ? opt.value : null;
    }

    // One download per floor: renders that overlap (Analyze, then a toggle
    // while a big plan loads) share it. A picture that couldn't be fetched or
    // decoded is forgotten, so the next render tries again.
    function plLoadImage(name) {
        if (!name) return Promise.resolve(null);
        let p = plImgCache[name];
        if (!p) {
            p = plImgCache[name] = (async () => {
                const src = await fetchFloorImage(name);
                if (!src) return null;
                return new Promise((resolve) => {
                    const im = new Image();
                    // Decoded once loaded, so the blob: URL can go straight away.
                    im.onload = () => { URL.revokeObjectURL(src); resolve(im); };
                    im.onerror = () => { URL.revokeObjectURL(src); resolve(null); };
                    im.src = src;
                });
            })();
            p.then((im) => { if (!im && plImgCache[name] === p) delete plImgCache[name]; });
        }
        return p;
    }

    function plFmtH(h) {
        if (!h) return "—";
        if (h < 1 / 60) return "< 1 min";
        return h < 1 ? `${Math.round(h * 60)} min` : `${h.toFixed(1)} h`;
    }

    function plFloor() {
        if (!plData) return null;
        const sel = document.getElementById("plFloor");
        return plData.floors.find(f => f.name === sel.value) || plData.floors[0] || null;
    }

    function plStatusText(fl) {
        const m = plData.model;
        // Corrections the robot survey set leave no receiver pairs behind (only
        // auto calibration measures those), so the floor is calibrated while
        // the noise model still has nothing to fit on.
        const fromRobot = !m.calibrated && fl && calibInUseSource
            && selectedFloorResult(calibInUseSource, fl.name) === "robot";
        const parts = [m.calibrated
            ? `Noise model fitted on ${m.pairs} receiver pairs from the calibration.`
            : m.pairs > 0
                ? `The calibration has ${m.pairs} receiver pair${m.pairs > 1 ? "s" : ""}, too few to fit a noise model, so a generic one is used.`
                : fromRobot
                    ? "The corrections in use on this floor came from the robot survey, which measures no receiver pairs, so a generic noise model is used. Auto calibration's pairs would make it wall-aware."
                    : "No receiver calibration yet, so a generic noise model is used. Run calibration above for wall-aware results."];
        const hist = plData.history || {};
        const secs = fl ? (typeof fl.tracked_s === "number" ? fl.tracked_s : (fl.tracked_h || 0) * 3600) : 0;
        if (secs > 0) {
            parts.push(`Weighted by ${plFmtH(secs / 3600)} of tracker time on this floor from the position history (it keeps ${hist.max_age_h} h).`);
        } else if (hist.enabled === false) {
            parts.push("The position history is off, so every zone weighs the same.");
        } else {
            parts.push("No position history on this floor for the selected trackers yet, so every zone weighs the same.");
        }
        if (fl && fl.heights && fl.heights.length > 1) {
            parts.push("Trackers at " + fl.heights.map(h => `${h.h} m (${Math.round(h.share * 100)} %)`).join(" and ") + ".");
        }
        const off = fl && fl.receivers ? fl.receivers.filter(r => r.offline).length : 0;
        if (off) parts.push(`${off} receiver${off > 1 ? "s are" : " is"} offline right now; the map counts ${off > 1 ? "them" : "it"} as working.`);
        return parts.join(" ");
    }

    function plRenderTrackers() {
        const host = document.getElementById("plTrackers");
        const list = (plData && plData.trackers) || [];
        if (!list.length) { host.style.display = "none"; host.innerHTML = ""; return; }
        host.style.display = "";
        host.innerHTML = '<span class="bps-pl-trk-title">Time counted from:</span>' + list.map(t =>
            `<label class="bps-pl-check" title="${escHtml(t.entity)}"><input type="checkbox" data-pl-tracker="${escHtml(t.entity)}"${t.used ? " checked" : ""}> `
            + `${escHtml(t.entity)} <span class="bps-pl-muted">${plFmtH(t.hours)} · ${t.height} m${t.twin_of ? " · unfiltered twin" : ""}${t.robot ? " · robot's tag" : ""}</span></label>`
        ).join("");
    }

    async function plRender() {
        if (!plData) return;   // nothing analyzed yet: the status line is plRun's
        const fl = plFloor();
        const body = document.getElementById("plBody");
        const status = document.getElementById("plStatus");
        // While a run is on, the status line keeps saying so; what is drawn is
        // the last report, for the floor that is selected now.
        if (!fl || !fl.ok) {
            body.style.display = "none";
            if (!plRunning) {
                status.textContent = fl
                    ? `${fl.name}: ${fl.reason || "nothing to analyze"}.`
                    : "No floors to analyze yet.";
            }
            return;
        }
        if (!plRunning) status.textContent = plStatusText(fl);
        body.style.display = "";
        const seq = ++plRenderSeq;
        const im = await plLoadImage(plFloorImageName(fl.name));
        if (seq !== plRenderSeq || plFloor() !== fl) return;   // a newer render owns the canvas
        const g = fl.grid;
        const cv = document.getElementById("plCanvas");
        // Layout coordinates live in the map's fixed 2000 px-wide world (the
        // floor image is scaled to it: setupImageSize), not in image pixels.
        const W = 2000;
        const H = im && im.naturalWidth
            ? Math.round(W * im.naturalHeight / im.naturalWidth)
            : Math.ceil(Math.max(g.y0 + g.ny * g.step, ...fl.receivers.map(r => r.y)) + 40);
        cv.width = W;
        cv.height = Math.max(1, H);
        const ctx = cv.getContext("2d");
        ctx.fillStyle = "#fff";
        ctx.fillRect(0, 0, cv.width, cv.height);
        if (im) {
            ctx.drawImage(im, 0, 0, W, cv.height);
            ctx.fillStyle = "rgba(255,255,255,0.35)";
            ctx.fillRect(0, 0, W, cv.height);
        }
        // Heat cells: strong inside zones, faint outside.
        for (let j = 0; j < g.ny; j++) {
            for (let i = 0; i < g.nx; i++) {
                const c = j * g.nx + i;
                ctx.fillStyle = plColor(g.err[c], g.in_zone[c] ? 0.5 : 0.12);
                ctx.fillRect(g.x0 + i * g.step, g.y0 + j * g.step, g.step + 0.6, g.step + 0.6);
            }
        }
        const showZones = document.getElementById("plShowZones").checked;
        const byZone = {};
        fl.zones.forEach(z => { byZone[z.zone] = z; });
        ctx.lineWidth = 3;
        ctx.strokeStyle = "rgba(30,30,30,0.75)";
        fl.zone_rings.forEach(z => {
            ctx.beginPath();
            z.ring.forEach((p, i) => (i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])));
            ctx.closePath();
            ctx.stroke();
        });
        if (showZones) {
            ctx.font = "600 28px system-ui, sans-serif";
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            fl.zone_rings.forEach(z => {
                const cx = z.ring.reduce((a, p) => a + p[0], 0) / z.ring.length;
                const cy = z.ring.reduce((a, p) => a + p[1], 0) / z.ring.length;
                const st = byZone[z.name];
                const label = st ? `${z.name} · ${st.err_m.toFixed(1)} m` : z.name;
                const tw = ctx.measureText(label).width;
                ctx.fillStyle = "rgba(255,255,255,0.85)";
                ctx.fillRect(cx - tw / 2 - 8, cy - 20, tw + 16, 38);
                ctx.fillStyle = "#111";
                ctx.fillText(label, cx, cy);
            });
        }
        fl.receivers.forEach(r => {
            ctx.beginPath();
            ctx.arc(r.x, r.y, 14, 0, Math.PI * 2);
            ctx.fillStyle = r.offline ? "#fff" : "hsl(217, 85%, 47%)";
            ctx.fill();
            ctx.lineWidth = 5;
            ctx.strokeStyle = r.offline ? "hsl(217, 85%, 47%)" : "#fff";
            ctx.stroke();
        });
        if (document.getElementById("plShowPicks").checked) {
            fl.picks.forEach((p, i) => {
                ctx.save();
                ctx.translate(p.x, p.y);
                ctx.beginPath();
                for (let n = 0; n < 10; n++) {
                    const rad = n % 2 ? 17 : 40;
                    const a = -Math.PI / 2 + n * Math.PI / 5;
                    ctx.lineTo(Math.cos(a) * rad, Math.sin(a) * rad);
                }
                ctx.closePath();
                ctx.fillStyle = "hsl(45, 100%, 52%)";
                ctx.fill();
                ctx.lineWidth = 4;
                ctx.strokeStyle = "#111";
                ctx.stroke();
                ctx.fillStyle = "#111";
                ctx.font = "700 26px system-ui, sans-serif";
                ctx.textAlign = "center";
                ctx.textBaseline = "middle";
                ctx.fillText(String(i + 1), 0, 3);
                ctx.restore();
            });
        }

        document.getElementById("plPicks").innerHTML = fl.picks.map((p, i) =>
            `<div class="bps-pl-pick"><span class="num">${i + 1}</span><b>${escHtml(p.zone)}</b>`
            + `<b class="big">−${p.gain_pct.toFixed(0)} %</b>`
            + (i === 0 ? "Lowers" : "On top of #1, lowers")
            + ` the expected error where people spend time on this floor from ${p.weighted_err_before_m.toFixed(2)} m to ${p.weighted_err_after_m.toFixed(2)} m.`
            + ` In ${escHtml(p.zone)} itself: ${p.zone_err_before_m.toFixed(2)} → ${p.zone_err_after_m.toFixed(2)} m.`
            + (p.height_m !== null && p.height_m !== undefined ? ` Assumes a mount at ${p.height_m} m, like your other receivers.` : "")
            + `</div>`).join("")
            || '<p class="bps-pl-note">No spot would make a meaningful difference: coverage is already even.</p>';

        const rows = fl.zones.map(z => {
            const flapPct = z.visits ? Math.round(100 * z.flaps / z.visits) : null;
            return `<tr><td><span class="bps-pl-swatch" style="background:${plColor(z.err_m, 1)}"></span>${escHtml(z.zone)}</td>`
                + `<td class="num">${z.err_m.toFixed(2)} m</td>`
                + `<td class="num">${z.near_receivers}</td>`
                + `<td class="num">${z.avg_dist_m.toFixed(1)} m</td>`
                + `<td class="num">${plFmtH(z.dwell_h)}</td>`
                + `<td class="num">${z.visits ? `${z.flaps} of ${z.visits}` : "—"}${flapPct !== null && flapPct >= 40 && z.visits >= 5 ? ' <span class="bps-pl-tag">jumpy</span>' : ""}</td></tr>`;
        }).join("");
        document.getElementById("plZones").innerHTML =
            '<table class="bps-pl-table"><thead><tr><th>Zone</th>'
            + '<th title="Average expected position error inside the zone">Expected error</th>'
            + '<th title="Receivers within 6 m of the zone centre">Receivers ≤ 6 m</th>'
            + '<th title="Average distance from the zone centre to every receiver on the floor">Avg. distance</th>'
            + '<th title="Time the selected trackers were reported in the zone, from the position history">Time spent</th>'
            + '<th title="Visits shorter than a minute between two other zones: what position jitter looks like">Short visits</th></tr></thead>'
            + `<tbody>${rows}</tbody></table>`;

        const bounces = (fl.bounces || []).slice(0, 4);
        document.getElementById("plBounces").innerHTML = bounces.length
            ? "Most frequent jumps that came straight back: " + bounces.map(b =>
                `<b>${escHtml(b.from)} → ${escHtml(b.to)} → ${escHtml(b.from)}</b> (${b.n}×)`).join(", ")
              + ". A receiver near that boundary helps, and so does a zone boundary that doesn't run through a spot where someone sits."
            : "";
    }

    async function plRun() {
        const btn = document.getElementById("plRun");
        const status = document.getElementById("plStatus");
        clearTimeout(plTickTimer);
        const seq = ++plSeq;
        // Only the newest answer is used: stop waiting for an older one (the
        // server then drops it if it was still queued).
        if (plAbort) plAbort.abort();
        plAbort = typeof AbortController === "function" ? new AbortController() : null;
        plRunning = true;
        btn.disabled = true;
        status.textContent = "Analyzing… this takes a few seconds, longer on a big home.";
        const choice = plSavedChoice();
        const query = [];
        if (choice.off.length) query.push("exclude=" + encodeURIComponent(choice.off.join(",")));
        if (choice.on.length) query.push("include=" + encodeURIComponent(choice.on.join(",")));
        const url = "/api/bps/placement" + (query.length ? "?" + query.join("&") : "");
        let data = null;
        try {
            const res = await bpsFetch(url, plAbort ? { signal: plAbort.signal } : {});
            if (seq !== plSeq) return;
            if (bpsDenied(res)) {
                status.textContent = "Only Home Assistant administrators can run the placement analysis.";
                return;
            }
            if (!res.ok) throw new Error(String(res.status));
            data = await res.json();
        } catch (e) {
            if (seq === plSeq) status.textContent = "The analysis failed. See the Home Assistant log.";
            return;
        } finally {
            if (seq === plSeq) {
                btn.disabled = false;
                plRunning = false;
                plAbort = null;
            }
        }
        if (seq !== plSeq) return;
        plData = data;
        btn.textContent = "Re-analyze";
        const sel = document.getElementById("plFloor");
        const prev = sel.value;
        sel.innerHTML = plData.floors.map(f => `<option value="${escHtml(f.name)}">${escHtml(f.name)}</option>`).join("");
        if (plData.floors.some(f => f.name === prev)) sel.value = prev;
        else {
            const cur = plData.floors.find(f => sameFloorName(f.name, SelMapName));
            if (cur) sel.value = cur.name;
        }
        sel.style.display = plData.floors.length > 1 ? "" : "none";
        plRenderTrackers();
        plRender();
    }

    document.getElementById("plRun").addEventListener("click", plRun);
    document.getElementById("plFloor").addEventListener("change", plRender);
    document.getElementById("plShowPicks").addEventListener("change", plRender);
    document.getElementById("plShowZones").addEventListener("change", plRender);
    document.getElementById("plTrackers").addEventListener("change", (ev) => {
        if (!ev.target || !ev.target.matches("input[data-pl-tracker]")) return;
        plSaveChoice(ev.target.dataset.plTracker, ev.target.checked);
        clearTimeout(plTickTimer);
        plTickTimer = setTimeout(plRun, PL_TICK_DELAY_MS);
    });

    // Tab switching: show one panel at a time. The Map tab is active in the
    // markup so the canvas is visible (and sized) on load; the calibration
    // poll keeps running regardless of which tab is showing. The Robot survey
    // tab shows the Map section too (one canvas); body[data-tab] tells the CSS
    // which of the two it is.
    const tabButtons = document.querySelectorAll(".bps-tab");
    const tabPanels = document.querySelectorAll(".bps-tabpanel");
    tabButtons.forEach((btn) => {
        btn.addEventListener("click", () => {
            const name = btn.dataset.tab;
            const panel = name === "survey" ? "map" : name;
            tabButtons.forEach((b) => b.classList.toggle("active", b === btn));
            tabPanels.forEach((pnl) => pnl.classList.toggle("active", pnl.dataset.tabpanel === panel));
            document.body.dataset.tab = name;
            surveyOnTab(name);
            scheduleSidebarSync(); // sidebar becomes visible/hidden with the tab
            // Opening the Debugging tab re-checks the linking snapshot so its live
            // readings are current (they drift as devices move / go out of range).
            if (name === "debugging" && !scannerLinkingLoading) loadScannerLinking();
        });
    });

    // Cap the Zones & Receivers sidebar at the bottom of the viewport so a long
    // receiver list scrolls inside it instead of running off-screen. In the
    // stacked (narrow) layout the sidebar isn't sticky, so leave it uncapped.
    let sidebarRaf = null;
    // The survey panel takes the sidebar's place on the Robot survey tab and
    // gets the same cap.
    function syncSidebarHeight() {
        document.querySelectorAll(".bps-sidebar, .bps-survey-panel").forEach((sb) => {
            if (getComputedStyle(sb).position !== "sticky") {
                sb.style.maxHeight = "";
                return;
            }
            const top = sb.getBoundingClientRect().top;
            sb.style.maxHeight = Math.max(200, window.innerHeight - top - 12) + "px";
        });
    }
    function scheduleSidebarSync() {
        if (sidebarRaf) return;
        sidebarRaf = requestAnimationFrame(() => { sidebarRaf = null; syncSidebarHeight(); });
    }
    window.addEventListener("resize", scheduleSidebarSync);
    window.addEventListener("scroll", scheduleSidebarSync, { passive: true });
    syncSidebarHeight();

    // Light / dark theme toggle. The `dark` class on <html> and <body> drives
    // the CSS variable set; without it the light (:root) variables apply.
    const themeToggle = document.getElementById("themeToggle");
    function applyTheme(theme) {
        const dark = theme !== "light";
        document.documentElement.classList.toggle("dark", dark);
        document.body.classList.toggle("dark", dark);
        if (themeToggle) {
            themeToggle.textContent = dark ? "🌙" : "☀️";
            themeToggle.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
        }
    }
    applyTheme(localStorage.getItem("bpsTheme") || "dark");
    if (themeToggle) {
        themeToggle.addEventListener("click", () => {
            const next = document.documentElement.classList.contains("dark") ? "light" : "dark";
            localStorage.setItem("bpsTheme", next);
            applyTheme(next);
        });
    }

    // Help tooltips open downward by default (so ones near the top of the page
    // aren't clipped), but the Tracking / Calibration controls sit low in the
    // panel — a downward tip there runs off the bottom of the (often short)
    // sidebar viewport. On hover, measure the tip and flip it above the icon
    // when it wouldn't fit below. Measuring works while it's still hidden
    // (visibility:hidden keeps layout), so the decision is made before it shows.
    document.querySelectorAll(".tooltip").forEach(tt => {
        tt.addEventListener("mouseenter", () => {
            const tip = tt.querySelector(".tooltip-text");
            if (!tip) return;
            const icon = tt.getBoundingClientRect();
            const tipH = tip.getBoundingClientRect().height;
            tt.classList.toggle("flip-up", icon.bottom + tipH + 16 > window.innerHeight);
            // ...and keep it inside the viewport HORIZONTALLY. The tip is
            // centred on its icon and fixed-width, so an icon anywhere near
            // either edge pushes half the text out of the frame where it can't
            // be read (the history bar's sits at the far left of the panel).
            // Reset the shift before measuring, or each hover compounds the
            // last one.
            tip.style.transform = "translateX(-50%)";
            const box = tip.getBoundingClientRect();
            const margin = 8;
            let shift = 0;
            if (box.left < margin) shift = margin - box.left;
            else if (box.right > window.innerWidth - margin) {
                shift = (window.innerWidth - margin) - box.right;
            }
            if (shift) {
                tip.style.transform = `translateX(calc(-50% + ${Math.round(shift)}px))`;
            }
        });
    });

    // With a single configured floor there is nothing to choose: open it
    // right away. This must run LAST — drawElements touches state declared
    // throughout this closure, so everything has to be initialized first.
    if (tmpsaved) {
        const savedMaps = Array.from(mapSelector.options)
            .map(option => option.value)
            .filter(Boolean);
        if (savedMaps.length === 1) {
            mapSelector.value = savedMaps[0];
            await selectExistingMap(savedMaps[0]);
        }
    }

});
