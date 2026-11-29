[Sextant](../README.md) › Sensors, card, services and API

# Sensors, card, services and API

Each tracked device gets five sensors under its own `<device>`
device, nested beneath its Bermuda device:

| Sensor | State |
|---|---|
| `sensor.<device>_sextant_location` | **the one to read**: the spot if it is in one, otherwise the room |
| `sensor.<device>_sextant_floor` | the elected floor |
| `sensor.<device>_sextant_room` | the elected room, with hysteresis and the stationary lock |
| `sensor.<device>_sextant_nearest_room` | the nearest room on that floor, instantaneous |
| `sensor.<device>_sextant_spot` | the spot inside the room, `unknown` when in none; attribute `room` |

`_sextant_location` is the whole answer in one entity, at the finest
resolution available: *Alex Bedside Table* when the watch is on the table,
*Master Bedroom* when it is somewhere else in the room. Its attributes say
which of the two you got and fill in the rest, so nothing needs a second
lookup:

| Attribute | Value |
|---|---|
| `kind` | `spot` or `room` — the state alone cannot be told apart, *Couch* and *Office* both being names |
| `room` | always the room, whether the state is the spot or the room |
| `spot` | the spot, or `None` |
| `floor` | the elected floor |
| `area_id`, `floor_id` | the linked Home Assistant area and floor, or `None` where unlinked |
| `presence` | `here` (heard within `stale_after_secs`, 2 min), `quiet` (until `away_after_secs`, 15 min), `away` — on every one of the five sensors |
| `activity` | on the **room**, **location** and pet sensors of a thing whose collar has motion slots (a Holy-IoT tag set to send another minor while Shake or Fall fires): `still` or `moving` from its latest frames, so a cat at the window reads `still`. A Holy-IoT collar whose slots send major 10770 says which slot fired: minor 1 is `still`, 2 `shake` (Shake) and 3 `fall` (Fall, the fast one); a collar that numbers its slots differently uses another major and gets `still` / `moving`. What it has learned about the collar is kept through restarts. Absent for any other tag. Recorded, so it can trigger an automation |
| `last_heard` | on the **location** sensor only: when the thing was last heard, ISO 8601 UTC, to within five minutes. While it is the only thing changing it is written every five minutes rather than every cycle, and exactly whenever the state or another attribute changes. Not recorded. The other four sensors write only when what they say changes |
| `outside_m`, `rms_m`, `conf`, `n_prox`, `nearest_m` | on the **location** and person sensors: how far beyond the rooms the fix was, the fit's residual and confidence, how many proxies heard it and how near the nearest was. `settled_conf` is `conf` lifted by how long it has stayed in the room, spot moves included (at most half the way to 1, 63 % of that after ten minutes; none while it is only quiet, and none outside), what the Occupancy popup shows as Confidence. They wobble every cycle, so like `last_heard` they are written at once with any other change and otherwise every five minutes. Not recorded |

When the state is a spot, `room` is the room that spot belongs to rather
than the separately elected room. The two disagree for a cycle or so while
a thing crosses a boundary, and a spot paired with a room it is not in is
worse than one that lags.

