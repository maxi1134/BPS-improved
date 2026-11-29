[Sextant](../README.md) › Live

# Live

Until the plan has a floor, Live shows a short welcome card instead of a
map: what Sextant needs (a floor image, the proxies placed on it, and
Bermuda tracking some devices), an **Open Edit** button for an
administrator, and links to [Edit](edit.md) and
[positioning](positioning.md).

The floor plan with every tracked thing drawn as an avatar in its own colour, the
same colour as its row in the list. Click a thing (row or avatar) to
focus it: the map zooms to its room, the other things fade and lose their names,
it is drawn on top with a halo, the panel switches to its
floor, and the side panel shows its room, spot, floor, the proxy it is
anchored to if any, and every proxy that hears it with the distance. Click
a **proxy** instead and a card says what it is and what it is doing: its
ESPHome release and project version, uptime, how many things it is hearing,
how many adverts it forwarded and ignored (and the IRKs behind that, where
the BLE filter publishes them), its Wi-Fi - with the
band, channel and the 802.11 generation it negotiated, where the proxy
publishes them - its chip and board, and its
MACs - the Bluetooth one Bermuda tracks, the one it talks on (Wi-Fi, or
Ethernet on a wired proxy), and the chip's own where it publishes it. Whatever it publishes is what the card shows; a
**Details** disclosure holds the floor odds, spot shares, confidence,
estimator telemetry, trust and speed. **Edit** (administrators) opens the
thing's dialog on the Things page - name, class, colour, photo, height -
without hunting for it in the list. A **blend slider** from geometric to
fingerprint sets how this thing's position is estimated (the two ends
are drawn on the map when the fingerprint switch is on), and **It's
actually here…** records a [location pin](live.md#location-pins). A thing with no fix shows *seen 40s
ago* rather than a blank. A row of buttons over the map draws or hides the
plan image, the labels, the trails, the spots, the proxies, the Wi-Fi
access points placed on the plan, the solver's distance circles and the
fingerprint fix; each lights up while it is on.
Labels names the rooms and the things (and whichever proxy you point at); a room's name sits at its most open point, so an L-shaped room's label is never in a corner or outside it,
while Proxies and Wi-Fi (both off by default) draw the proxies and the access
points themselves, which a busy plan is often better without. In the corner, a countdown says how many seconds until the
next positioning cycle, and falls back to how long ago the last one was
when a cycle is late. For an admin it is also a menu: pick 5 or 10 seconds
to watch something move (or 30 or 60 to go easy on the box) and Sextant
refreshes that often for the next 15 minutes, then goes back to the
configured interval by itself; the countdown shows "every 5s" meanwhile, and
picking "normal" ends it early. The menu also says how long the last cycle
took. A faster refresh does not make the rooms or floors jumpier: their
smoothing and hold timers run on seconds, not cycles, so three 5 s cycles
move them as far as one 15 s cycle did. A history scrubber under
the map replays where a thing has been over the retention window, with a
room band, playback and a jump-to-time picker.

The map follows the theme: on a dark one the floor plan is inverted, so a
drawing that is black on white becomes white on black, and the labels take
a dark plate. Nothing to set - it reads the page's own background.

**Heard, late, away.** A thing moves through three states, each with its
own timer on the [Tuning](tuning.md) page:

| State | When | On the map | In the list |
| --- | --- | --- | --- |
| Heard | a fix this cycle | drawn plainly | plainly, with how long it has been there |
| Late | nothing heard for `stale_after_secs` (2 min) | a ghost: faint, dashed, *3m ago* under it | an hourglass badge and when it was last heard |
| Away | nothing heard for `away_after_secs` (15 min) | gone after `position_timeout` (5 min) | faded, a ghost badge, *since* when and where it was last seen |

A sighting is remembered across restarts, and a thing that went quiet
before Sextant last started is dated from the position history, so *since*
survives an update rather than resetting to it. That holds however many
restarts it has been quiet through: a thing's last sighting stays in the
saved state until it is heard again.

**The list floats over the map**, and the focused thing's detail opens as a
panel in the opposite corner rather than pushing the list down - the plan
runs the full width underneath both. Close it with the × or by clicking the
row again. On a phone nothing floats: the list and the detail are stacked
blocks under the map, as before.

**Batteries.** A thing can name its own battery sensor (Things → the thing →
*Battery sensor*; the list offers percentage sensors, the thing's own first).
Its level shows in the focused thing's card, and once it drops to 20 % a
battery badge appears in the bottom corner of its disc - amber, then red at
10 %. It sits apart from the status badge in the top corner because both can
be true at once, and usually are: a tag that has gone quiet because its
battery is dying looks exactly like a thing that has left, until the battery
says why.

A tag that puts its level in its own adverts needs no sensor set: Sextant
reads it from the last advert Home Assistant heard and publishes it as
`sensor.<thing>_sextant_battery`, on the thing's device, for automations too.
That covers Holy-IoT tags (byte 8 of their 0x180A service data, sent only in
a scan response, so at least one proxy must scan actively) and any tag with
the standard Battery Service (0x180F). The sensor appears the first time a
level is read and keeps its last value while the tag is out of range. A
Battery sensor set on the thing wins while it has a number to give; when it
goes unavailable, Sextant's own is used.

What you see while a thing is late or away is where it *was*; its room and
spot sensors still say the same, because nothing has contradicted them yet.
Every thing Sextant knows stays in the list, so a phone that left the house
sits in its owner's group instead of vanishing, and a person whose things
are all away fades with them. `stale_after_secs` also decides which
readings the solver will use at all, so raising it makes Sextant patient in
both senses. The dashboard card draws ghosts the same way.

**How long it has been there, and where it has been.** The focused thing's
card says how long it has been where it is - *Meg's Cafe for 1h 12m, since
2:41 pm*, and when that is a spot, how long it has been in the room around
it too. Below is the **timeline**: the last day as a band, one colour per
room (a spot is the darker shade of its room, a stretch nobody heard it is
hatched), then the stays newest first with their times and lengths. A `+`
means the stay began before the start of what history keeps, so it is at
least that long. Stays come from the position history, which records a
point on every room and spot change.

On a phone those buttons collapse behind a single options button so they
never force sideways scrolling, the floor picker and the countdown move to
a bar under the page. The page opens on the search box (or, with eight things or fewer, a count) and the list; for an
administrator a pin button and, under it, a **+** to add a thing float at the
bottom right. The map takes about half the screen: the map button beside the
search box, which stays put as the list scrolls, shows and hides it, as does
the button on the map itself. Picking a thing opens it
again, under that thing's details. Editing the floor plan itself is still
a desktop job.

Each row carries the thing's name and floor on the left, with how long it
has been in that room or spot beside the floor (the exact time on hover),
and on the right the room it is in with its Home Assistant area's icon, the
spot underneath.
A small badge on the disc says what is special about it: a location marker
for the thing its owner's location is being read from, an hourglass while
it is late, a ghost once it is away, and a lock on a watch that says it is
locked (off a wrist, so it does not place its owner).

In a thing's details, a lock beside the room means it is held there because it
has been still, and a locked door means the door shut with it inside. A door
opened and shut again between two updates is never seen open, so a pet that
slipped out can stay "in" that room. An administrator's **Release** button beside
the room lets go of both, and the next update places the thing afresh. The same
is the `sextant.release` action and each thing's Release button in Home
Assistant ([automation](automation.md#services)).

## Grouped by person

With more than eight things, a **Find a thing** box above the list narrows
it by name or room.

When things have owners (**Belongs to** on the Things page), each person
gets a heading in the list - their picture, their name, and under it where
their own location sensor puts them - and a click on the heading folds the
group away. One thing is enough for a section; only a pet - a person
everything of whose is a cat or dog tag - stays a plain row. Those rows -
the cats and the dog - come
next under **Pets**, and the rest follow under **Everything else**.

## Quick actions

Selecting a thing opens a row of buttons inside its row in the list:
**It's here** (a location pin, with the floor's spots to zoom to),
**Activity** (where it has spent its time; again to hide it), **History** (scrub it),
and **Edit**, which opens the thing on the Things page.

## Location pins

When a thing sits in the wrong place, select it on the Live page, click
**It's actually here…** and tap the spot on the map where it really is.
The pin goes down when your finger lifts without moving, so panning or
pinching never places one.

On a phone the **Pin** button at the bottom of the Live page opens a
two-step wizard instead. First, who: the things Sextant places in the
same room as you come first (you are usually standing next to the one
you mean), then everyone else. Then, where: the plan fills the screen,
already zoomed to your room, with a ring fixed at its centre - drag the
plan until the ring is on the thing, or tap a room or spot chip to jump
there, and press **Pin … here**. Your finger never covers the point. The
caption under the ring names the room and spot it is over. The result
shows which setting would have put the thing closest to your pin, with
**Apply best fit**, **Pin another** and **Undo pin**. A selected thing's
**Here** quick action opens the same wizard at its map step.
Sextant keeps the solver inputs of the last few minutes for every
thing, so it re-solves those cycles under every blend of geometric fit
and fingerprint match and every reference gain, and shows how far each
lands from your pin and how often it gets the room right. **Apply** on a
row makes those the thing's settings (its blend weight, and a gain
multiplier folded into its learned gain). One pin can overfit, so pin a
thing in two or three rooms. Where the other floors' proxies heard the
thing too, a line under the table says how far the fit would have landed
with them helping, beside this floor's proxies alone. That is a comparison
only: nothing is placed that way yet.

A pin inside a spot is also evidence of being in that spot: a fix is the
weighted blend of the pins and proxies it matched, and the share of that
blend sitting inside the spot counts the way a proxy on the spot does - but
only for a thing whose own fix is on or beside that spot, since pins are
shared by a class and a cat across the room still matches the couch's.
This is what gets a cat onto a couch - lying on it, the cat's own body
makes the couch's outlets read about twice too far, while the pins still
match.

A pin keeps the readings as Bermuda gave them, before calibration and
per-thing trims, and applies whatever corrections are in force each time
it is used, so re-running calibration or changing the close-range fade
never leaves a pin describing yesterday's corrections. Pins made before
3.17.7 have the correction then in force divided back out, assumed to be
the one in force now: re-pin a spot that matters if calibration has
changed since.

A pin guides the thing that made it and things of the same class - the
cats share one another's pins, a phone's pin helps the other phones -
and nothing else: a pin records how one device looks from one place, and
a watch on a wrist does not look like a phone in a hand
(`fingerprint_marks_scope`: `own`, `class` or `all`).

A selected thing lists its own pins - which pin, its floor, when it was
placed and over how many cycles - each with a bin to forget it.

A pin for something that never moves - a wallet on its hook, a tag on a
shelf, a dock - can be **kept fresh**: the pin button beside the bin. A kept
pin re-takes its readings at most once an hour, whenever its thing has
sat still for the whole five-minute window, so it follows the house as
furniture, doors and proxies change instead of describing the day it was
placed. The fresh readings are taken only while they still look like the
pin's own (the nearest proxies within about 28% of what they read
last time, and about 65% of what they read when it was first kept, so
nothing walks a pin away an hour at a time): a thing that has been moved, or a spot that changed overnight,
leaves the pin as it was and marks it *readings changed - moved? Re-pin
it*. The mark clears itself when the readings match again; turning keep
fresh off and on again accepts the pin's readings as they are now.

Pins stay, with their samples, in `.storage/sextant_truth`, and do two
more jobs. The Tuning page's **Accuracy** card re-solves every pin under
the settings in force and reports, per thing, the mean error in metres
and the share of cycles in the right room: the accuracy figure the
stability KPI cannot give. And each pin becomes a fingerprint reference
at the pinned point, in the pinning thing's own scale, so rooms with no
probe nearby get a reference too (`fingerprint_marks` turns that off).

## Activity

With a thing selected, **Activity** colours the plan by how long
it spent in each half-metre square over the last hour, 6 hours, day or
week, blended into a smooth wash: blue for passing through, red for the
longest stay. The note beside
it gives the time on this floor, the longest stay in one square, and the
time on other floors. A reading holds until the next one for at most five
minutes, and a dropout counts for one minute, so a thing that went quiet
does not pile hours onto its last square. History keeps 6 hours by
default; **History kept (hours)** on the Tuning page raises it, up to a
week. Asking for more than is kept says how far back it goes.


## Signal lines

With a thing selected, **Signal lines** (off by default, an Expert layer) draws a line from it
to every proxy the solver used for it this cycle. Each line is green when the
proxy is close and red by ten metres, labelled with the distance, and thicker
for the proxies the solver weighted most. A phone or watch also gets a dashed
line to the Wi-Fi access point it is joined to, when its owner's Wi-Fi tracker
of the same kind is on an access point placed on this floor. The thing's
[location pins](live.md#location-pins) carry their numbers while the lines are on.

A key in the bottom-left corner says what the colours mean while the lines
show. The thing's details list the same proxies under **In the solve**: each one's
name, how far it reads the thing, and its share of the weight, the ones that
count most first, with the line's colour beside it.

**All lines** (off by default) draws one line from every thing on the floor
to the proxy that heard it best, without selecting anything, in the same
colours: a glance says which proxy is carrying what, and a proxy with no
lines to it is one the solver is not leaning on. The selected thing still
gets its full set.

## Scale bar

The bottom-left corner of the map has a scale bar, a round length (1, 2 or 5
metres or feet, or a power of ten of them) that grows and shrinks as you zoom.
A floor with no scale shows **No scale** there instead; for an admin it opens
the Edit page, where the Scale tool sets one.

## Wi-Fi signal

With UniFi Network set up, the **Signal** switch over the map (admins only)
colours the plan in one-metre squares by what the Wi-Fi is actually like
there. The readings are what the UniFi controller reports for each wireless
client: the signal its access point hears from it, in dBm. They are placed
where Sextant knows the client is:

- **The proxies on the Wi-Fi**, where they are placed. An ESP32's Bluetooth
  address is its Wi-Fi address plus two, which is how each proxy is matched
  to its Wi-Fi client. A proxy on Ethernet adds nothing.
- **Each person's phone and watch** (the Wi-Fi trackers on the People card),
  where their Bluetooth fix is at the time. A reading is used only when the
  fix is under 15 seconds old, and only when the person has exactly one
  phone (or one watch) with a fix.

Each client gives at most one sample every 30 seconds, pooled in one-metre
squares. The map has three views, all drawn as a continuous picture at
10 cm and kept inside the rooms:

- **Estimated** fills the whole floor. Each placed access point (the Edit
  page's Wi-Fi tool) gets a model fitted to the squares measured on it. Its
  signal falls with distance, loses a fixed amount at each wall the
  straight line crosses (the room outlines stand in for walls) and more for
  each floor. Near measured squares the model is pulled to what was
  measured. The map shows the strongest access point at each point, solid
  where it was measured and faded where only the model says. The legend
  says how far the model typically is from the measurements.
- **Measured** shows only what was measured: a soft spot around each square.
- **Access point** colours those spots by the access point clients were
  on. That shows where clients hand over, and where one clings to an access
  point a floor away. Estimated says which access point is strongest at a
  point; this view says which one clients actually used there.

Each sample keeps its Wi-Fi band (2.4, 5 or 6 GHz, as the controller
reports it). The bands travel differently, since 2.4 GHz goes through walls
far better, and they come from different devices: every ESP32 proxy is on
2.4 GHz, while phones are mostly on 5 or 6. Each band therefore gets its own
model once it has a dozen measured squares. Until then, the squares are
fitted together. The **Band** choice in the legend keeps the map, the
estimate and the room table to one band. **All** shows the strongest access
point and band at each point.

Point at the map, or tap it, for the reading there. In Estimated it gives
the strongest access point and whether the point was measured nearby or is
only the model's estimate.

The model is computed on a half-metre grid and refitted at most every five
minutes. A phone's position is good to a metre or two, so a finer grid
would only add noise. The 10 cm picture is interpolated from it. Expect the
estimate to be rough at first. Most squares are fixed proxies, and a
proxy's own transmit strength differs from the next model's by as much as
10 dB. A device that never moves can't be told apart from where it is, so
the walls and floors are held near ordinary values (4 dB a wall, 15 dB a
floor) until phones and watches walking about pin them down.

The proxies fill their own squares within minutes, and phones and watches
fill the rooms people use over a few days. Everything is the signal to the
access point a client is on, not to every access point in reach.

Devices differ: a watch transmits less than a phone, and a phone in a
pocket less than one in a hand. Each phone's and watch's typical offset
from the proxies in the same square is learned (up to 15 dB) and taken off
its samples. The **Wi-Fi signal by room** card on the
[Proxies](proxies.md) page lists every room weakest first, with the learned
offsets and a **Start over** button for after an access point moves.

## Property view

**Property**, at the end of the floor tabs, shows the whole house on a map instead of one floor: every floor's rooms over a street map or aerial photo, the outdoor proxies and placed access points, and everyone with a fix, on whichever floor they are. It is the one picture of the house and the garden together.

- **Street** comes through Home Assistant's own map service (2026.10 or later), so the browser only talks to Home Assistant.
- **Aerial** is Esri World Imagery, fetched by the browser straight from Esri. Esri then sees which map tiles are looked at, so it is off until you pick it. The choice is remembered in this browser.

Floors are placed through their anchors (Edit → Anchor), the same registration the stacked 3D view uses. A floor that is not anchored to the others is drawn on its own frame and the page says so.

**Lining up** (admins): until the house has a site, it is drawn at the home location from Settings → System → General, unturned. Press **Line up the house**, drag the plan onto its footprint on the map, turn it with the rotate buttons (15° and 1° steps, about the middle of the house) until the walls match, and **Save**. The site is stored with the layout and restored with layout snapshots. **Cancel** puts it back.

Drag to pan, scroll, pinch or use **+**/**−** to zoom (past the map's last tile level the photo is enlarged), and the house button brings the view back to the house.

## Occupancy tab

A read-only page beside Live: floors stacked top to bottom, and on each floor a row per room with something going on (alphabetical), then one line naming the empty ones ("Empty: Gillian's Room"; "Nobody:" when the whole floor is empty). A row shows the room's name, its mode if it has one ("Sleep"), the people and pets in it as chips, and icons for why the room is on (Bluetooth, media playing, radar, door held; hover for the name; see [How occupancy works](occupancy.md)). The row's left edge says what kind of on it is: solid for people, faint for pets only, orange (with a tinted row) for a room in a mode. On a wider screen each room fits one line, with the time it last turned on or off; on a phone the chips sit under the name. It reads the room sensors, so it follows them live.

A person's chip shows their first name (the full name is in the details), and a chip names the spot when the person or pet is in one ("Meg · Cafe"). With a mouse, hover a chip for a short summary: the room and spot, the floor, and icons for how long they have been in the room (a spot's own time is in brackets after it, "Eilee's Room · Bedside Table (8m)"), when they were last heard (and by Bluetooth, Wi-Fi or GPS), how sure Sextant is of the room (crosshairs: Confident in green from 70%, Likely in amber from 40%, else Unsure in red; hover it for the percentages) and what tracks them. On a phone, tap the chip: the same summary heads its history, with the percentages written out.

**History.** Tap or click a person's or pet's chip, a room's name (empty ones too) or a floor's name to see the last 24 hours of it as a timeline, newest first. Each move reads like "Michelle Great Room → Master Bedroom": the room they came from, then the room they went to, with how long they stayed on the right.

- a person or pet: their details as above, then each room they were in, when they arrived and how long they stayed ("Not placed" while Sextant had no room for them; a gap under two minutes, such as Sextant reloading, is left out and the stays either side are joined);
- a room: who was in it, when and for how long, and when its mode began and how long it lasted ("Eilee's Room → Sleep", from the room's mode entity);
- a floor: who was on it, in which room, when and for how long, and its rooms' modes.

Each dot is in the colour the map gives that person's or pet's name, and a mode's dot is amber. The same move made several times in a row, such as a cat going from Jack's Room to the Catwalk again and again, is one row: "12 times since 12:08 AM", with the time there in all on the right. The current stay reads "now" and has a filled dot. On a phone the history comes up from the bottom of the screen; on a wider screen it opens on the right. Close it with the cross, by tapping outside it or with Escape. A pet known only by its tag (no person entity) has no room sensors, so it has no history. It comes from Home Assistant's own history of each person's and pet's room and floor sensors (`sensor.<person>_sextant_person_room` and `_floor`, `sensor.<pet>_sextant_pet_room` and `_floor`) and of each room's mode entity, so anyone who can open the panel can read it, and it is only there for sensors the recorder keeps. A stay that began before the 24 hours shows from the start of the window.
