// Pure: no Lit, so it loads in node tests.
/**
 * The "where is everyone" card's model: turns the Sextant location sensors
 * (and optional person and room occupancy entities) named in the card's
 * config into rows to draw.
 *
 * It reads only hass.states, and only the entities the config names. That is
 * what lets the card work behind Strimmer, which forwards a dashboard just the
 * entity ids written in its config.
 */
import { activityOf } from "./sextant-occupancy-data.js";
import { PRONOUNS } from "./sextant-pronouns.js";

// Confidence bands, as on the Occupancy page.
export function confLevel(conf) {
  if (!Number.isFinite(conf)) return null;
  if (conf >= 0.7) return { key: "confident", icon: "mdi:crosshairs-gps", color: "var(--green-color, #4caf50)", label: "Confident" };
  if (conf >= 0.4) return { key: "likely", icon: "mdi:crosshairs", color: "var(--amber-color, #ffc107)", label: "Likely" };
  return { key: "unsure", icon: "mdi:crosshairs-question", color: "var(--red-color, #f44336)", label: "Unsure" };
}

// "42m", "3h 5m", "2d 4h"; short drops the second unit.
export function fmtStay(seconds, short = false) {
  if (typeof seconds !== "number" || !(seconds >= 0)) return "";
  const m = Math.floor(seconds / 60);
  if (m < 1) return "now";
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60), d = Math.floor(h / 24);
  if (d >= 1) return short || h % 24 === 0 ? `${d}d` : `${d}d ${h % 24}h`;
  return short || m % 60 === 0 ? `${h}h` : `${h}h ${m % 60}m`;
}

const PET_CLASSES = new Set(["paw", "dog", "cat"]);
const BLANK = new Set(["unknown", "unavailable", "", null, undefined]);
const title = (s) => String(s).replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());

// Companion app activity states (iOS, then Android) that mean on the move.
const MOVING = {
  automotive: { label: "Driving", icon: "mdi:car-hatchback" }, in_vehicle: { label: "Driving", icon: "mdi:car-hatchback" },
  cycling: { label: "Cycling", icon: "mdi:bike" }, on_bicycle: { label: "Cycling", icon: "mdi:bike" },
  walking: { label: "Walking", icon: "mdi:walk" }, on_foot: { label: "Walking", icon: "mdi:walk" },
  running: { label: "Running", icon: "mdi:run" },
};

/** One entry of `entities:`, a string or {entity, person, name, pet, activity, place}, as an object. */
export function normEntry(e) {
  return typeof e === "string" ? { entity: e } : { ...(e || {}) };
}

/**
 * A new `entities:` entry for a location sensor, with its person (for photo and name) when
 * person.<same slug> exists, and the activity and geocoded-location sensors of the phone the
 * sensor tracks with (from the entity registry, `entities`), for "Driving near <town>" when away.
 */
export function withPerson(states, id, entities = {}) {
  const m = /^sensor\.(.+)_sextant_(?:person|pet)_location$/.exec(id || "");
  const person = m && states?.[`person.${m[1]}`] ? `person.${m[1]}` : null;
  const dev = entities[states?.[id]?.attributes?.tracker]?.device_id;
  const mine = dev ? Object.keys(entities).filter((x) => entities[x]?.device_id === dev) : [];
  // Android also has sleep activity sensors; its motion one is *_detected_activity, iOS's *_activity.
  const acts = mine.filter((x) => /^sensor\..+_activity$/.test(x) && !/sleep/.test(x));
  const activity = acts.find((x) => /_detected_activity$/.test(x)) || acts[0];
  // No Companion app sensors on the tracker's device: a Life360 tracker answers both itself.
  const tracker = states?.[id]?.attributes?.tracker;
  const l360 = "driving" in (states?.[tracker]?.attributes || {}) ? tracker : undefined;
  // A phone's geocoder, else a pet collar's address sensor (Tractive/TryFi: *_current_place_address).
  const place = mine.find((x) => /^sensor\..+_geocoded_location$/.test(x)) || mine.find((x) => /^sensor\..+_place_address$/.test(x)) || l360;
  // A Sextant tag's battery (a collar's): named so Strimmer forwards it; the glance and faces layouts flag it when low.
  const battery = m && states?.[`sensor.${m[1]}_sextant_battery`] ? `sensor.${m[1]}_sextant_battery` : null;
  const entry = { entity: id, ...(person && { person }), ...((activity || l360) && { activity: activity || l360 }), ...(place && { place }), ...(battery && { battery }) };
  return Object.keys(entry).length > 1 ? entry : id;
}