`_sextant_nearest_room` drops to `unknown` as soon as no proxy reports a
distance (about 30 s, Bermuda's timeout): the clean "who is home" signal.
`_sextant_room` and `_sextant_floor` hold their value through a grace
period (`position_timeout`, five minutes by default) so a brief gap does
not blink someone out of a room; after it the thing leaves the map and
all three read `unknown`. `sensor.sextant_position_accuracy` is the global
self-test result. `sensor.sextant_untracked_people` counts the people the
placed mmWave sensors see that no tracked thing accounts for, with the rooms
they are in as `rooms` ([mmWave sensors](edit.md#mmwave-sensors)). Its
`targets` list each one's room, floor and the sensors that see it, and a 3D
sensor's `posture` (lying, sitting or standing), and `held` while a sensor
has lost them but the hold has not run out. Someone two sensors both see
counts once.

## People

Give things an owner on the Things page and each person gets three sensors
of the same shape — `sensor.<person>_sextant_person_location`, `_room` and
`_floor` — placed by whichever of their things speaks for them (`via`), and a
`device_tracker.<person>_sextant`.

While Sextant hears any of the person's things they are placed by BLE
(`source: ble`). Not heard for a couple of minutes, the last place they were
put stands (`source: held`): they have not left the house. Unless GPS has
already seen them go: a fix made since the last sighting, outside the home
zone and at least `gps_leave_m` (200 m) from home, ends the hold at once
and the person is `away` now rather than when `away_after_secs` runs out.
So does one of their phones joining a Wi-Fi network the house does not
broadcast (the Companion app's Wi-Fi network sensor, `_ssid` on iOS,
`_wifi_connection` on Android) since that sighting: the neighbour's guest
network is a departure however close GPS puts it. The house's networks are the
ones the router's clients are on; with no router integration, or the phone on
no network (cellular), this says nothing.
Any of their GPS sources can be the one to see it: the first in their order is
read, unless another has a fix from since that sighting that shows the
departure while the first still has them at or by the house. Between gone and
home the newer fix wins: a fix in the home zone as new or newer, from either
source, ends the departure. A source that goes
unavailable keeps its last fix for `gps_stale_secs` (two hours) after its last
report: dropping out is no news, so a departure it saw still stands, and the
person does not return to their last room meanwhile. That kept fix counts only
if it was made since they were last heard, whichever way it points: a tracker
that drops out on a "home" from before then keeps nobody home. `gps_ignored`
still names it (`unavailable; last fix kept`), and once the kept fix runs out
the sources that are left speak again. Sextant times each fix
itself, from when a source's zone or coordinates change: a restart, a battery
level or a tracker coming back from unavailable with the fix it had is no
news, and a source counts this way only once it has moved since Home Assistant
started. The time is that of the first update Sextant's cycle sees the new fix
in, so another update in between (a battery level) dates it a few seconds
late. Another source is only
read this way once Sextant has lost the person: with one of their things
still heard in the house (a watch left at home), or for someone with GPS
sources and no things, the first source alone speaks.
So the phone reports promptly, the moment a person goes quiet (`stale_after_secs`,
two minutes) Sextant asks their Home Assistant companion app (`notify.mobile_app_<device>`) for a fresh
location, once per quiet spell. It is skipped when `gps_leave_m` is 0, and when GPS already shows them gone.
Once Sextant has lost them (`presence: away`), a phone or watch of theirs still joined to one
of the house's Wi-Fi access points keeps them home (`source: wifi`): the
location is `home` (an access point's room is a guess, so no room), the floor is
what that access point has been learned to mean, the
attribute `access_point` names it, and `via` is the Wi-Fi tracker. Wi-Fi that
would start a new visit (an arrival) must read home for `wifi_confirm_secs`
(5 minutes) first; a visit already under way is carried on at once.
Every cycle, each person's result and inputs are written to
`config/sextant_person_log` (hourly files, `person_log_hours`, 48 h) to measure how often Wi-Fi misleads. A router
holds a client home for minutes after it last heard it, so a GPS fix that far
from home, made over 10 s after the access point last heard the phone
(UniFi's `last_seen` less its `idletime`, once it has been idle 90 s; `last_seen` before that), overrules it. After
that the first GPS tracker in their list that is neither broken nor stale
gives the zone (`source: gps`; another while its newer fix shows a departure the first has not seen), or the state is `away` with nothing usable
(`source: none`). [Wi-Fi](things.md#wi-fi) says where the trackers come from. The list is set per person on
the Things page (People card) and lives in the layout as `person_trackers`;
a tracker that is unknown, unavailable, or has not reported within
`gps_stale_secs` (two hours by default) is passed over, and `gps_ignored`
names the ones that were and why. An iCloud3 Stationary Zone (`StatZon1`:
the circle iCloud3 draws round a phone that has stopped somewhere, so it
can poll it less often) is a polling device, not a place, so a tracker
sitting in one reads `away` here and `not_home` on the person's tracker,
with the coordinates kept.

| Attribute (location sensor) | Value |
|---|---|
| `source` | `ble`, `held`, `wifi`, `gps` or `none` |
| `access_point` | with `source: wifi`, the access point the phone or watch is joined to |
| `presence` | as for things: the most present of the person's things |
| `via`, `considered` | the thing that placed them, and every thing that was in the running: `thing`, `where`, `here_since` (when it arrived there, UTC), `on_charger`, and for a watch `worn` (true when on a wrist and unlocked, false when locked, missing when unknown) |
| `watches` | each of their watches whose lock state is known this cycle: `true` on a wrist and unlocked, `false` locked (`considered` can be the snapshot from when a held place was set) |
| `zone`, `latitude`, `longitude`, `gps_accuracy`, `tracker` | the GPS side, carried whichever source is speaking |
| `distance_m` | from Home Assistant's home location, when there are coordinates |
| `gps_ignored` | `[{entity, reason}, …]` |

`device_tracker.<person>_sextant` says the same in Home Assistant's own
currency: `home` while presence is `here` or `quiet` (source type
`bluetooth_le`), `home` while a phone or watch is on the house's Wi-Fi
(source type `router`), the GPS fix after that (source type `gps`, so the
state is the zone), `not_home` with nothing usable. Add it to the person
entity, the map card, or a zone automation.

The tracker also says *when*: `arrived_at` while it reads home, `departed_at`
while away, ISO 8601 UTC, exactly one of the two set so the state and the
time agree (BLE lost them but GPS still has them in the home zone is still
home, and no departure). A departure is stamped at the last time any of the
person's things was heard, not when `away_after_secs` ran out - "left at
08:12" means 08:12 - and the quiet period is the grace, so someone heard
again within it never left. A departure GPS calls early (`gps_leave_m`) is
stamped the same way, at the last sighting. Both survive a restart, and they change only on an arrival or
a departure, so the recorder gets one row per event: trigger on the
attribute leaving `None` and the time is in the event
([recipe](recipes.md#when-someone-left)).

`sensor.sextant_household_floor` is the one floor everyone at home is on:
the floor's name, `mixed` when people are on more than one, `unknown` while
anyone at home is on no floor (lost, outside, or held home by Wi-Fi alone)
and `away` with nobody home. `floors` lists who is on each and `unplaced`
who is on none. Pets do not count. "Everyone has been upstairs for 20
minutes" is a state trigger on it, `to: Second Floor`, `for: "00:20:00"`.

### Events

The same arrivals and departures are on the event bus, for a trigger that
needs no state to compare:

| Event | Fired when | Data |
|---|---|---|
| `sextant_person_arrived` | a person's tracker goes from away to home | `person`, `source` (`ble`, `wifi` or `gps`), `time`, `people_home` |
| `sextant_person_left` | a person's tracker goes from home to away | `person`, `source` (what last had them home), `time`, `people_home` |
| `sextant_person_room_changed` | a person moves from one room to another while home (not on arriving or leaving) | `person`, `from_room`, `from_floor`, `room`, `floor` |
| `sextant_room_occupancy_changed` | a room's occupancy `state` changes between `clear`, `occupied` and `extended` | `entity_id`, `room`, `floor`, `area_id`, `state`, `previous`, `people`, `pets`, `sources`, `mode`, `dark`, `asleep` |
| `sextant_first_arrived` | an arrival into a house with nobody home | `person`, `source`, `time` |
| `sextant_everyone_left` | a departure leaves nobody home | `person` (the last to leave), `source`, `time` |

`time` is the tracker's `arrived_at` or `departed_at`, and `people_home` is
who is home after the change. "Everyone" is whoever was home: someone away
for the term does not hold `sextant_everyone_left` up. Pets make no events,
and neither does a person just added. In the first five minutes after a
restart or reload, while the GPS and Wi-Fi trackers load, only an arrival
on BLE or GPS fires (so the garage still opens). Departures, Wi-Fi
arrivals and room events wait, and a change that happened across the
restart fires once that time has passed.

```yaml
triggers:
  - trigger: event
    event_type: sextant_person_arrived
    event_data:
      person: person.alex
```

## Rooms

[How occupancy works](occupancy.md) explains how a room turns on and
off, with examples; this section lists the sensors and their attributes.

Each room also gets `binary_sensor.<room>_sextant_people_occupancy`, the same
answer without the pets: a cat's or dog's tag alone leaves it `off`, so
lights can switch off on it while the pets stay put. Radars, other sensors
and the force switch cannot tell a pet from a person, so they turn it `on`.

After a Home Assistant restart a room that was `on` stays `on` for up to ten
minutes while Sextant places things again, unless the first readings say it
is occupied; both room sensors carry over this way.

Floors and the house have people-only twins too: `binary_sensor.<floor>_sextant_floor_people_occupancy` and
`binary_sensor.sextant_house_people_occupancy`, rolled up from the rooms' people-only sensors.

Each room on the plan gets `binary_sensor.<room>_sextant_occupancy`
(device class occupancy): `on` while Sextant places a person or a pet in
it. What counts is the thing speaking for each person ([People](#people))
and each pet's tag; a watch left on the bedside table while its owner's
phone is in the kitchen is a watch, not a person, and a wallet on the
counter or luggage in a bedroom is listed but does not make the room
occupied. A thing nobody owns (a guest's phone) counts by its class. A
robot vacuum is not counted at all. A placed [mmWave
sensor](edit.md#mmwave-sensors) counts too: the room is `on` while the
radar has a track in it, device or no device, and stays `on` for the hold
after the radar loses everyone (`mmwave_hold_s`, 10 s, or the room's own
**Stays occupied for** on the Edit page). It answers the question a room automation asks - is
anyone in the Kitchen, and who - without a template over every thing's
sensor:

| Attribute | Value |
|---|---|
| `people` | the people placed in the room, by the thing that speaks for each |
| `pets` | the cats and dogs in it |
| `things` | every thing in it, by name, the ones heard lately first |
| `count` | how many people-bearing things and pets |
| `spots` | the spots they are in (the Couch, a bedside table) |
| `presence` | `here` while any of them was heard within `stale_after_secs`, `quiet` while all have gone quiet (the sensor stays `on` until they are `away`), `None` when empty |
| `radar` | how many people the mmWave sensors see in the room, held ones included; 1 when only the room's presence sensor says so |
| `unknown` | how many of the room's mmWave targets no tracked thing has claimed, held ones included: a guest, or someone without their phone. A pet's tag and a robot claim theirs; a pet without a tag counts. 0 when only the room's presence sensor says someone is there. It can read 1 while a phone's position lags its owner, so give an automation a `for:` |
| `held` | `true` while the room is `on` only because its hold has not run out since the radar lost everyone |
| `room`, `floor`, `area_id`, `floor_id` | the room, its floor, and the linked Home Assistant area and floor |

The sensor sits on a `<Room>` device that is put in the room's
linked area when it is first created, and left wherever you move it
afterwards. Two floors with a room of the same name get the floor in the
entity id (`binary_sensor.second_floor_office_sextant_occupancy`).

It is also the shape an occupancy aggregator wants as an input: [Area
Occupancy Detection](https://github.com/Hankanman/Area-Occupancy-Detection)
takes it as a custom binary sensor for the area and gets identity with it,
alongside the room's motion and media sensors.

`sensor.sextant_people_home` counts the people Sextant hears in the house
(presence `here` or `quiet`), with `home` and `away` listing them by name
and `pets_home` the pets, kept apart (a cat may be a person to Home
Assistant, but not to this count).

`sensor.sextant_habit_pauses` counts the habit pauses running
(`sextant.pause_habits`, for a holiday: see [positioning](positioning.md)),
with `pauses` listing each one's end and what it covers and `until` the
last end; 0 means the routines are in use.

Where a thing usually is at this hour (its routine, the same counts the
habit pulls use) is on its floor, room and spot sensors: `usual_floor` on
`_sextant_floor`; `usual_floor` and `usual_room` on `_sextant_room`;
`usual_floor`, `usual_room` and `usual_spot` on `_sextant_spot`; each with
`usual_share`, the fraction of this hour's time it spends there (a spot's
is of all the hour, so it is at most the room's). They are left out while
the hour has under about 20 minutes of history, while a habit pause
covers the thing and while it is away, so "the dog is usually upstairs
now" can be checked against where it is.

[Recipes](recipes.md) has automations and cards built on all of this.

## Map card

```yaml
type: custom:sextant-map-card
floor: Ground Floor
entities:            # thing keys as in /api/sextant/cords; omit for every tracked thing
  - alex_phone
title: Downstairs    # optional
height: 360          # px
circles: false       # the solver's distance circles
trails: true
labels: true
subzones: true       # draw spots
follow: false        # switch floors with the first entity
```

The card draws with the panel's renderer and the same subscription, so it
shows exactly what Live shows. `image` (a URL) or `map_file` (the name of a
file in `config/sextant_maps/`) overrides the floor's plan.

## API

- `GET /api/sextant/cords`: one row per thing (`ent` is the thing key)
  with its position (`cords`), confidence, the radii the solver used and
  their fit residual, `floor` and the floor probabilities (`floors`), the
  room (`zone`), the raw room, the lock state and speed, the spot and the
  spot shares (`sub_zones`), the anchor proxy, the estimator and the
  fingerprint telemetry (`fp`).
- `sextant/subscribe` over the websocket pushes the same payload plus proxy
  health once per positioning cycle:

  ```js
  hass.connection.subscribeMessage(
    (event) => console.log(event.positions, event.offline_receivers),
    { type: "sextant/subscribe" },
  );
  ```

  `cords` and `radii` arrive rounded to two decimals. Add `detail: false`
  to the subscribe message for slim rows (`ent`, `cords`, `zone`,
  `sub_zone`, `floor`, `conf`, `updated`, `outside`, `presence`, `kind`,
  `class`, `heading`), enough to draw a map without the solver circles:
  a few kilobytes a cycle instead of tens.
- Websocket commands, all request/response: `layout/get`, `layout/save`,
  `receivers`, `scanner_linking`, `beacon_links`, `adjust_zones`,
  `calibration/status`, `calibration/action`, `history/index`,
  `history/get`, `history/clear`, `kpi`, `kpi/baselines`,
  `kpi/baseline/save`, `kpi/baseline/delete`, `tuning/set`,
  `thing/tune`, `selftest`, `truth/mark`, `truth/list`,
  `truth/delete`, `truth/evaluate`, `truth/health`, `truth/apply`, `proxy/info`, `advice`,
  `snapshots/list`, `snapshots/restore`, `thing/forget`,
  `person/trackers/set`, and under `bermuda/`: `candidates`,
  `tracked`, `track`, `scanners`, `scanner_ranging`, `options`,
  `options/set`, `findmy`, `findmy/add`, `findmy/remove`, `tiles`,
  `tile_identities`, `tile/bind`, `tile/adopt`. All are prefixed
  `sextant/`.
- `GET /api/sextant/selftest` runs the leave-one-out self-test on demand.

## Services

| Service | Fields | Does |
|---|---|---|
| `sextant.start_calibration` | `floor`, `duration` (600) | sample one floor and solve |
| `sextant.cancel_calibration` | | stop a run or turn auto calibration off |
| `sextant.apply_corrections` | `floor` | apply the last solve |
| `sextant.reset_corrections` | `floor` | remove a floor's corrections |
| `sextant.set_auto_calibration` | `enabled` | continuous calibration on or off |
| `sextant.set_receiver_heights` | `heights` (slug → m), `default` | proxy mount heights |
| `sextant.set_thing_heights` | `heights` (thing → m) | carry heights |
| `sextant.set_floor_bias_field` | `floor`, `action` (`flat` / `paint` / `clear`), `value`, `area` or `points`, `mode`, `cell_m` | shape a floor's election bias by place; see [bias fields](positioning.md). Returns the field's shape |
| `sextant.set_tuning` | `settings`, `reset` | any [tuning key](tuning.md#tuning-reference); an unknown key or out-of-range value is refused with the allowed range |
| `sextant.release` | `thing` (the slug before `_sextant_room`) | let a thing go from a room or floor it is wrongly held in (a stationary lock, or shut in behind a door Sextant never saw open); the next update places it afresh. Each thing's device has a **Release** button (`button.<thing>_sextant_release`) that does the same |
| `sextant.get_map` | `floor` (optional) | returns the plan in metres (rooms with outlines, areas, neighbours, spots and proxies; no-go areas; access points; mmWave) and who and what is where now: every person and pet, and every thing with its room, spot, position and confidence. A floor with no scale yet comes back in pixels. For scripts, templates and an LLM that wants the house as data |

```yaml
action: sextant.get_map
data: {floor: Ground}
response_variable: house
# house.floors[0].rooms[*].occupants, house.things[*].room, ...
```

```yaml
action: sextant.set_tuning
data:
  settings: {position_estimator: fused, zone_switch_secs: 30}
```

```yaml
# Believe an upstairs fix that lands on the catwalk; doubt one out in the void.
action: sextant.set_floor_bias_field
data: {floor: Second Floor, action: paint, area: Catwalk, value: 1.4}
```
