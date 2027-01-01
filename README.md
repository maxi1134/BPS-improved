![BPS Logo](img/icon.png)

# BLE Positioning System (BPS) — enhanced fork

This is a fork of [**Hogster/BPS**](https://github.com/Hogster/BPS) that adds a
large set of features and fixes on top of the original.

**New here?** Read the upstream project first — this fork does not repeat it:

- [**Upstream README**](https://github.com/Hogster/BPS/blob/main/README.md) — what
  BPS is, how it trilaterates BLE distances into a position, and the Bermuda
  dependency.
- [**Upstream Wiki**](https://github.com/Hogster/BPS/wiki/) — the full setup
  walkthrough (placing receivers, defining zones, the Lovelace map card).

Everything in the upstream docs still applies. This README documents **only what
this fork changes or adds**.

Full credit for the original integration goes to [@Hogster](https://github.com/Hogster),
and to [@agittins](https://github.com/agittins) for [Bermuda](https://github.com/agittins/bermuda),
which BPS builds on.

---

## What this fork adds

Positioning & sensors
- [Nearest-zone sensor](#nearest-zone-sensor) — a room even when the fix is between zones.
- [Per-device grouping](#per-device-grouping) — each device's BPS sensors live under their own HA device, nested beneath its Bermuda tracker.
- [Positions stay on the map](#positions-stay-on-the-map) — no more fixes flung into walls or off the plan.
- [Away detection](#away-detection) — trackers disappear when nobody's home, instead of lingering forever.
- [Reliable across reboots](#reliable-across-reboots) — sensors come back on their own after a restart.

The setup panel
- [Modern, dark, zoomable panel](#modern-dark-zoomable-panel) — dark theme, zoom/pan, a distance grid, a zone-grouped sidebar.
- [Polygon zones](#polygon-zones) — any shape, not just rectangles.
- [Sub-zones](#sub-zones) — smaller areas (a couch, a bed, a desk) inside a zone, with their own sensor.
- [Zone colours](#zone-colours) — each zone tinted a unique colour with a matching name pill; pick or remove one per zone, or toggle all colours off.
- [Adjust zones](#adjust-zones) — one-click clean-up: square rooms, snap neighbours together, remove overlaps.
- [Pre-populated receiver picker](#pre-populated-receiver-picker) — pick receivers from a searchable list instead of typing names.
- [Offline receivers](#offline-receivers) — dead proxies are flagged red in the panel, updating live.
- [Debugging tab](#debugging-tab) — a live view of how every receiver and beacon links to Bermuda, to untangle naming mismatches and quiet nodes.
- [Only admins can change BPS](#only-admins-can-change-bps) — everyone can look at the map; only Home Assistant administrators can change it.
- [Floor plans stay private](#floor-plans-stay-private) — map images need a Home Assistant login, instead of sitting in `www` for anyone to fetch.
- [Rename a floor, or change its picture](#rename-a-floor-or-change-its-picture) — without deleting it and drawing it all again.

Accuracy
- [Receiver auto-calibration](#receiver-auto-calibration) — the probes calibrate each other, continuously.
- [Kalman position smoothing](#kalman-position-smoothing) — a motion-aware filter replaces the fixed moving average: less lag when walking, steadier when still.
- [Trilateration visualization](#trilateration-visualization) — see the distance circles that place each device.
- [Trace path](#trace-path) — replay the route a tracked device took during the session, faded by age.
- [Position history](#position-history) — scrub back through where a device has been, hours or days later, with a time slider and playback under the map.
- [Receiver distances](#receiver-distances) — measured vs real distance between every receiver pair, colour-coded on the map to spot bad values fast.
- [Receiver placement](#receiver-placement) — a heat map of where tracking is weakest, and the spots where one more receiver would help most.

The Lovelace card
- [Receivers on the map card](#receivers-on-the-map-card) — show your proxies, colored by online/offline status.

---

## Installation

Install this fork through HACS as a custom repository:

1. HACS → **Integrations** → ⋮ → **Custom repositories**.
2. Repository: `maxi1134/BPS-improved`, Category: `Integration`. Click **Add**.
3. Install **BLE Positioning System**, restart Home Assistant, then add the
   integration under **Settings → Devices & Services → Add Integration → BPS**.

Configure which Bluetooth devices to track through Bermuda, exactly as in the
upstream docs.

### Options

**Settings → Devices & Services → BLE Positioning System → Configure**. The
form shows the options by their keys:

- `show_sidebar_panel`: register the BPS panel in the sidebar.
- `update_interval` (seconds, 1–10, default 1): how often every tracker is
  re-solved. The default keeps the historical once-a-second cadence. With many
  trackers or receivers, a slower cadence (e.g. 3–5 s) lowers the load on Home
  Assistant. Positions then follow more slowly, and so do floor changes: a new
  floor has to lead for about five passes before BPS switches, so at 5 s a floor
  change takes about 25 s. While a robot survey runs from the panel (or the
  `bps.start_survey` action), BPS tracks every second whatever this says. A
  command-line survey (`bps_eval.py survey drive`) can't ask for that: it
  checks how often BPS updates the tag and refuses a dwell too short for it.

### SciPy dependency

This integration depends on SciPy, which requires native binary support.

- Supported: 64-bit Home Assistant installs (aarch64 / ARM64 or x86_64).
- Not supported: 32-bit systems (e.g. ARMv7).

Even on supported hardware, installation can fail inside the restricted Python
environment some HA installs use. If you hit that, run Home Assistant in a
container where you control the Python environment.

---

## Nearest-zone sensor

Each tracked device already exposes `sensor.<device>_bps_floor` and
`sensor.<device>_bps_zone`. This fork adds a third:

- **`sensor.<device>_bps_nearest_zone`** — always the *closest* zone on the
  device's floor. Inside a zone it matches `_bps_zone`; it reads `unknown` when
  the device is out of range (no receiver currently measures a distance to it),
  or when the elected floor has no zones.

The two zone sensors differ in how they handle a device that leaves:
`_bps_nearest_zone` drops to `unknown` as soon as the device goes out of range
(within ~30 s — Bermuda's distance timeout), a clean "which room is this person
in, or is nobody home" signal to automate on. `_bps_zone` (and `_bps_floor`)
instead **keep their last value** through a grace period, so a brief detection
gap doesn't blink someone out of their room — see [Away detection](#away-detection).

(While the device is in range, a fix that lands between rooms is snapped back
into the nearest zone before it's published — see [Positions stay on the
map](#positions-stay-on-the-map) — so `_bps_zone` no longer flickers to
`unknown` from trilateration jitter.)

## Per-device grouping

Every tracked device's BPS sensors — `_bps_zone`, `_bps_floor`,
`_bps_nearest_zone`, and `_bps_sub_zone` — are grouped under **their own Home
Assistant device**, named `<device> (BPS)`, instead of piling into one shared
list. That BPS device is **nested under the matching Bermuda tracker device**
(its `via_device_id` on Home Assistant 2026.8 and later, `via_device` before
that), so a device's positioning sensors sit alongside the rest of its entities.

![The BPS integration page: one "(BPS)" device per tracked device, each holding that device's four positioning sensors](img/screenshots/per-device-grouping.png)

Only genuine Bermuda trackers get BPS sensors: entities from other integrations
that merely expose a `_distance_to_*` sensor (for example an mmWave presence
sensor's `_distance_to_detection_object`) are no longer mistaken for trackers.

## Positions stay on the map

Noisy BLE readings used to let the solver place a device far outside the floor
plan, or in the dead space between rooms. This fork constrains positioning in
two ways:

- The trilateration solver is **bounded to the floor** (the extent of its
  receivers and zones), so a fix can never leave the map — when an
  unconstrained solve would escape, the result lands on the boundary instead.
- A fix that still sits outside every zone is **snapped to the nearest point of
  the nearest zone** before it's published.

The map card, `/api/bps/cords`, and the zone sensors all see the same corrected
position.

## Away detection

Previously a person who left home stayed frozen on the map at their last
position indefinitely, with the zone and floor sensors stuck at their last
values.

Now a tracker that **no receiver has detected for 5 minutes** disappears from
the map, and its `_bps_zone`, `_bps_floor` and `_bps_nearest_zone` sensors go
to `unknown`. It reappears on the first fix once it's back in range. Tune the
grace period with a top-level `"position_timeout"` (seconds) in `bpsdata.txt`.

(For a faster "out of range" signal, `_bps_nearest_zone` already reacts within
~30 s — Bermuda's own distance timeout — while the map position keeps the
5-minute grace so brief detection gaps don't blink people off the map.)

## Reliable across reboots

BPS used to stop producing data after a full restart until you manually
reloaded the integration. The sensors are now recreated correctly on boot even
when their registry entries survived an unclean shutdown, and BPS cancels its
background tasks promptly at shutdown so restarts stay clean.

---

## Modern, dark, zoomable panel

![The Map & Setup tab: dark theme, grouped toolbar, tracking bar, zoomable map, and the zone-grouped sidebar](img/screenshots/panel-map-tab.png)

The BPS side panel was reworked into a modern, dark-themed layout split across
three tabs — **Map & Setup** (the floor plan, tools, and tracking), **Receiver
Calibration** (the matrix, on its own tab so it no longer crowds the setup
page), and **[Debugging](#debugging-tab)** (the full receiver-to-Bermuda linking
picture). The map itself is interactive:

- **Zoom** with the mouse wheel (cursor-centered, 1×–8×) and **pan** by
  dragging. A **Reset view** button sits in the lower-left corner. Zooming and
  panning never change your placed coordinates — it's purely a view.
- **Distance grid** overlay (toggle in the toolbar), spaced from the floor's
  calibration scale, in **meters or feet**. Grid labels stay pinned to the
  visible edges and readable at any zoom.
- **Zones & Receivers sidebar** replaces the old floating list: one section per
  zone, with the receivers that physically sit inside each zone listed under it,
  plus a delete button on every row.
- If you have a **single floor**, the panel opens straight onto it. The **Select
  existing** floor dropdown lists floors by their **name**, not the image
  filename.
- **Zone names** are centered in their room. **Receiver names are hidden by
  default** so they can't pile up on top of one another — hover a receiver's icon
  (or its row in the Zones & Receivers sidebar), or focus it, to reveal its full
  name.

![The panel with receiver names decluttered: only the hovered receiver (bermuda_workshop_wall_probe) shows its name, while every other beacon icon stays label-free](img/screenshots/declutered_view_example.png)

### Moving and focusing receivers

- A **Move receivers** toggle (off by default) controls dragging. With it on,
  drag a receiver to reposition it, then **Save Floor Plan**. With it off,
  dragging pans the map.
- With Move off, **clicking a receiver focuses it** — only that receiver, its
  distance circle, and the tracked device stay on the map, so you can study one
  receiver's contribution. Click it again, or click empty space, to show
  everything.
- You can also **click a receiver's row in the Zones & Receivers sidebar** to
  focus it — the same effect as clicking its icon. The focused row is
  highlighted, and clicking it again clears the focus.

![Zoomed and panned in with one receiver focused — only its distance circle is drawn](img/screenshots/receiver-focus.png)

### Offline receivers

A receiver the system can't currently reach is flagged **in red** in the panel:
its **Zones & Receivers row** and its **map label** read `(Offline) <name>`, and
— when distance circles are off — the **beacon icon itself turns red**. The
markers refresh live, without reloading the panel.

![Two offline receivers on the panel map: red (Offline) labels and red beacon icons, while the working receivers stay black](img/screenshots/offline-receivers.png)

"Offline" here means the proxy is actually down, not merely that no tracked
device is near it: the panel uses the same automatic tiers as the
[map card](#receivers-on-the-map-card) — Bermuda scanner liveness, then a
`connectivity` status sensor, then the proxy's Home Assistant device
availability — so a probe that drops off the map only because everyone left the
house is *not* flagged.

### Light or dark theme

The panel opens in dark mode, but a **theme toggle** (🌙 / ☀️) at the right of
the tab bar flips the whole panel — map, sidebar, toolbar, and the calibration
matrix — between dark and light. Your choice is remembered across reloads.

![The Map & Setup tab in light theme, tracking a device in the Salon](img/screenshots/light-theme-example-panel-map-tab.png)

### Ultrawide layouts

The panel uses the full width of the window at every resolution. On a very wide
screen (32:9 and similar) it goes a step further and reflows into three
columns — the Floor, Tools, and Tracking cards stacked on the left, the map
enlarged in the center, and the Zones & Receivers list on the right — so nothing
is cramped and the map gets the space it deserves.

![The panel on a 32:9 ultrawide display: setup stacked on the left, an enlarged map in the center, and the zones sidebar on the right](img/screenshots/ultrawide-demo.png)

### Only admins can change BPS

Everyone in my house can open the BPS panel and the map card, and that's the point: they're there to see where things are. Changing BPS is another story. Up to 2.2.2, any Home Assistant account could save the floor plan, upload maps and tracker icons, tune a tracker, run calibration or clear the position history, not just the administrators.

Now all of that is for Home Assistant administrators only. Anyone else still sees everything (the map, the history, the Debugging tab), with a **View only** note under the tabs, and if they try to change something the panel tells them why it didn't stick. The one exception is the robot survey: anyone can **Stop** a run or send the robot home, because stopping a robot shouldn't need an admin.

Tracker icon uploads also take images only now (PNG, JPEG, WebP or SVG, up to 5 MB). Home Assistant serves them to anyone from `/local/bps_icons/`, so a web page had no business landing there. If you ran 2.2.2 or earlier with non-admin accounts in your Home Assistant, have a quick look in `config/www/bps_icons` for files you didn't put there: the old upload took anything.

### Floor plans stay private

A floor plan is a picture of the inside of my home, and up to 2.2.3 BPS kept it in `config/www/bps_maps`. Home Assistant serves everything in `www` at `/local/` to anyone who can reach it, no login needed, and the file is simply named after the floor. So `/local/bps_maps/Main floor.png` was one lucky guess away.

The images now live in `config/bps_maps`, which Home Assistant doesn't serve. The panel and the map card fetch them with your login, from `/api/bps/map/<file>`.

There's nothing to do on your side:

- When 2.2.4 starts, BPS moves your images out of `www/bps_maps` and removes the folder once it's empty. It checks again on every start, so an image restored from an old backup gets moved too.
- It never overwrites an image. If `config/bps_maps` already holds a different picture under the same name, the old copy stays where it is (still public) and the log says so, so you can decide which one is right.
- Anything else left in `www/bps_maps` gets named in the log, because it's still public there. The same goes for a `www/bps_maps` you linked to `config/bps_maps` yourself: BPS leaves that link alone, but your floor plans stay public through it.
- A map card whose `image:` still points at `/local/bps_maps/<file>` keeps working: the card loads that file from its new home.

One thing stops working on purpose: anything outside BPS that linked to `/local/bps_maps/<file>` directly, like a picture-elements card.

Tracker icons stay in `config/www/bps_icons` for now. They're generic pictures, not a map of your home.

This is a port of [Hogster/BPS#58](https://github.com/Hogster/BPS/pull/58) from upstream BPS.

### Rename a floor, or change its picture

I named my first floor "Home" back when it was the only one. Then a second floor came along, and there was no way to rename the first: the name is how BPS finds everything about a floor, so the only way out was deleting it and drawing it all again. Same story for a sharper floor plan picture. [CeuseFoneb asked for both in #134](https://github.com/maxi1134/BPS-improved/issues/134).

Open a saved floor and there are two buttons under its name now.

#### 1: Rename…

Type the new name and hit **Rename**. BPS takes along everything it keeps under the old one:

| What | Where it lives |
|---|---|
| The picture | `config/bps_maps/<name>.<ext>` |
| Receivers, zones, sub-zones, scale | the layout |
| Calibration (its solves, the corrections it applied) | the calibration state |
| Robot survey (line-up, plan, runs, places switched off) | the survey's state |
| Robot calibration (stops, Undo, the tag's trim) | its own state |
| Position history | every day's file, rewritten |

The new name can be 60 characters at most, with none of `/ \ : * ? " < > |`, no line break and no dot at either end, because it becomes the picture's file name. Changing only the case ("ground" to "Ground") works too.

Two things outside BPS keep the old name, so update them yourself:

- a map card's `floor:` option, or its `map_file:` / `image:` if you set one (the picture has the new name too)
- automations that compare a tracker's `sensor.<tracker>_bps_floor` with the old name

If the panel is open somewhere else too (a wall tablet, say), reload it there: it still has the old name, and BPS refuses its next **Save** rather than write the old name back. That holds across a restart, and while the rename runs, the map tab waits for it.

BPS won't rename while a robot survey runs, a calibration run is sampling or robot calibration is checking, and it asks you to save (or drop) unsaved edits first. The name box is read-only for a saved floor now: typing there used to start an empty copy of the floor on the next edit.

The rename started from upstream BPS 0.4.2 ([Hogster/BPS#64](https://github.com/Hogster/BPS/pull/64)), which moves the picture, the layout and the calibration; this fork keeps a lot more under a floor's name.

#### 2: Change picture…

Pick the new picture. BPS shows it under the floor's receivers and zones before anything changes, and **✓ Keep this picture** or **✕ Cancel** decides.

Receivers and zones are kept in a frame 2000 px wide laid over the picture, so a picture of the same plan at another size (a sharper export, say) lines up as before. When the new one has another shape, the panel says so: the receivers and zones keep their place from its top-left corner, so check they still sit where they should. A plan that's cropped, extended or shifted needs its receivers and zones moved by hand.

The old file goes, even under another extension (a .png replaced by a .jpg), and the floor keeps its name. A map card whose `map_file:` still names the old file finds the new one.

Voila!

The floor list also shows every kind of picture an upload takes now. A `.gif` or `.svg` floor plan used to save fine and then never show up in the list. When a floor has two pictures on disk (saved once as a `.jfif`, say, then again as a `.jpg`), the list shows the newest, and **Change picture…** clears out the other. So does **Delete Floor**.

## Polygon zones

Zones are no longer limited to rectangles. When drawing a zone:

- **Click the floor plan to place each corner**, one by one — any shape with
  three or more corners, including L-shaped rooms.
- **Drag a corner** to adjust it, or **drag inside the zone** to move the whole
  shape. Dragging is clamped so a corner can never end up off-screen (the old
  trap where an off-canvas handle became ungrabbable).
- **Right-click a corner to delete it** (right-clicking empty space removes the
  last corner you placed); deleting the last remaining corner cancels the shape.
  A zone needs at least three corners to be saved.

Zones drawn with the old rectangle tool keep working unchanged.

**Editing a saved zone:** click the ✎ pencil next to a zone in the **Zones &
Receivers** sidebar to reopen it in the editor — drag its corners, drag the whole
shape, add or right-click-delete corners, then **Save Zone**.

## Sub-zones

Sub-zones are smaller polygons drawn **inside** a zone — a couch, a bed, a desk,
a reading nook — for when "which room" isn't precise enough.

![Sub-zones drawn inside zones — a Bed in the Bedroom, plus Desktop and Television areas — each in its own color](img/screenshots/sub-zones.png)

- Click **Draw Sub-Zone**, then click inside the zone you want it in (that becomes
  its **parent**) and place corners just like a zone. Every corner is **kept inside
  the parent zone**, and each sub-zone is drawn in its own shade of the parent's
  colour (see [Zone colours](#zone-colours)). Sub-zones are editable the same way
  zones are (✎ pencil in the sidebar).
- Sub-zones are listed under their parent in the sidebar, each with edit and delete
  buttons; deleting a zone removes its sub-zones with it.
- Each tracked device gets a **`sensor.<device>_bps_sub_zone`** entity whose state
  is the sub-zone it is currently in (`unknown` when in none), with a
  **`parent_zone`** attribute naming the enclosing zone.
- The Lovelace map card can draw sub-zones too — enable **Show sub-zones**
  (`show_sub_zones: true`) in the card config.

## Zone colours

Every zone is tinted its own colour on the panel map — a light translucent fill
with a solid **black outline** — and the room name sits in a **colour pill** (the
zone's colour at full opacity, black text) so it stays legible over any fill.
Colours are assigned automatically, so no two zones look alike.

![A floor plan with every zone in a distinct translucent colour, room names in matching colour pills, and sub-zones (Bed, Desktop, Television) drawn as darker shades of their parent zone](img/screenshots/colored_zone_demo.png)

- **Sub-zones** are drawn in **shades of their parent zone's colour**, each sibling
  a distinct shade, so you can tell them apart while still reading them as "part of
  that room."
- **Pick a colour** for any zone from the swatch beside it in the **Zones &
  Receivers** sidebar, or **remove** a zone's colour to leave it plain.
- The sidebar's zone headers are tinted to match the map.
- A **`Colours: on` / `Colours: off`** button in the sidebar header hides or
  restores every zone colour at once, for when you want a plain map.

Colouring is purely cosmetic — it never changes zone geometry or any sensor.

## Adjust zones

Hand-drawn rooms rarely line up: walls overlap a little, corners miss by a few
centimetres, and rooms meant to be square aren't quite. Two buttons clean this
up — **Adjust Zones** for the main rooms and **Adjust Sub-zones** for the areas
inside them — each with its own preview, so the two are never actuated at once.

**Adjust Zones** squares rooms that are already nearly rectangular, snaps
neighbours so they share edges (both at shared corners and where a corner meets
the middle of a wall), and removes overlaps.

![Before: adjacent rooms with small gaps and overlaps between them](img/screenshots/pre_adjusted_map.png)

Clicking **Adjust Zones** draws the proposal as a **green dashed overlay** on top
of your current zones, with a control bar — a **Snap** slider (how large a
gap/overlap to close, in cm), a **Square rooms** toggle, and **Cancel** /
**Apply** — plus a summary of what changed. Moving the slider re-previews live.

![The Adjust Zones preview: current zones in red, the proposed clean-up in green dashed, and the control bar with the Snap slider and Apply](img/screenshots/adjusted_function.png)

**Apply** writes the proposal into the floor; nothing is persisted until you
click **Save Floor Plan** (reloading discards it).

![After: the same floor with rooms squared and sharing clean edges](img/screenshots/adjusted_map.png)

It is deliberately **conservative**: only rooms already close to rectangular are
squared (L-shaped and diagonal rooms are left alone), only gaps small enough to
be drawing slop are closed (a real gap — say, to a closet — is kept), and it
never invents area. Contested overlaps go to the larger room. If a result isn't
what you want, **Cancel** and lower the Snap tolerance.

**Adjust Sub-zones** does the same for the smaller areas, one parent room at a
time: it squares each sub-zone, snaps it to its parent's walls and to its
siblings, removes overlaps between siblings, and clamps each one inside its
parent. Run it after adjusting zones if a room moved and left a sub-zone poking
out.

## Pre-populated receiver picker

Placing a receiver no longer means typing its Bermuda scanner name from memory.
You now pick it from a **searchable dropdown of every receiver Bermuda currently
reports** (derived from the `sensor.*_distance_to_*` entities) — type to filter
the list — with a "Custom name…" option for receivers Bermuda hasn't seen yet.

Receivers already placed on **any** floor are hidden from the list — a receiver
belongs to exactly one floor, and placing the same one on several floors would
make those floors compete for the tracker.

![Placing a receiver: pick its name from the list of receivers Bermuda reports](img/screenshots/receiver-picker.png)

## Debugging tab

A third panel tab, **Debugging**, shows the full picture of how BPS is wired to
Bermuda right now — the tool to reach for when a device won't place or a receiver
seems ignored. It's a live snapshot; press **Refresh** to re-check. It has two
sub-tabs, both laid out as tables.

**Receivers** lists every placed receiver with its floor, a status chip
(**Live** / **No reading** / **Unmatched**), its hardware token, and the per-device
Bermuda distance sensors feeding it. Each sensor is a pill showing the device and
its current reading, coloured by state:

- **green** — a live distance,
- **amber** — matched but no value right now (usually just no recent BLE contact),
- **bright orange-red** — `unavailable` (the entity is actually gone).

A summary counts Live / No reading / Unmatched, and a second table lists scanners
that carry distance sensors but aren't placed on any floor. Together this makes it
easy to tell a real naming mismatch (**Unmatched** — no distance sensor carries
that name) apart from a receiver that's linked correctly but simply quiet
(**No reading**).

![The Debugging tab's Receivers view: a table of placed receivers with Live/No reading status chips and per-device distance pills — green for live readings, amber for unknown, bright orange-red for unavailable](img/screenshots/receivers_debug.png)

**Beacons** is the inverse view: one row per tracked device (beacon), with the
receivers currently detecting it listed **closest first** as distance pills.
Beacons that nothing detects sort to the top with a **None** status, so a device
that's dropped off the system stands out at a glance.

![The Debugging tab's Beacons view: one row per tracked device with a Detected/None status, a receiver count, and the detecting receivers as distance pills ordered closest first](img/screenshots/beacons_debuging.png)

(The Map & Setup tab keeps a compact heads-up of any receivers that are linked but
not reporting right now; the Debugging tab is where the full per-entity detail
lives.)

---

## Receiver auto-calibration

BLE distance estimates vary per receiver (antenna, enclosure, mounting, TX
power). This fork can measure and correct that automatically — the same idea as
ESPresense-companion's node calibration, but with zero manual configuration.

The receivers calibrate **each other**: every probe advertises an iBeacon, so
its siblings range it, and comparing those probe-to-probe distances against the
receivers' placed positions reveals each receiver's error.

### Prerequisite: make each probe advertise

Add one block to your ESPHome proxies. The whole fleet shares the UUID; make the
`minor` unique per probe (deriving it from the static IP's last octet needs no
per-device edits):

```yaml
esp32_ble_beacon:
  type: iBeacon
  uuid: fde3b150-2f64-43ba-aee9-867f75ee4a6f
  major: 1
  minor: ${ static_ip.split('.')[3] | int }
  min_interval: 500ms
  max_interval: 1000ms
```

Nothing needs to be set up in Bermuda — BPS reads the probe-to-probe
measurements through the `bermuda.dump_devices` service.

### Running it

In the panel's **Receiver Calibration** section, select a floor and start a run
(10 minutes is a good default). The result is a matrix: rows transmit, columns
receive; **blue cells measure short, red cells measure long**. Through-wall
pairs showing red is expected — walls only lengthen BLE estimates, and the fit
accounts for that by trusting each receiver's cleanest paths and the wall-free
difference between the two directions of every pair. Receivers flagged ⚠ got an
aggressive correction or had too few usable pairs (typically no line of sight to
any sibling) — verify their placement before applying.

![The Receiver Calibration tab: the auto-calibration switch and the full matrix — rows transmit, columns receive; blue measures short, red measures long](img/screenshots/panel-calibration-tab.png)

**Apply corrections** stores a per-receiver factor in `bpsdata.txt`, and the
backend multiplies every distance that receiver reports from then on. Because
Bermuda's path-loss model is exponential, this is exactly equivalent to a
per-scanner RSSI offset — and the result lists the equivalent Bermuda
"Calibration 2" `rssi_offset` per scanner if you'd rather calibrate at the
source. Corrections are **relative** (normalized so they never rescale all
distances at once); the absolute scale stays with Bermuda's own
`ref_power`/`attenuation`. **Reset corrections** removes them.

The matrix is the last run's report, and it stays on screen after a reset. Its
last two columns tell the two apart: **solved correction** is what that run came
up with, **in use now** is what BPS multiplies by today (*none* after a reset).

### Auto calibration

Toggle **Auto calibration** and it runs permanently: sampling every 30 seconds
into a rolling ~6-hour window, re-solving every 15 minutes for every floor, and
re-applying corrections whenever they shift by more than 1%. It keeps adapting
as the environment changes (furniture moves, a probe is swapped, a door stays
open). The toggle is stored in `bpsdata.txt` (alongside the corrections), while the
latest solve and the rolling sample window are persisted separately in
`bps_calibration_state.json`. So after a restart the toggle sticks, the matrix
reappears immediately, and the window resumes warm instead of rebuilding from
zero.

Got a Roborock? Since 2.7.0 its survey runs calibrate BPS too, with auto
calibration on or off: see [Let the runs calibrate BPS](#7-let-the-runs-calibrate-bps).

## Receiver placement

Once calibration has run, the remaining levers are physical: where the
receivers sit, and how many there are. The **Receiver placement** card on the
Receiver Calibration tab shows both. Press **Analyze** and you get:

- a **heat map** of the expected position error across each floor, green where
  BPS can pin someone down and red where it can't;
- the **one or two spots** (the stars) where one more receiver would lower the
  error most *where people actually spend their time*, with how much it helps;
- the **zones, worst first**, with the receivers near each one, the time spent
  there and the short visits (under a minute, between two other zones), plus
  the jumps that went straight back (A → B → A), which is what position jitter
  looks like.

How it's worked out (adapted from upstream Hogster/BPS's placement advisor):

- **Distance.** A distance estimate is off by a roughly fixed fraction of the
  distance. How big that fraction is comes from your own calibration pairs, and
  a receiver whose pairs are worse than the rest counts for less.
- **Height.** Bermuda measures the slant distance and BPS removes the vertical
  leg, so a receiver well above or below the tracker says little about where
  it is when it's close. Each tracker is evaluated at its own height.
- **Geometry.** Receivers need to surround you, not just be close: three in a
  row on one side give a poor fix. Distance, number and spread fold into one
  expected error (the Cramér-Rao bound).
- **Time spent.** Each spot is weighted by how long the trackers spent near it,
  from the [position history](#position-history). Untick a tag that isn't a
  person, such as one riding a robot vacuum; the robot survey's tag starts out
  unticked. Bermuda's `_unfiltered` twins are left out unless you tick them,
  so a tag isn't counted twice. Every zone keeps
  a small minimum weight.
- **Suggestions** stay at least 1.5 m from every receiver and from each other:
  two receivers side by side hear the same reflections.

The map sees coverage, not reflections. In a well-covered home most of the
error left is a reflection that misleads one receiver at one spot, which no
map can predict, so trust the big picture and the relative gain more than the
exact metres. Only administrators can run it, and it changes nothing.

## Kalman position smoothing

Published positions used to be smoothed with a fixed 3-sample moving average —
every fix weighted equally, so the map always trailed a walking person by the
same lag, still or moving. That average is replaced by a **constant-velocity
Kalman filter** (the same family of filtering ESPresense and other BLE
positioning projects apply to their signals, applied here at the position
level, since Bermuda already smooths the distances BPS reads):

- The filter carries a velocity estimate, so while you walk it **predicts along
  your motion** instead of dragging behind the average of old fixes — and while
  you're still it trusts its accumulated estimate and **damps jitter harder**
  than a 3-sample mean ever could.
- Its noise model is defined in **metres** and converted through each floor's
  scale, so smoothing behaves identically on floor plans of any resolution.
- The state resets whenever the tracker changes floors, goes out of range, or
  is pruned — no ghost velocity carrying over from before an absence.

The spike gate feeding the solver got smarter too: a receiver whose distance
jumped since the last update used to be **discarded outright** (a hard 50%
cut-off), which could starve the solver below the three receivers it needs —
precisely while you were walking, when every distance legitimately changes.
Spiky readings are now **down-weighted instead of dropped**: the solver keeps
every receiver, trusting sudden jumps proportionally less.

## Trilateration visualization

During tracking, a **Distance circles** toggle draws each receiver's measured
distance as a circle around it — the tracked device sits where the circles
intersect, which makes the trilateration (and any mis-calibrated receiver)
visible at a glance.

- Each receiver's **icon takes the color of its circle**, so you can tell which
  circle belongs to which receiver even when they overlap.
- Each receiver carries a **pill showing the measured distance** (in the grid's
  unit — meters or feet).
- The circles and distances are the **exact radii the solver used**, including
  any calibration corrections — not a separate estimate.

![Distance circles during tracking: each receiver's circle and distance pill in its own color](img/screenshots/distance-circles.png)

## Trace path

A second tracking toggle, **Trace path**, draws the route the tracked device
has taken since the session started — handy for judging how stable and
responsive the positioning really is (does the path hug the hallway, or
zig-zag through walls?).

- The path **fades with age**: the newest stretch is brightest, so the
  direction of travel reads at a glance. A dot marks where the session began.
- It draws **on top of everything** — distance circles included — so it stays
  visible with both debugging overlays on.
- Fixes are recorded for the whole session even while the toggle is off, so
  flipping it on mid-session shows the full route so far. Starting a new
  session clears the previous trace.
- Only fixes belonging to the floor on screen are drawn; a stretch spent on
  another floor breaks the line instead of connecting through it.

Like Distance circles, the toggle appears only during an active tracking
session, is **off by default**, and remembers its state.

It makes the value of clean distance data obvious. Below is the **same ankle
beacon** tracked at once on Bermuda's **unfiltered** vs **filtered** distance:
the unfiltered feed (`…_unfiltered`, centre) smears into a jittering tangle
that never settles, while the filtered feed (lower-right) holds a stable,
accurate fix — a stark reminder to track the filtered distance, and to keep
receivers well calibrated (see [Receiver distances](#receiver-distances)).

![The same ankle beacon tracked on unfiltered vs filtered Bermuda distance: the unfiltered trace is a chaotic tangle in the centre of the floor while the filtered position is a single stable fix at lower-right](img/screenshots/filtered_unfiltered_difference.png)

## Position history

Trace path only knows the tab you have open. **Position history** is the
recorded version: BPS keeps every fix it publishes, so you can come back hours
or days later and ask *where was this device at 3 pm?*

The scrubber sits **under the map**, shown by default — the **History** toggle
in the Tracking column hides it (and its trail) when it is in the way:

- **Device** and **how far back** to load, then drag the **slider** to move
  through the recording. The trail is solid up to the marker and a faint dashed
  ghost beyond it, so the moment you are looking at is unmistakable.
- The **room band** under the slider shows which room the device was in across
  the whole window, in each zone's own map colour. Rooms it was never in take no
  space, so a glance answers "when was it in the kitchen?" — hover to read a
  moment off, click to jump there. A stretch where nothing was recorded is drawn
  as a hole and reads as *not recorded* rather than guessing the last room.
- **Click a device** — in the tracked-device list, or its beacon on the map —
  and the scrubber follows it, so the trail on screen belongs to the device you
  just clicked. It works the other way too: picking a device in the scrubber
  highlights it in the list.
- The **time picker** jumps straight to a moment and reloads the window
  *centred* on it — the point of it is to see the movement **around** that time,
  not just the instant.
- **▶** replays forward on its own at 1× to 600×; **Live** jumps back to now and
  keeps following.
- Off-floor stretches are excluded and the status line says so, exactly like
  Trace path — the coordinates are real, they just aren't for the map on screen.

**How long is kept** is set by *Position history* in the Tracking column
(off, 1 hour … 7 days; 6 hours by default), and **Clear** forgets everything
immediately.

Some deliberate choices worth knowing:

- The record is **BPS's own**, under `config/.storage/bps_history/`, not the
  Home Assistant recorder. The recorder purges in whole days for the whole
  database, which cannot express "keep six hours of this"; and at roughly one
  fix per second per device it would add tens of megabytes a day to your
  database for data only this map can use.
- Positions are stored in **metres on their floor**, not pixels. Re-export a
  floor plan at a different resolution and the past still lands where it
  actually happened.
- It is **not** in `www/`, so it is never served to anyone who guesses a URL.
- Points are only kept when the device actually moved (or every 30 s as a
  heartbeat), so a phone sitting on a table costs about 120 points an hour, not
  3600.
- Breaks are recorded as breaks: a floor change, a restart, or a device that
  went missing for a while starts a new line instead of drawing a straight
  segment across the gap.

## Receiver distances

A **Receiver distances** toggle in the Tracking column draws a line between
every pair of receivers that measure each other, straight on the floor plan.
**Hover a line (or a receiver)** to read a pill with **`measured (real)`** — the
distance the receivers measure between themselves (after calibration
corrections) next to the true map distance between their placed positions. The
pills stay hidden until you hover so a dense floor's colour map stays readable;
the lines themselves are the at-a-glance signal. While you hover, every **other**
line dims to 10% so the one path (a hovered line, or all of a hovered receiver's
links) stands out of the mesh.

- Lines take the **calibration table's colour code**: green measures
  accurately, red measures long, blue measures short — a mis-behaving receiver
  stands out at a glance. A two-way link is coloured by its **worse
  direction**, so a receiver that only transmits badly can't average itself
  green. A **legend** overlaid on the map's top-left spells the gradient out.
- A **grey dashed line** means one of its receivers was moved after the last
  solve: the old judgement would be meaningless over the new geometry, so the
  pill switches to the live map distance and asks for a recalibration instead.
- A **Closest selector** next to the toggle limits how many lines each
  receiver contributes (its 1–5 nearest neighbours by map distance, or all
  links) — on a dense floor the full mesh is a lot of lines.
- A **colour selector** filters by calibration result: show only the accurate
  (green), too-short (blue), or too-long (red) links, or every off-colour one
  (red **and** blue together) to see just the receivers that need attention.
- A **distance selector** switches the detected distance between **Calibrated**
  (after the per-receiver correction — the residual error) and **Raw** (the
  uncorrected reading — the sensor's own error). It drives both the pill value
  and the line colour, so flipping it shows exactly what calibration is doing:
  a link that's red raw and green calibrated is one the correction fixed.
- **Click a receiver** to declutter: only that receiver and the lines to the
  receivers it exchanges measurements with stay visible. Click a neighbour to
  move the focus there; click the focused receiver again (or empty space) to
  show everything.
- **Click a line or its distance pill** to isolate that single link — it's
  drawn highlighted and every other line is hidden, so you can read one pair
  without the surrounding mesh. Click it again, or an empty spot, to show all.
- The values come from the **latest calibration solve** for the floor (run one
  from the Calibration tab, or leave auto calibration on to keep them fresh);
  distances honour the grid's unit (meters or feet), and the pills stay a fixed
  on-screen size while you zoom, like every other distance pill.
- Unlike the two toggles above it needs **no active tracking session**; it is
  off by default and remembers its state.

## Receiver mount heights

BLE distances are **slant ranges** — the straight line through the air — but
the map is flat. That mismatch costs accuracy twice:

- **In calibration:** two receivers 3 m apart on the map, one on a shelf at
  0.3 m and one on the ceiling at 2.2 m, are really **3.55 m** apart. Judged
  against the flat 3 m, that pair reads "18% long" and the fit bakes the
  phantom error into the receivers' corrections — shrinking **all** their
  distances during tracking.
- **In tracking:** a ceiling probe at 2.5 m reading 1.6 m to the person right
  below it is really ~0.6 m away horizontally (with the beacon carried at
  ~1 m). The inflated circle drags the fix toward nowhere — and it's worst on
  the **nearest** receivers, exactly the ones the solver trusts most.

Setting a receiver's **mount height** fixes both. Enter it when placing the
receiver, or later via the **ruler button on its sidebar row** (the current
value shows as a badge; leave it empty to keep the old flat behaviour):

- Calibration judges each pair against the **true 3D distance** — heights
  apply when **both** receivers in a pair have one. The Receiver-distances
  overlay uses the same 3D truth, so changing a height flags its links to
  other height-set receivers grey ("recalibrate") just like moving the
  receiver would.
- During tracking the vertical leg is removed from every reading
  (`horizontal = √(slant² − Δz²)`) before trilateration, assuming trackers are
  carried ~1 m above the floor (override with a top-level `"tracker_height"`
  in `bpsdata.txt`, 0–5 m — e.g. `0.3` if you mostly track a pet; values
  outside that range fall back to the 1 m default).
- The **floor election is untouched** — it still compares the calibrated
  slant ranges, because "which receiver is nearest" must be judged before any
  floor-specific geometry can be assumed.
- Alongside this, the solver's inverse-square distance weighting now caps the
  influence of readings **under 0.5 m** (they are all equally "right here"):
  previously a spuriously tiny reading could single-handedly own the fix by
  a million-fold weight. This applies to every setup, heights or not.

**Recalibrate after setting or changing heights**: existing corrections were
learned against the flat distances and would double-correct otherwise. (The
panel reminds you, and blocks a calibration Apply while unsaved layout edits
are pending.)

## Measuring accuracy with a robot vacuum

Every accuracy number BPS ever gave me came from the receivers finding each
other. That's a fine bench test, but it's optimistic, and it never answered
the question I actually cared about: when a tracker sits in my kitchen, how
far off is the dot?

Then it clicked. My Roborock knows where it is to a few centimetres, all day
long. Stick a BLE tag on it, park it somewhere, and that's a tracker at a
known spot. No tape measure, no guessing.

BPS does that for you now, right from its own panel. The **Robot survey** tab
lines the robot's map up with your floor plan, picks spots in every room,
sends the robot to each one, and scores what BPS saw while it sat there. No
token, no terminal. Idea credit goes to [padspanHA](https://github.com/gbroeckling/padspanHA),
which does something similar; this is a separate implementation.

| You need | Why |
|---|---|
| A Roborock on Home Assistant's own Roborock integration | Its `roborock.get_vacuum_current_position` action says where the robot is, and `roborock.set_vacuum_goto_position` sends it somewhere |
| [Roborock Custom Map](https://github.com/Lash-L/RoborockCustomMap) | Its map entity lists the robot's rooms, used to line the two maps up |
| A BLE tag on the robot, tracked by Bermuda and BPS | The thing being measured |

### The Robot survey tab

#### 1: Put a tag on the robot

Glue it on top, as close to the middle as you can and off the lidar turret.
Add it to Bermuda like any other tracker and check it shows up in BPS.

Then, in **Map & Setup**, pick the tag and set its **Tracker height (m)** to
about `0.1`, and give your receivers their **mount heights** if you haven't
yet. Save. BPS assumes a tag is carried at 1 m, so a tag left at the default
gets pulled toward every floor-level receiver it passes.

One more thing: the tag makes the robot taller. If it used to just fit under
your couch, it may not anymore.

#### 2: Pick the robot

Open **BPS → Robot survey**. Pick your vacuum, its map (the one Roborock
Custom Map adds, ending in `_custom`) and the tag. If the tag's height isn't
set, the tab tells you.

#### 3: Line up the map

Press **Line up**. Rooms are matched to BPS zones **by name**. Each room gets a
row with how far off it lands, and the robot's rooms show up on your floor
plan as dashed boxes, so you can see the fit for yourself. A room named
differently (`Living room` vs `Salon`) gets a zone picked from its row.

Half a metre is normal: the robot's rooms stop at the furniture, your zones
run to the walls. It refuses a fit that doesn't hold up: fewer than 3 matched
rooms, rooms disagreeing by more than 0.75 m, one room landing far off when
fitted from the others (usually two names swapped), a scale more than 10%
off your floor's, or a floor plan that looks mirrored. Until the fit holds
up, Plan and Start stay off. Sure your floor's scale is right? Tick **Keep
the floor's scale**.

Want it tighter? Press **Add a pin** and click where the robot is on the map.
Docked is the easiest: you know exactly where the dock is. Each pin pulls the
fit toward a spot you're sure of. Pins at the two far ends of the house do
the most for the angle; one near the middle mostly fixes where things sit.

Know better than the rooms? Type it in **Rotation (°)** or **Scale (×)**, and
the fit works out the rest around it. Empty means the rooms decide, and the
empty field shows what they came up with. In my house the robot's own walls
sit at about −1.6° against mine, and one line-up had the rooms saying −2.1°,
so I typed `-1.6`. Scale is relative to your floor's: `1` is the same as
**Keep the floor's scale**. A value that makes the rooms disagree still keeps
Plan and Start off, and an angle the rooms can't take at all drops the
line-up until you clear it or type another.

If the robot switches to another map by itself, the line-up, pins and held
values made for the old map are set aside: line up again on the new one. Switch
the robot back and they're all still there. They go only once a pin is taken
on the new map, a **Line up** there works, or you pick another robot, map or
floor. A click the panel sent before it caught up with the switch is refused,
and the panel looks again.

Picking a map in the panel doesn't move the robot. While the robot says it's
on another map than the one picked (one BPS has no image of too), pins and runs
wait for it, and a plan is ordered from its first spot instead of the dock. A
map you make or rename in the Roborock app has no image in BPS (by its new name)
until Home Assistant restarts: till then the robot counts as on another map.
After the restart, line up again on its image.

#### 4: Plan the spots

Press **Plan spots**. It picks up to two spots per room, deep inside each zone
and inside the robot's own idea of that room, and orders them into a short
tour from the dock. They show up on the map, numbered.

Zones know nothing about furniture, so click any spot that sits under a bed,
a table or a sofa to leave it out. BPS remembers that place, and shows it as a
small red cross: every plan after it keeps a metre clear of it, on that floor.
Changed your mind, or moved the sofa? Click the spot back on while it's still
in the plan, or click the cross later on to forget that one place. **Forget
them**, under **Plan spots**, forgets them all. A room with nowhere a metre
clear still gets its spots, left out, and the plan line says how many. Rooms
too narrow for a spot are listed.

**New spots** is on by default. It keeps the new plan at least a metre away
from the stops your earlier runs kept (the runs in the list, on this floor),
wherever a room has the space, and shows those stops as grey dots. I learned
this one from my own runs: four runs and 72 stops only covered about 20
different spots, because the plan picked the same ones every time. A spot
gives nearly the same readings on every visit, so going back mostly tells BPS
what it already knows. The plan line tells you how many of its spots are new.
Once no more new spots fit in a room, it still gets its spots, as far from the
earlier stops as it can find, and never fewer than it would get without them.
My house runs out after about one extra run at the default spacing. With lots
of spots per room in big rooms, the search can run out of time before it's
sure no more new ones fit; the plan line then says in how many rooms, and
fewer spots per room lets it search deeper.

A plan stays until you plan again, so press **Plan spots** before each run to
get new ones. Once a run has driven the current plan, the plan line reminds
you.

For a before-and-after comparison, don't plan again: start the same plan, and
the robot goes back to the same spots. Turning **New spots** off gives you the
standard spots instead: the same ones every time for the same settings and the
same crosses. Your very first plan picked them, unless a cross sits within a
metre of one of a room's: that room then gets spots a metre clear of it.

#### 5: Drive, one spot first

The very first run only drives **1 spot**. Press **Check**, then **Start
survey**, and **watch the robot**: it should leave the dock, get there, sit
still, and not run its fan or mops. Once you've seen that, clear **Only the
first N spots** and let it do the whole house.

It only starts from the dock, charged to at least 60%, with no error on the
robot or the dock, no cleaning job open, BPS already hearing the tag, the
robot's map unchanged since you lined it up, and not at night (unless you
tick **Allow at night**).

**Check** also lists the receivers BPS can't hear the tag through. That one
bit me. Bermuda names a sensor once, when it makes it, after the scanner's
name at the time. A few of my probes had been renamed to `bermuda_*` since,
so my phone's sensors carried the new names and the tag's still carried the
old ones (and two were disabled). BPS only reads
`sensor.<tag>_distance_to_<receiver>`, so those receivers never counted for
the tag, and my Salon spots came out 4 to 5 m off. The box names the sensor
to rename (and what to rename it to) or the one to enable. It also catches a
sensor left over from another probe under the receiver's name (a board you
swapped, a name you handed to a new probe), and a probe that's offline, where
no tracker's sensor for it works and there's nothing to rename. It doesn't
stop the run: that's how BPS tracks the tag today, and the results say which
receivers were left out, or read with another probe's distances.

Since 2.6.0, BPS fixes the renamed case by itself, for every tracker and not
only during a survey. Bermuda's own ID for each sensor carries the probe's
Bluetooth identity, whatever the sensor is called. So when the sensor named
after a receiver is missing (or is another probe's), and the tracker has exactly
one working sensor for that receiver's probe under another name, BPS reads
that one. It only does it when there's no doubt: the other trackers have to
agree on which probe the receiver is, and a disabled sensor or an offline
probe stays a warning, because there's nothing to read. When a name moved to
another probe (a new board took over "Salon" while the old one lives on as
"Shed"), Bermuda's names for the sensors usually say which probe is called
what now, and BPS goes by them; where they can't tell, it leaves things as
they are, since a wrong guess puts another probe's distance at the receiver.
Names like "Køkken" or "Салон" are compared the way Home Assistant turns them
into entity IDs. One catch: Bermuda can keep a probe's first ESPHome name
after you rename it in Home Assistant (three of mine still have theirs). If
that old name is the receiver's while another board took its place, those
names point at the wrong board, so after swapping boards, check the
Debugging tab. **Check**
then lists a relinked receiver as a note instead of a warning, and the
Debugging tab's **Receiver linking** marks the sensor it reads with *other
name*, *new board* (Bermuda gave it a `_2` name because a newer board took
the probe's name) or *new tracker* (the tag was added to Bermuda again, and
the old device's sensors kept their names). When the trackers disagree on a
receiver's probe in a way only Bermuda's names could settle, **Check** says
so and suggests no rename: as a note when those names back the tag's sensor,
and as a warning when they don't. Renaming the sensor is still the tidy fix; it
just doesn't cost you the receiver in the meantime. The command line's `survey drive` and `record --sensors` read the
same sensors BPS does. I replayed my second survey run with my three renamed probes read
this way: the tag's mean error went from 1.76 m to 1.02 m, and it landed in
the right room at 16 of 18 spots instead of 11.

You don't need to touch auto calibration. BPS pauses its own calibration for
the length of the run and picks it back up after; the Calibration tab says
so while it's paused.

At each spot it waits for the robot to really stop, reads its position,
listens for 90 seconds, reads it again, and keeps the stop only if the robot
didn't move and BPS heard the tag. It never sends **Start** (that would clean
the house). It sends the robot home at the end, when you press **Stop and send
home**, on a low battery, when the run goes past its time limit, or after two
spots in a row that didn't work out. If the robot reports an error, gets
paused, or something else starts using it (a schedule, the app), it stops
sending anything and tells you to check on it.

The time limit used to be a flat 90 minutes, and my 43-spot run got sent home
after 33 spots. Since 2.6.1 it comes from the plan: every spot gets its
listening time plus 2 minutes (mine took about 1 extra minute, a bit over 2 at
worst), and the run gets 15 minutes more for map reads that fail and get
retried. 43 spots at 120 seconds gives just over 3 hours. It's checked before
each spot, so the spot it's on always finishes, and no new spot is started
after 6 hours, whatever the plan. Without **Allow at night**, no new spot is
started after 22:00 either. **Check** tells you the limit along with the
estimate.

Reading the robot's position fails now and then ("Something went wrong
creating the map"), sometimes for minutes. Two of my first three runs died
on it. Now BPS tries again, further apart each time, for up to 6 minutes. If
it never comes back, that one spot is skipped and the run moves on; two
spots in a row like that and the robot goes home. When only the read at the
end of a stop fails, the stop is kept on the first read, but only if the
robot reported standing still the whole time. Results marks those with ¹.

Only an admin can set up and start a survey. Anyone logged in can press
**Stop**.

If Home Assistant restarts in the middle of a run, BPS never sends the robot
anywhere on its own afterwards. The tab tells you the run was cut short and
gives you a **Send the robot home** button instead. Same thing when a run ends
without BPS seeing the robot back on its dock (its status went missing, say).

#### 6: Read the results

Every finished spot gets an arrow on the map, from where the robot really was
to where BPS put the tag, with the distance on it. **Results** has the rest:
per spot, whether BPS got the floor, how far off it was and whether it named
the right room; per receiver, how its readings compare with the true distance.
**Download** saves the readings around each stop as JSON. The last 10 runs
are kept.

Since 2.5.1 the file also holds exactly what BPS's position math read for the
tag, every second around each stop: each receiver's distance before its
correction, how old that reading was (and whether BPS threw it out as too
old), the corrections on each floor, the trim and the tag's height. If you
save the layout while a run is going, it keeps the new one too, and the end of
the file says the layout changed. That's what lets me replay a run later under
other settings and know the answer is the one BPS would have given, not a
guess from the 5-second sensor samples. I checked it on my three runs: from
the settle time to the end of each stop, the replay lands within a millimetre
of every one of BPS's 970 positions, on the same floor and in the same room.
The 30 seconds kept before each stop are there for the math to warm up, so
the replay's first few seconds of each window can differ.

Run the same plan again later: the spots keep their names, so you can compare
runs spot by spot.

#### 7: Let the runs calibrate BPS

For a while the robot only told me how wrong BPS was. I'd read the numbers,
nod, and change nothing. That's backwards: every stop is a tracker at a spot
I know to the centimetre, which is better evidence than the receivers
guessing at each other. So since 2.7.0, every run calibrates BPS by itself.

**Calibrate from runs** (at the bottom of the Robot survey tab) is on by
default. After every run, BPS takes every stop the robot has kept so far, on
that floor, and fits two things from them:

| What | Where it goes | Who it affects |
|---|---|---|
| How long each receiver reads | Its **correction**, the same field auto calibration writes | Every tracker |
| How long the tag reads overall | The tag's **trim** (`tracker_ref_offsets`) | The tag only |

Receiver positions are never touched. The corrections only change how the
receivers differ from each other, not the overall scale, so a phone doesn't
suddenly read everything 30% longer because the tag on the robot does.

Then comes the part that matters: it **checks before it applies**. It leaves
a few places out of the fit, places the tag there with BPS's own position math
from the readings the robot saw, and measures how far that lands from where the
robot really stood. Every place gets its turn being left out. The change is
applied only if, on those places:

- the tag lands at least **0.03 m** closer on average than with what's in use
  now, **and**
- it lands closer at **most of the places**, not just on average.

It waits for at least **20 stops at 8 different places** (spots a metre or more
apart; the [new spots](#4-plan-the-spots) planner gets you there faster).
Otherwise it keeps what you have and tells you why. A receiver only one place
hears never got its turn being checked, so it keeps what it has. **Check
again** runs the same check on demand, and **Undo the last change** puts back
the corrections and trim it replaced, as long as nothing has replaced them
since (a calibration from the Calibration tab, a reset, a trim you set by
hand: that one stays). Deleting a run from the list takes its stops out too,
and checks again without them.

A reading BPS itself would have thrown away doesn't count either: a distance
that hasn't changed for longer than BPS's stale-reading limit (30 s; a sensor
stuck on a tag it lost), or a receiver the run's own check flagged as read from
the wrong probe.

**With auto calibration off**, the robot calibrates alone. The corrections
stay as the last check left them until the next run.

**With auto calibration on**, the robot joins it. The check fits auto calibration's probe pairs and the
robot's stops together, and when that wins, auto calibration's 15-minute
re-solves keep those stops in from then on, and the tag's trim follows along.
Only the runs that check looked at: a newer run joins when a later check picks
it too. The robot's stops, together, outweigh all the probe pairs three to one,
however many runs you add: they're the truth about what BPS actually places,
while the probes keep a receiver the robot rarely hears in line and follow
drift between runs.
Turning auto calibration on checks again at its first solve, since what wins
can change. If it can't solve a floor, it leaves that floor's corrections
alone, and the robot sets them as if it were off.

The Calibration tab's **in use now** column says when the corrections came
from the robot's runs.

Here's what it found on my own four runs (72 stops at 20 places), on places
each fit hadn't seen:

| Auto calibration | In use now | After the robot | Closer at |
|---|---|---|---|
| Off (no corrections since my reset) | 1.23 m | 0.82 m | 15 of 20 places |
| On (its own solve) | 1.11 m | 0.82 m | 13 of 20 places |

One thing surprised me. The tag's distances read **short**, about 6 dB at the
median, not long. Probe-to-probe distances are almost never short (walls only
add), so auto calibration's math treats a short reading as close to
impossible. My first try fed the robot's stops through that same math, and it
came out *worse* than doing nothing: 1.80 m against 1.23 m. The robot's stops
now get their own: a short reading counts as much as a long one, and a few
wild ones through walls can't drag the fit. I also checked that BPS's math,
fed the stop's median readings, lands where BPS really put the tag during the
run: within 0.06 m at the median over the 72 stops.

The runs you made before 2.7.0 count too: BPS reads their files once, the first
time it starts with this version (the last 10 runs, as kept). From then on it
keeps every run's stops itself, up to 2,000 per floor and tag.

The stops go by the floor's name, the way BPS compares floor names: ignoring
case and spaces at either end (`Ground floor` and ` ground FLOOR` are one
floor, `Groundfloor` is another). Floors have no id, so if you delete a floor,
or make it again under another name, its stops don't follow it; make it again
under the same name and they count again (the ones whose receivers moved more
than 0.3 m still don't).

After a change, the next checks measure what's in use on the same stops it was
fitted on, which flatters it a little: the bar for the next change ends up a
bit higher than 0.03 m, never lower.

One honest caveat: it's only checked against the robot's tag, at 0.1 m off the
floor. The receivers' corrections apply to every tracker, a phone at pocket
height included, and I haven't measured those.

#### 8: Let the robot go by itself

Calibration that waits for me to press Start isn't automatic either. So since
2.8.0, a run doesn't need me at all.

**Run by itself** (in the Robot survey tab, under Drive) is a schedule, off
until you turn it on:

| Setting | Default | What it does |
|---|---|---|
| **Run on a schedule** | off | Turns it on |
| **Start despite a dock error** | off | Starts even when the dock reports an error, every run until you turn it off (the box under Drive does it for one **Start survey**) |
| **Every (days)** | 7 | Days since the last run started, 1 to 30 |
| **From / Until** | 10:00 / 16:00 | The window of the day it may start in (Home Assistant's time) |

Runs don't start at night (22:00 to 07:00), same as **Start survey**, so the
window stays inside one day and the night part of it is left out. It needs half
an hour of day at least.

Inside the window it looks every 15 minutes, and starts once the robot is on
its dock with enough charge and no error: every check **Start survey** makes.
A dock that nags about something a survey never needs (mine says
`water_empty`: a survey only drives to spots and back, it never mops) refuses
every look too, until you turn on **Start despite a dock error** in this card.
An error on the robot itself always refuses, and so do mops still drying. The
run log says which dock error it started with.

It starts once per window at most. When something says no (the robot is out
cleaning, say), it tries again at the next look, and the card shows what
stopped it. It never starts while a run is on, and never right as Home
Assistant starts.

If a run has already driven the plan, BPS plans again first, with the
[new spots](#4-plan-the-spots) planner and the last plan's settings (spacing,
per room, edge margin; the planner's defaults until you've planned once in
2.8.0). That way each run adds places the runs in the list haven't stood at,
until the rooms run out of new space. Like
every plan, it keeps a metre clear of the [places you left out](#4-plan-the-spots),
the ones you left out before 2.8.0 too. It only plans with the robot on its
dock, once it has read where the dock is, so a robot out cleaning (or a
Roborock map that won't load) isn't planned for at every look; nor is a plan
that came to nothing, until something it's made from changes. A look while the
robot is on another map is refused, and the line-up kept for when it's back.
Then it drives every spot, and step 7 takes it from there. If the start is
refused after all (the battery, say), the new plan stays for the next one.

A **Stop** while it's starting counts as a run it made: it waits for its next
turn, same as a run you stop halfway.

Prefer your own rules (only when nobody's home, say)? There are two actions
for automations, schedule on or off:

| Action | What it does |
|---|---|
| `bps.start_survey` | Starts a run like the schedule does. Optional: `dwell` (seconds at each spot), `max_spots`, `new_plan` (`false` drives the plan as it is), `allow_night` (start at night too), and `ignore_dock_error` (start even when the dock reports an error; off when left out, as the card's switch is for the schedule only; the robot's own errors and drying mops still refuse) |
| `bps.stop_survey` | Stops a run and sends the robot home |

When a start is refused, the action fails and says why, so the automation's
trace shows it. Starting is for administrators, and automations may. Stopping
is for anyone, like the panel's Stop.

```yaml
automation:
  - alias: "BPS: robot survey when everyone is out"
    triggers:
      - trigger: state
        entity_id: zone.home
        to: "0"
        for: "00:15:00"
    conditions:
      - condition: time
        after: "09:00:00"
        before: "17:00:00"
    actions:
      - action: bps.start_survey
        data:
          max_spots: 12
```

Voila!

### From the command line

`tools/bps_eval.py` does the same from any machine with Python 3, using the
same code as the panel. It also lets you park the robot by hand, with the
Roborock app, instead of letting it drive. It needs a long-lived access token
(Profile → Security) and reads it from `--token` or `BPS_TOKEN`.

#### 1: Put a tag on the robot

Stick it on top, near the middle and away from the lidar turret. Add it to
Bermuda like any other tracker and check it shows up in BPS. Its tracker id is
the part before `_distance_to_` in its Bermuda sensors, e.g.
`bermuda_robot_tag` for `sensor.bermuda_robot_tag_distance_to_kitchen_proxy`.

Then, in the panel, set the tag's **Tracker height (m)** to about `0.1`, and
give your receivers their **mount heights** if you haven't yet. Save. Do
this before recording: every recording keeps a copy of the heights it was
made with, so changing them later means recording again.

#### 2: Pause auto calibration

Auto calibration re-applies corrections every 15 minutes. A survey that
straddles one of those writes is measuring two different setups, so turn it
off while you measure.

#### 3: Line the robot's map up with your floor plan

```bash
export BPS_TOKEN=<your long-lived token>
python3 tools/bps_eval.py register --url http://homeassistant.local:8123 \
    --map-entity image.<your_vacuum>_map_0_custom --out reg.json
```

The map entity is the one Roborock Custom Map adds (it ends in `_custom`);
the plain Roborock map image has no room list. Rooms are matched to BPS zones
**by name**, so name them the same in both places, or add
`--alias "Living room=Salon"`. You get a line per room:

```
floor 'Home': 10 rooms matched (zone centroid centres), 0 pins
  room                  fit error   left out
  Kitchen                  0.41 m     0.49 m
  Bedroom                  0.55 m     0.62 m
  ...
  RMS 0.50 m, rotation -2.0 deg, scale 78.2 px/m (floor says 81.0)
```

Half a metre is normal: the robot's rooms stop at the furniture, your zones
run to the walls. What it refuses, writing nothing, is a fit that doesn't hold
up:
- fewer than 3 matched rooms;
- rooms disagreeing by more than 0.75 m RMS;
- one room landing more than 1.5 m away when fitted from the others (usually
  two names swapped);
- a scale more than 10% off your floor's;
- a floor plan that looks mirrored.

`--rotation -1.6` and `--scale 1.0` hold the angle or the scale (relative to
your floor's) and fit the rest around them, like the panel's fields.
`--fix-scale` is the same as `--scale 1`.

Check it with the robot docked:

```bash
python3 tools/bps_eval.py where --url ... --robot vacuum.<your_vacuum> --reg reg.json
```

That should land on your dock. If the robot ever re-maps the house, redo
this step.

#### 4: Record and mark stops

Two terminals. One records what BPS publishes:

```bash
python3 tools/bps_eval.py record --url ... --out run1.jsonl --sensors <tag_tracker>
```

The other marks stops:

```bash
python3 tools/bps_eval.py mark --url ... --robot vacuum.<your_vacuum> --reg reg.json \
    --tracker <tag_tracker> --then <your_phone> --out stops1.jsonl
```

For each stop: send the robot somewhere with the app, wait until it has
stopped, press Enter, leave it a good minute, press Enter. The robot's
position is read at both ends; a stop where it moved is thrown out, and the
next one keeps the same label so you just redo it.

With `--then`, you then hold your phone about 1 m above the robot for a
second window. **Do that.** A tag 10 cm off the floor, going under the
couch, is not a phone in a pocket. The phone stops tell you whether what you
learn from the robot holds for people.

Ten stops across the house is plenty. Voila!

#### 5: Score it

```bash
python3 tools/bps_eval.py score run1.jsonl --stops stops1.jsonl
```

Per stop: whether BPS got the floor, how far off it was, and whether it
named the right room. A stop on the wrong floor counts as a failure, not as a
small error. A stop within half a metre of a room edge isn't judged on the
room, because the line-up between the two maps isn't that precise.

Per receiver, two columns. `Bermuda` is its raw reading against the true
distance: `x1.40 (+4.4 dB)` reads 40% long, which is the correction it
needs. `after BPS correction` is the same reading with the correction it
already has, the distance BPS actually solves with. Near `x1.00` there means
that correction is doing its job. A receiver with no mount height is judged
on the horizontal distance only, and the report says so.

#### 6: Compare two runs

Do the same stops twice and compare (same stop labels, same spots):

```bash
python3 tools/bps_eval.py score run2.jsonl --stops stops2.jsonl \
    --baseline run1.jsonl --baseline-stops stops1.jsonl
```

You get the median change with a 95% interval, plus how many stops changed
floor or room for the better or the worse. It needs at least 6 stops in both
runs to give a verdict; fewer, and it says so instead of guessing.

Run it twice with nothing changed first: that's your noise floor. To test
whether your calibration corrections actually help, reset them, do a second
run, and add `--ab`. Without it, the tool refuses to compare runs made under
different calibration, and tells you what differs.

The robot's position is good to a few centimetres, but the line-up between
the two maps is only good to about half a metre. So read a single small error
with a pinch of salt, and trust comparisons between runs, where that offset
is the same on both sides.

### Letting it drive from the command line

Parking the robot by hand ten times gets old fast, so the command line can
drive it too.

#### 1: Plan

```bash
python3 tools/bps_eval.py survey plan --url ... --reg reg.json \
    --map-entity image.<your_vacuum>_map_0_custom --robot vacuum.<your_vacuum> \
    --out plan.json --svg plan.svg
```

It picks up to two spots per room, deep inside each zone (at least 0.75 m
from its edges) and inside the robot's own idea of that room, then orders
them into a short tour from the dock. Nothing moves. Open `plan.svg` and
look at it: room boxes and zones know nothing about furniture, so delete any
spot that sits under a bed, a table or a sofa from `plan.json`. Rooms too
narrow for a spot are listed; do those by hand with `mark`.

Add `--avoid stops1.jsonl` (once per file) to keep the plan a metre away from
the stops your earlier runs kept, like the panel's **New spots**. It takes a
stops file or a run file from the panel's **Download**, and warns about a file
with no kept stop on this floor.

#### 2: Drive, one spot first

```bash
python3 tools/bps_eval.py survey drive --url ... --plan plan.json --reg reg.json \
    --robot vacuum.<your_vacuum> --tracker <tag_tracker> \
    --out run1.jsonl --stops-out stops1.jsonl --sensors <tag_tracker> --max-targets 1
```

The first time, run it with `--max-targets 1` and **watch the robot**: check
that it leaves the dock, gets there, sits still, and doesn't run its fan or
mops. Then drop the flag. It records BPS by itself while it drives, so
there's no second terminal this time.

It only starts from the dock, charged to at least 60%, with no error on the
robot or the dock, no open cleaning job, BPS auto calibration paused, BPS
already seeing the tag, the robot's map unchanged since you registered, and
not at night. Then it asks you to type `yes`. Before that, it prints a
`warning:` line for every receiver BPS can't hear the tag through, like the
panel's **Check** does (it only sees enabled sensors, so a missing one may
just be disabled).

At each spot it waits for the robot to really stop, reads its position,
listens for 90 seconds, reads it again, and keeps the stop only if the robot
didn't move and BPS heard the tag. It never sends **Start** (that would clean
the house). It sends the robot home at the end, on Ctrl-C, on a low battery,
once a spot finishes past the run's time limit (from the spots and the dwell,
as in the panel; `--max-minutes` sets your own), or after two spots in a row that
it refused, that timed out, where BPS didn't hear the tag, or where the
robot's position couldn't be read for 6 minutes. When only the read at the
end of a stop fails, the stop is kept on its arrival read, but only if the
robot reported standing still the whole time; those carry `"single_read":
true` in the stops file. If the robot reports an error, gets paused, or
something else starts using it (a schedule, the app), it stops sending
anything and tells you to check on it.

Keep the computer awake while it runs. If you want a safety net for the day
it doesn't, add an automation in Home Assistant that sends the vacuum home
when it has sat idle away from the dock for 15 minutes.

Then score it exactly like a hand-marked run:

```bash
python3 tools/bps_eval.py score run1.jsonl --stops stops1.jsonl
```

Run the same plan again later and compare with `--baseline`: the spots keep
their labels, so the stops pair up. Voila!

## Floor election by hypothesis competition

Which floor a tracker is on used to be decided by **one number**: the floor
of the single receiver reporting the smallest distance. BLE passes straight
through ceilings, so one noisy reading from the floor above could steal the
tracker for a cycle — the kitchen ↔ bedroom flapping of
[#94](https://github.com/maxi1134/BPS-improved/issues/94).

The election is now a **competition between floors**, each judged on how
well it explains *all* of its receivers (the way ESPresense scores its
per-floor scenarios) instead of on a single loudest reading:

- Each cycle, the nearest floors that have **at least three receivers
  hearing the tracker** are each solved (the incumbent floor always defends
  its title when it can solve), and each fit is scored by how well the
  position agrees with **every reporting receiver on that floor** (weighted
  residual, in metres, corrected for receiver count) plus how many receivers
  corroborate it. A through-ceiling reading fits one receiver and
  contradicts the rest — it scores poorly.
- Scores feed **smoothed per-floor probabilities**. A challenger must lead
  the incumbent for **several consecutive cycles** before the floor
  switches (~3 s when you really change floors), and a cycle where the
  incumbent floor briefly drops below three receivers simply **holds the
  last position** instead of handing the tracker to whoever else was
  solvable that instant. A single blip no longer flaps the floor, the
  published zone, or the position filter.
- The probabilities are published per tracker (`floors` in
  `/api/bps/cords`), so "why did it pick this floor" is now inspectable.
- Bonus: a tracker heard by too few receivers on the nearest floor but by
  three or more on another now gets a position instead of none.

## No-go zones

Some spots on an upper floor are physically impossible: the upper footprint
of a **double-height foyer or great room open to the floor below**. Nothing
can stand there — but the downstairs receivers hear a beacon in that shared
air just fine, so the upper floor sometimes "wins" it and the tracker hovers
in mid-air over the void
([#60](https://github.com/maxi1134/BPS-improved/issues/60)).

Mark such a zone **no-go** with the no-entry button on its row in the Zones &
Receivers sidebar. It draws as **grey hatched dead space** on the map, and in
tracking it:

- **Down-weights the floor whose fit lands in it.** Because the floor
  election is now a [competition](#floor-election-by-hypothesis-competition),
  a no-go hit just makes that floor score poorly — so the floor where the
  same spot is a real room (the one open below) wins on its merits. No
  hard-coded override, and it rides the same anti-flap smoothing.
- **Never strands a tracker.** If the no-go floor is the *only* one that can
  solve (nobody downstairs hears the beacon), it still gets a position — the
  point is just **snapped out** of the dead space to the nearest real room,
  and the zone sensors never report the no-go zone.

Marking a zone no-go changes only tracking; it doesn't need a recalibration.

---

## Receivers on the map card

The Lovelace map card can now draw your receivers (bluetooth proxies), colored
by whether they're working:

```yaml
type: custom:bps-map-card
floor: first
entities:
  - sensor.eriks_iphone_16
show_receivers: true
show_receiver_labels: true   # optional: print the receiver name next to the icon
scale_receiver_icon: 100     # optional: receiver icon size (defaults to scale_icon)
scale_receiver_labels: 75    # optional: receiver label size (defaults to scale_labels)
receiver_status:             # optional: explicit status entity per receiver
  nsp_kitchen: binary_sensor.nsp_kitchen_status
```

![The map card with show_receivers: each proxy drawn as a beacon icon — black where it's working, red where it's offline — alongside the tracked devices](img/screenshots/lovelace-card.png)

The beacon icon is drawn **black when the receiver is working** and **red when
it is offline/unavailable**. The decision is made per receiver, first match
wins:

1. **`receiver_status` mapping** (if given): the mapped entity decides — an
   offline-like state (`off`, `unavailable`, `unknown`, `none`, `false`,
   `not_home`, `offline`, `disconnected`, or empty) shows red, anything else
   black. Any entity of the device works (e.g. an uptime sensor). Map a receiver
   to `false` (or `heuristic`) to skip tiers 2–4 and force the distance
   heuristic.
2. **Bermuda scanner liveness** (automatic): the card asks Bermuda
   (`bermuda.dump_devices`) and matches scanners to receivers by name. A
   receiver is working while its scanner heard *any* advertisement within
   `receiver_timeout` seconds (default 30, min 10). This is the strongest tier —
   it catches a proxy whose BLE scanning died while its network stayed up.
3. **`binary_sensor.<receiver>_status`** with device class `connectivity` — the
   conventional ESPHome `status` sensor.
4. **Device availability** (automatic): the HA device whose name matches the
   receiver is online while any of its entities isn't `unavailable`. A
   connectivity-class entity of that device is authoritative.
5. **Bermuda distance sensors** (fallback): working while at least one
   `sensor.*_distance_to_<receiver>` reports a distance (Bermuda holds the last
   reading ~30 s), so a dead — or unreachable — proxy turns red after about half
   a minute.

Tiers 2–4 need no configuration and match by the receiver name you used in the
panel (normally the proxy's HA device name). If a receiver shows red while the
device is online, map it explicitly in `receiver_status`.

The full card guide (all options, per-floor behavior, labels/icons/zones,
troubleshooting) is in the [upstream wiki](https://github.com/Hogster/BPS/wiki/Lovelace-map-card).

---

## Feedback & contributions

Issues and pull requests for these additions are welcome on
[maxi1134/BPS-improved](https://github.com/maxi1134/BPS-improved). For the core integration and
general BPS discussion, see [Hogster/BPS](https://github.com/Hogster/BPS) and
the [Home Assistant Community thread](https://community.home-assistant.io/t/bps-the-indoor-precise-tracking-system/843429).

This is teamwork on top of two great projects — [Bermuda](https://github.com/agittins/bermuda)
by [@agittins](https://github.com/agittins) and [BPS](https://github.com/Hogster/BPS)
by [@Hogster](https://github.com/Hogster). Improving Bermuda's precision and
stability benefits BPS directly.