/**
 * A row per configured entity: name, picture, where, how long, how sure.
 * `now` is epoch seconds.
 */
export function whereRows(states, entries, now) {
  const rows = [];
  for (const raw of entries || []) {
    const e = normEntry(raw);
    const st = states?.[e.entity];
    if (!e.entity) continue;
    const a = st?.attributes || {};
    const person = e.person ? states?.[e.person] : undefined;
    const name = e.name || (person?.attributes?.friendly_name || "").split(" ")[0]
      || (a.friendly_name || "").replace(/ Location$/, "").split(" ")[0]
      || title(e.entity.split(".").pop().split("_")[0]);
    const pet = e.pet ?? (/_pet_location$/.test(e.entity) || PET_CLASSES.has(a.via_class));
    const room = BLANK.has(a.room) ? null : a.room;
    const floor = BLANK.has(a.floor) ? null : a.floor;
    let where, away = false, zone = null, moving = null, place = null, outside = false;
    if (!st || st.state === "unavailable") where = "Unavailable";
    // A dog in the garden: home, in no room (heard faintly, or her collar says home while no proxy hears her).
    else if (a.kind === "outside") { outside = true; where = "Outside"; }
    else if (a.kind === "zone" || a.presence === "away") {
      away = true;
      zone = a.zone && a.zone !== "not_home" ? title(a.zone) : null;
      // A Companion app activity sensor, or a Life360 tracker (its driving flag; its state is a zone, not an activity).
      const act = e.activity ? states?.[e.activity] : null;
      moving = !act || BLANK.has(act.state) ? null
        : e.activity.startsWith("device_tracker.") ? (act.attributes?.driving === true ? MOVING.automotive : null)
        : MOVING[String(act.state).toLowerCase()] || null;
      const gs = e.place ? states?.[e.place] : null;
      const g = gs && !BLANK.has(gs.state) ? gs.attributes || {} : {};  // a dead geocoder keeps its last town
      // A geocoder's town and state; a Life360 tracker's named place, else its street and state.
      place = [g.Locality ?? g.locality, g["Administrative Area"] ?? g.administrative_area ?? g.admin_area].filter((x) => x && x !== "N/A").join(", ")
        // Life360 lagging at its home place: not a place to show. Its places end in " (<circle name>)": dropped.
        || (gs?.state !== "home" && typeof g.place === "string" && ("driving" in g ? g.place.replace(/\s*\([^()]*\)$/, "") : g.place))
        || g.address
        // A sensor whose state is the address itself (a pet collar's).
        || (gs && !BLANK.has(gs.state) && gs.state !== "N/A" && !e.place.startsWith("device_tracker.") ? gs.state : "");
      place ||= null;
      where = zone || (moving ? `${moving.label}${place ? ` near ${place}` : ""}` : place || "Away");
    } else where = room || title(st.state);
    // settled_conf is conf lifted by a long stay while heard (rooms.settled_confidence); a held fix is a frozen
    // position, so its stay is no fresh evidence and only its own conf counts.
    const shown = typeof a.settled_conf === "number" && a.source !== "held" ? a.settled_conf : a.conf;
    rows.push({
      id: e.entity, name, pronouns: e.pronouns || null, pet, away, outside, zone: !!zone, moving, place: zone ? null : place,
      picture: person?.attributes?.entity_picture || null,
      where, room: away || !st || st.state === "unavailable" ? null : outside ? "Outside" : room, spot: away || !st || st.state === "unavailable" ? null : (a.spot || null),
      floor: away ? null : floor,
      // Away has no since: time since the sensor last changed, when they left or reached the zone.
      stay: typeof a.since === "number" ? now - a.since : (away || outside) && st?.last_changed ? now - Date.parse(st.last_changed) / 1000 : null,
      conf: typeof shown === "number" ? shown : null,
      level: away || !st || st.state === "unavailable" ? null : confLevel(shown),  // an unavailable sensor keeps its last conf: no ring for it
      via: a.via_class || null, source: a.source || null,
      // The phone speaking for them says it is in use (true) or locked (false); null for anything else.
      in_use: a.via_class === "phone" && typeof a.phones?.[a.via] === "boolean" ? a.phones[a.via] : null,
      // A GPS collar: the dog's card even when no tag is heard (via_class comes from the tag, so it is null then).
      roams: pet && (a.via_class === "dog" || !!a.tracker),
      distance: away && typeof a.distance_m === "number" ? a.distance_m : null,
      // A motion collar's resting / moving ({label, icon}); none away, where the collar is not heard.
      activity: away || !st || st.state === "unavailable" ? null : activityOf(a),
      battery: e.battery && /^\d+(\.\d+)?$/.test(states?.[e.battery]?.state ?? "") ? Number(states[e.battery].state) : null,
    });
  }
  return rows;
}

/** A room named after the row's own person in their words: "Eilee's Room" is "Her Room" on Eilee's tile, given
 *  her entry's `pronouns: she`. Without pronouns, or another's room, the room as it is. */
export function ownRoom(room, name, pronouns) {
  const poss = PRONOUNS[pronouns]?.poss;
  const straight = (x) => x.replace(/’/g, "'");  // "O’Neil’s Room" is O'Neil's
  const m = poss && room && name && straight(room).match(new RegExp(`^${straight(name).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}'s? (.+)$`, "i"));
  return m ? `${poss[0].toUpperCase()}${poss.slice(1)} ${m[1]}` : room;
}

/** A spot without the room's name at its start: "Eilee Bedside Table" in "Eilee's Room" is "Bedside Table",
 *  "Room Divider" in the Great Room stays; a spot that says only what the room does ("Kitchen") is null. */
export function spotIn(spot, room) {
  if (!spot || !room) return spot || null;
  const bare = (w) => w.toLowerCase().replace(/['’]s?$/, "");
  const said = room.split(/\s+/).map(bare), words = spot.split(/\s+/);
  let i = 0;
  while (i < words.length && i < said.length && bare(words[i]) === said[i]) i++;
  return words.slice(i).join(" ") || null;
}

/** The one most precise place for a row: its spot, room, floor, else "Home"; away keeps its away line. */
export function preciseWhere(r) {
  // Without its room beside it a spot keeps the room's words, and drops only the row's own name ("Socks Basket" is Basket for Socks).
  return r.away || r.where === "Unavailable" ? r.where : (r.spot && spotIn(r.spot, r.name)) || ownRoom(r.room, r.name, r.pronouns) || r.floor || "Home";
}

/** The mode of the room a row is in, from the listed room occupancy sensors: the one for its room,
 *  on its floor when the sensor names one. Null away, outside, or with no mode on. */
export function roomMode(r, roomStates = []) {
  if (r.away || r.outside || !r.room) return null;
  const s = roomStates.find((x) => x?.attributes?.room === r.room && (!x.attributes.floor || x.attributes.floor === r.floor));
  return s?.attributes?.mode || null;
}

/** Occupied rooms in order of first appearance, each with its rows and room mode. Away people are left out: away is not a room. */
export function groupRooms(rows, roomStates = []) {
  const modes = new Map(roomStates.filter(Boolean).map((s) => [s.attributes?.room, s.attributes?.mode]));
  const out = new Map();
  for (const r of rows) {
    if (r.away) continue;
    const key = r.room || r.where;
    if (!out.has(key)) out.set(key, { room: key, floor: r.floor, mode: modes.get(key) || null, rows: [] });
    out.get(key).rows.push(r);
  }
  return [...out.values()];
}

/**
 * The strip's chips: people one each; pets of one class on one floor fold
 * into a cluster ("3 cats") when there are at least `fold` of them.
 */
export function stripChips(rows, fold = 2) {
  const chips = [], groups = new Map();
  for (const r of rows) {
    if (!r.pet || !r.via || r.away) { chips.push({ kind: "one", row: r }); continue; }
    const key = `${r.via}|${r.floor || ""}`;
    if (!groups.has(key)) { const g = { kind: "many", cls: r.via, floor: r.floor, rows: [] }; groups.set(key, g); chips.push(g); }
    groups.get(key).rows.push(r);
  }
  return chips.flatMap((c) => c.kind === "many" && c.rows.length < fold ? c.rows.map((row) => ({ kind: "one", row })) : [c]);
}

/** People (not pets, not away) in the same room and floor as each pet placed confidently from a live reading
 *  (not held), by pet id: "Fry is with David". */
export function petCompany(rows) {
  const people = rows.filter((r) => !r.pet && placed(r));
  return new Map(rows.filter((r) => r.pet).map((p) => [p.id, placed(p) ? people.filter((r) => r.room === p.room && r.floor === p.floor) : []]));
}

// The same bar for both sides of company: in a room, a live fix, and at least Likely (amber or green) - a red ring is no proof of either.
const placed = (r) => !r.away && !r.outside && r.room && r.source !== "held" && (r.level?.key === "confident" || r.level?.key === "likely");

/** For each person and dog, the other people and dogs in the same room and floor, by the same bar as petCompany,
 *  by row id: glance's "with Michelle". Pets that don't roam are left out; they have tiles of their own under the people. */
export function roomCompany(rows) {
  const big = rows.filter((r) => (!r.pet || r.roams) && placed(r));
  return new Map(rows.filter((r) => !r.pet || r.roams).map((p) => [p.id, placed(p) ? big.filter((r) => r.id !== p.id && r.room === p.room && r.floor === p.floor) : []]));
}

/** "David", "David and Michelle", "David, Michelle +1". */
export function joinNames(names) {
  return names.length < 3 ? names.join(" and ") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
}

// US states, as a geocoder ("OH") or a tracker's address ("Ohio") ends a place.
const US_STATE = new RegExp(`, (${["AL","AK","AZ","AR","CA","CO","CT","DE","DC","FL","GA","HI","ID","IL","IN","IA","KS","KY","LA","ME","MD","MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ","NM","NY","NC","ND","OH","OK","OR","PA","RI","SC","SD","TN","TX","UT","VT","VA","WA","WV","WI","WY",
  "Alabama","Alaska","Arizona","Arkansas","California","Colorado","Connecticut","Delaware","Florida","Georgia","Hawaii","Idaho","Illinois","Indiana","Iowa","Kansas","Kentucky","Louisiana","Maine","Maryland","Massachusetts","Michigan","Minnesota","Mississippi","Missouri","Montana","Nebraska","Nevada","New Hampshire","New Jersey","New Mexico","New York","North Carolina","North Dakota","Ohio","Oklahoma","Oregon","Pennsylvania","Rhode Island","South Carolina","South Dakota","Tennessee","Texas","Utah","Vermont","Virginia","Washington","West Virginia","Wisconsin","Wyoming"].join("|")})$`);
/** A place without its trailing US state: "Valley Parkway Connector, Ohio" → "Valley Parkway Connector"; anything else as it is. */
export function dropState(place) {
  return place.replace(US_STATE, "");
}

/** Distance from home, short: "800 m", "3.2 km", "41 km". */
export function fmtDistance(m) {
  if (typeof m !== "number" || !(m >= 0)) return "";
  return m < 1000 ? `${Math.round(m / 10) * 10} m` : m < 10000 ? `${(m / 1000).toFixed(1)} km` : `${Math.round(m / 1000)} km`;
}

/** Columns for n faces at most max across, so every row is full or one short: 5 at 3 → 3 (3 + 2), 6 at 4 → 3 (3 + 3). */
export function balancedCols(n, max) {
  return n > 0 ? Math.ceil(n / Math.ceil(n / Math.max(1, max))) : 1;
}

const FLOOR_PALETTE = ["#26a69a", "#9575cd", "#ffa726", "#42a5f5", "#ec407a", "#9ccc65", "#8d6e63", "#78909c"];
/** A floor's colour: the card's floor_colors entry, else one picked by its name, so every card agrees. */
export function floorColor(floor, colors = {}) {
  if (!floor) return null;
  if (colors?.[floor]) return colors[floor];
  let h = 0;
  for (const c of String(floor)) h = (h * 31 + c.codePointAt(0)) >>> 0;
  return FLOOR_PALETTE[h % FLOOR_PALETTE.length];
}
