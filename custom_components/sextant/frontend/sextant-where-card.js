/**
 * Sextant "where is everyone" card for Lovelace.
 *
 *   type: custom:sextant-where-card
 *   layout: tiles                # tiles | rooms | strip | rings | pets | glance | faces
 *   columns: 2                   # tiles (2), rings (4), pets' tiles (2), glance's pets (2), faces at most (3)
 *   height: calc(100vh - 24px)   # optional (glance, faces): fill this height, as a dashboard column
 *   floor_colors:                # optional (faces): a floor's ring; else one picked by its name
 *     Basement: "#ffa726"
 *   show_floor: true             # optional: the floor when there is no spot (tiles, rings, rooms)
 *   precise: true                # optional: one line, the spot, else room, else floor, else Home (tiles, rings, strip)
 *   entities:
 *     - entity: sensor.david_coulson_sextant_person_location
 *       person: person.david_coulson   # photo and name (optional)
 *       name: David                    # optional
 *       activity: sensor.davids_iphone_activity           # optional: "Driving near …" when away
 *       place: sensor.davids_iphone_geocoded_location     # optional: the town when away
 *       battery: sensor.meg_sextant_battery               # optional (glance, faces): a badge when 20% or less
 *       pronouns: she                                     # optional (glance, faces): he | she | they; "Eilee's Room" is "Her Room" on her own tile
 *       # either key may instead name a Life360 tracker (device_tracker.*): its driving flag, its place or address
 *     - sensor.meg_sextant_pet_location
 *   # pets: the pets only; each dog gets a card of its own (inside, outside or away). People listed
 *   # are not drawn: a pet in a room with one of them shows their face and "with David".
 *   rooms:                       # optional: room occupancy sensors, for modes (rooms layout; rings: a badge;
 *                                # glance: only with mode_style, people only)
 *     - binary_sensor.great_room_sextant_occupancy
 *   mode_in_pill: true           # optional (rings): the mode icon in the time pill, not a badge
 *   hide_time: true              # optional (rings): no time pill under the face
 *   ring_style: arc              # optional: the confidence ring's glow: arc (the filled part glows), comet (a lit
 *                                # tip at the confidence), scaled (surer glows brighter) or plain (no glow, no pulse)
 *   pulse_minutes: 5             # optional: the glow pulses this long after a room change; 0 never pulses
 *                                # (not faces, whose ring is the floor's; glance has a coloured bar by the photo instead of a ring, so no ring_style)
 *   bar_color: full              # optional (glance): the confidence bar's colour: full, pastel (half white) or muted (40% grey)
 *   mode_style: pill             # optional (glance, with rooms): a person's room mode as a pill beside their name or a badge
 *                                # in the tile's corner; unset shows none. Pets never get one.
 *
 * Every entity the card reads is named in its config and read from
 * hass.states only (no websocket calls, no registries), so it works behind
 * Strimmer, which forwards a dashboard just the entity ids its config names.
 *
 * Resource: /sextant/v/<version>/sextant-where-card.js (module); see docs/recipes.md.
 */
import { LitElement, html, css, nothing } from "./lit.js";
import { classIcon } from "./sextant-ui.js";
import { whereRows, groupRooms, roomMode, stripChips, fmtStay, normEntry, withPerson, preciseWhere, petCompany, roomCompany, ownRoom, spotIn, joinNames, dropState, fmtDistance, balancedCols, floorColor } from "./sextant-where.js";
import { forwardHaContext, loadHaEditors, entityOptions } from "./sextant-ha-editors.js";
import { spotInRoom } from "./sextant-occupancy-data.js";

const MODE_ICONS = { sleep: "mdi:sleep", tv: "mdi:television-play", cooking: "mdi:chef-hat", gaming: "mdi:controller" };
const modeIcon = (mode) => MODE_ICONS[String(mode).toLowerCase()] || "mdi:home-variant-outline";
const SOURCE_ICONS = { ble: "mdi:bluetooth", wifi: "mdi:wifi", gps: "mdi:map-marker-radius" };
const LAYOUTS = ["tiles", "rooms", "strip", "rings", "pets", "glance", "faces"];
const RING_STYLES = ["arc", "comet", "scaled", "plain"];
const BAR_COLORS = ["full", "pastel", "muted"];
const MODE_STYLES = ["pill", "badge"];
const LOW_BATTERY = 20;
const colsOf = (c, d) => Math.max(1, Math.floor(Number(c)) || d);
// Glance and faces: people and dogs get the big place; the other pets the small one.
const big = (r) => !r.pet || r.roams;

class SextantWhereCard extends LitElement {
  static properties = { hass: { attribute: false }, _config: { state: true }, _tick: { state: true } };

  static getConfigElement() { return document.createElement("sextant-where-card-editor"); }

  static getStubConfig(hass) {
    const ids = Object.keys(hass?.states || {}).filter((id) => /_sextant_(person|pet)_location$/.test(id));
    return { layout: "tiles", entities: ids };
  }

  setConfig(config) {
    if (!Array.isArray(config?.entities) || !config.entities.length) throw new Error("entities: list the Sextant location sensors to show");
    if (config.layout && !LAYOUTS.includes(config.layout)) throw new Error(`layout: one of ${LAYOUTS.join(", ")}`);
    if (config.ring_style != null && !RING_STYLES.includes(config.ring_style)) throw new Error(`ring_style: one of ${RING_STYLES.join(", ")}`);
    if (config.pulse_minutes != null && !(Number.isFinite(config.pulse_minutes) && config.pulse_minutes >= 0)) throw new Error("pulse_minutes: minutes, 0 or more (0 never pulses)");
    if (config.rooms != null && !Array.isArray(config.rooms)) throw new Error("rooms: a list of room occupancy sensors");
    if (config.mode_style != null && !MODE_STYLES.includes(config.mode_style)) throw new Error(`mode_style: one of ${MODE_STYLES.join(", ")}`);
    if (config.bar_color != null && !BAR_COLORS.includes(config.bar_color)) throw new Error(`bar_color: one of ${BAR_COLORS.join(", ")}`);
    this._config = { layout: "tiles", ...config };
    this.setAttribute("ring", this._config.ring_style || "arc");
    this.setAttribute("bar", this._config.bar_color || "full");
    this.style.height = ["glance", "faces"].includes(this._config.layout) && this._config.height ? String(this._config.height) : "";
  }

  getCardSize() {
    const n = this._config?.entities?.length || 1;
    if (this._config?.layout === "pets") {
      const rows = this.hass ? whereRows(this.hass.states, this._config.entities, Date.now() / 1000).filter((r) => r.pet) : [];
      const dogs = rows.filter((r) => r.roams).length;
      return dogs * 2.4 + Math.ceil((this.hass ? rows.length - dogs : n) / (this._config.columns || 2)) * 2;
    }
    return { tiles: Math.ceil(n / (this._config.columns || 2)) * 1.4, rooms: n, strip: 1, rings: 3, glance: n * 1.5, faces: this._faceLines() * 2.5 }[this._config?.layout] || 3;
  }

  // Stays are drawn as "42m": redraw each minute even when no state changes.
  connectedCallback() { super.connectedCallback(); this._timer = setInterval(() => { this._tick = Date.now(); }, 60000); }
  disconnectedCallback() { super.disconnectedCallback(); clearInterval(this._timer); }
  // Rings and faces: a room line too long for its cell shrinks from its own size in half-pixel steps, down
  // to 10px, before it ends in "…".
  // shortcut: refits on the next render (a state change or the minute tick), not on a resize.
  updated() {
    for (const el of this.renderRoot.querySelectorAll(".cell .room, .fcell .room")) {
      if (!el.clientWidth) continue;  // hidden (another tab, a closed popup): the minute tick fits it once shown
      el.style.fontSize = "";
      const base = parseFloat(getComputedStyle(el).fontSize);
      for (let px = base - 0.5; px >= 10 && el.scrollWidth > el.clientWidth; px -= 0.5) el.style.fontSize = `${px}px`;
    }
  }

  _more(id) { this.dispatchEvent(new CustomEvent("hass-more-info", { detail: { entityId: id }, bubbles: true, composed: true })); }

  // A motion collar's activity: one icon after the name, the word in its tooltip.
  _act(r) { return r.activity ? html`<ha-icon class="act ${r.activity.key}" icon=${r.activity.icon} title=${r.activity.label}></ha-icon>` : nothing; }

  // The confidence ring: its colour and fill, and its classes, lit (a confidence to glow) and moved (in this room
  // for less than pulse_minutes, default 5, 0 is off). Away has no Sextant confidence (GPS placed them, or nothing
  // did): a full grey ring.
  _conf(r) {
    const pulse = this._config.pulse_minutes ?? 5;
    const moved = r.level && pulse > 0 && r.stay != null && r.stay < pulse * 60;
    return {
      style: r.level ? `--c:${r.level.color};--p:${Math.round(r.conf * 100)}` : r.away ? "--c:var(--disabled-text-color, #bdbdbd);--p:100" : "--c:var(--divider-color);--p:0",
      cls: `${r.level ? "lit" : ""} ${moved ? "moved" : ""}`,
      title: r.level ? `${r.level.label} ${Math.round(r.conf * 100)}%` : "",
    };
  }

  _avatar(r, size = "", badge = false, mode = null) {
    const fallback = r.pet ? html`<ha-icon icon=${classIcon(r.via) || "mdi:paw"}></ha-icon>` : r.name[0];
    const badgeIcon = typeof badge === "string" ? badge : r.moving?.icon || (r.away ? SOURCE_ICONS[r.source] || "mdi:home-export-outline" : classIcon(r.via));
    // As on the house's Mushroom person cards: green home, blue in a named zone, orange on the move, red away.
    // Home on a phone that says it is locked: blue, green only while it is in use.
    const bc = !r.away ? (r.in_use === false && !r.moving ? "var(--blue-color, #2196f3)" : "") : r.zone ? "var(--blue-color, #2196f3)" : r.moving ? "var(--orange-color, #ff9800)" : "var(--red-color, #f44336)";
    const k = this._conf(r);
    return html`<span class="ring ${k.cls} ${size}" style=${k.style} title=${k.title}>
      <span class="av">${r.picture ? html`<img src=${r.picture} alt="">` : fallback}</span>
      ${badge && badgeIcon ? html`<span class="badge" style=${bc ? `background:${bc}` : ""}><ha-icon icon=${badgeIcon}></ha-icon></span>` : nothing}
      ${mode ? html`<span class="badge mode" title=${mode}><ha-icon icon=${modeIcon(mode)}></ha-icon></span>` : nothing}</span>`;
  }

  // The headline: where they are, or with precise only the most precise place. On the move with a
  // town, only the town (split): the badge already shows the activity.
  _where(r, split = true) {
    if (r.away) return split && r.moving && r.place ? r.place : r.where;
    return this._config.precise ? preciseWhere(r) : split ? ownRoom(r.where, r.name, r.pronouns) : r.where;
  }
  // The line under it: the spot, else the floor when show_floor is on; none with precise, and none
  // away, where the place takes both lines (a long address) and the badge shows the activity.
  // The spot without the room's or the person's name: "David Bedside Table" is "Bedside Table".
  _sub(r) {
    if (r.away || this._config.precise) return "";
    return this._spot(r) || (this._config.show_floor ? r.floor : null) || "";
  }
  // The spot in the room's and the row's own words ("Socks Basket" is "Basket" for Socks, not for David); null when it only repeats the room.
  _spot(r) {
    const spot = r.spot && spotInRoom(r.spot, r.where, r.name);
    return spot && spot !== r.where ? spot : null;
  }
  // One line for a row: its spot, else its room, each in its own words; away, where it is.
  _place(r) {
    return r.away ? r.where : this._config.precise ? preciseWhere(r) : this._spot(r) || ownRoom(r.where, r.name, r.pronouns);
  }

  _tiles(rows) {
    const sub = (r) => this._sub(r);
    return html`<div class="tiles" style="--cols:${this._config.columns || 2}">${rows.map((r) => html`
      <button class="tile" @click=${() => this._more(r.id)}>${this._avatar(r, "", true)}
        <span class="txt"><span class="n"><span class="nm">${r.name}</span>${this._act(r)}<span class="stay">${fmtStay(r.stay, true)}</span></span>
        <span class="room ${sub(r) ? "" : "two"}" title=${this._where(r, false)}>${this._where(r)}</span>
        ${sub(r) ? html`<span class="sub" title=${r.spot || sub(r)}>${sub(r)}</span>` : nothing}</span></button>`)}</div>`;
  }

  // Three faces fill the 90px column; with more, two and a "+N" that names the rest.
  _roomFaces(rows) {
    if (rows.length <= 3) return rows.map((r) => this._avatar(r, "sm"));
    const rest = rows.slice(2);
    return html`${rows.slice(0, 2).map((r) => this._avatar(r, "sm"))}<span class="ring sm more" style="--c:var(--divider-color);--p:0" title=${joinNames(rest.map((r) => r.name))}><span class="av">+${rest.length}</span></span>`;
  }

  _rooms(rows) {
    const rooms = groupRooms(rows, (this._config.rooms || []).map((id) => this.hass.states[id]));
    return html`<div>${rooms.map((g) => html`<div class="rrow">
      <span class="stack">${this._roomFaces(g.rows)}</span>
      <span class="rbody"><span class="rtitle">${g.room}<span class="fl">${this._config.show_floor ? g.floor || "" : ""}</span>
        ${g.mode ? html`<span class="fact"><ha-icon icon=${modeIcon(g.mode)}></ha-icon>${g.mode}</span>` : nothing}</span>
      <span class="who">${g.rows.map((r) => html`<button class="link" @click=${() => this._more(r.id)}><b>${r.name}</b>${this._act(r)}${this._spot(r) ? ` at ${this._spot(r)}` : ""} ${fmtStay(r.stay, true)}</button>`)}</span></span></div>`)}</div>`;
  }

  _strip(rows) {
    return html`<div class="strip">${stripChips(rows).map((c) => c.kind === "one"
      ? html`<button class="chip" @click=${() => this._more(c.row.id)}>${this._avatar(c.row, "xs")}${c.row.name}${this._act(c.row)} · ${c.row.away ? this._where(c.row, false) : this._where(c.row)}<span class="stay">${fmtStay(c.row.stay, true)}</span></button>`
      : html`<span class="chip" title=${c.rows.map((r) => `${r.name}: ${this._place(r)}`).join("\n")}><span class="stack">${c.rows.map((r) => this._avatar(r, "xs"))}</span>${c.rows.length} ${c.cls}s · ${c.floor || "?"}</span>`)}</div>`;
  }

  // A person's face with the time there; the room's mode is a badge under the device badge, or in the pill.
  _ring(r, mode) {
    const pill = mode && this._config.mode_in_pill, stay = this._config.hide_time ? null : r.stay;
    return html`${this._avatar(r, "lg", true, pill ? null : mode)}${stay != null || pill ? html`<span class="t">${pill
      ? html`<ha-icon title=${mode} icon=${modeIcon(mode)}></ha-icon>` : nothing}${stay != null ? fmtStay(stay, true) : ""}</span>` : nothing}`;
  }

  // One line for the room, so a long away place doesn't make the whole row taller: the town without its state,
  // shrunk to fit (updated), the full place in the tooltip.
  _rings(rows) {
    const people = rows.filter((r) => !r.pet), pets = rows.filter((r) => r.pet);
    const roomStates = (this._config.rooms || []).map((id) => this.hass.states[id]);
    return html`<div><div class="rings" style="--cols:${this._config.columns || 4}">${people.map((r) => html`
      <button class="cell" @click=${() => this._more(r.id)}>${this._ring(r, roomMode(r, roomStates))}
        <span class="n">${r.name}</span><span class="room" title=${this._where(r, false)}>${r.away && r.place ? dropState(r.place) : this._where(r)}</span>
        ${this._sub(r) ? html`<span class="sub">${this._sub(r)}</span>` : nothing}</button>`)}</div>
      ${pets.length ? html`<div class="pets">${pets.map((r) => html`<button class="pet" @click=${() => this._more(r.id)}>${this._avatar(r, "xs")}${r.name}${this._act(r)} <span class="sub">${this._place(r)}</span></button>`)}</div>` : nothing}</div>`;
  }

  // Pets: each dog a card (inside, outside or away; where; trackers), the rest as tiles. A person in the same
  // room puts "with David" under the pet; people themselves are not drawn.
  _pets(rows) {
    const company = petCompany(rows), pets = rows.filter((r) => r.pet);
    const dogs = pets.filter((r) => r.roams), rest = pets.filter((r) => !r.roams);
    const withChip = (r) => {
      const w = company.get(r.id) || [];
      return w.length ? html`<span class="with" title=${`with ${joinNames(w.map((x) => x.name))}`}>${w.map((x) => html`<span>${x.name}</span>`)}</span>` : nothing;
    };
    const where = (r) => r.away ? this._where(r) : this._place(r);
    const dog = (r) => {
      const state = r.where === "Unavailable" ? null : r.away ? "away" : r.outside ? "outside" : "inside";
      // The badge says how she was placed (Bluetooth, Wi-Fi, GPS); away it is the usual away badge.
      return html`<button class="dog" @click=${() => this._more(r.id)}>${this._avatar(r, "xl", r.away || r.moving ? true : SOURCE_ICONS[r.source] || false)}
        <span class="txt"><span class="head"><span class="n">${r.name}${this._act(r)}</span>
          ${state ? html`<span class="st on ${state}">${state[0].toUpperCase() + state.slice(1)}</span>` : nothing}</span>
          <span class="room ${r.away ? "two" : ""}" title=${this._where(r, false)}>${where(r)}${fmtStay(r.stay, true) ? html` <span class="stay">· ${fmtStay(r.stay, true)}</span>` : nothing}${r.distance != null ? html` <span class="stay">· ${fmtDistance(r.distance)}</span>` : nothing}</span>
          ${withChip(r)}</span></button>`;
    };
    return html`${dogs.map(dog)}${rest.length ? html`<div class="ptiles ${dogs.length ? "below" : ""}" style="--cols:${this._config.columns || 2}">${rest.map((r) => html`
      <button class="ptile" @click=${() => this._more(r.id)}>${this._avatar(r, "xl")}
        <span class="txt"><span class="n"><span class="nm">${r.name}</span>${this._act(r)}</span>
          <span class="rline"><span class="room ${r.away ? "two" : ""}" title=${this._where(r, false)}>${where(r)}</span>${fmtStay(r.stay, true) ? html`<span class="stay">· ${fmtStay(r.stay, true)}</span>` : nothing}</span>${withChip(r)}</span></button>`)}</div>` : nothing}`;
  }

  // Glance and faces: the photo with only what a glance needs on it, a moon while a collar rests and the
  // battery when low; the ring (faces) is the floor's colour, grey away. Glance puts the moon in the tile's corner instead,
  // and with conf puts the confidence as a coloured bar down the photo's left edge.
  _gface(r, ring = false, rest = true, conf = false) {
    const fc = r.away ? "var(--disabled-text-color, #bdbdbd)" : floorColor(r.floor, this._config.floor_colors);
    const fallback = r.pet ? html`<ha-icon icon=${classIcon(r.via) || "mdi:paw"}></ha-icon>` : r.name[0];
    const low = r.battery != null && r.battery <= LOW_BATTERY;
    const k = conf ? this._conf(r) : null;
    return html`<span class="gf ${ring ? "ring-f" : ""} ${k ? `bar ${k.cls}` : ""}" style=${k ? k.style : ring && fc ? `--fc:${fc}` : ""} title=${k ? k.title : ""}>
      <span class="av">${r.picture ? html`<img src=${r.picture} alt="">` : fallback}</span>
      ${rest ? this._rest(r) : nothing}
      ${low ? html`<span class="gb low" title="Battery ${Math.round(r.battery)}%">${Math.round(r.battery)}%</span>` : nothing}</span>`;
  }

  _rest(r) { return r.activity?.key === "still" ? html`<span class="gb rest" title=${r.activity.label}><ha-icon icon=${r.activity.icon}></ha-icon></span>` : nothing; }

  // Where, for a glance: the room (spot with precise), or away the zone or town.
  _gwhere(r) { return r.away ? (r.place && !r.zone ? dropState(r.place) : r.where) : this._config.precise ? preciseWhere(r) : ownRoom(r.where, r.name, r.pronouns); }
  // Glance: a tile per person (and dog), a square photo along its left edge, the name, the room large, and under it
  // the time there, the spot and who else is in the room (away: the distance and what the phone is doing); the other
  // pets as smaller tiles, two across, the room on up to two lines. With height, the tiles share it, a person's 3 to a pet row's 2.
  // With mode_style and rooms, a person (not a pet) shows their room's mode as a pill by their name or a corner badge.
  _glance(rows) {
    const people = rows.filter(big), pets = rows.filter((r) => !big(r)), company = roomCompany(rows);
    const ms = this._config.mode_style, roomStates = !ms ? [] : (this._config.rooms || []).map((id) => this.hass.states[id]);
    const modeOf = (r) => (ms && !r.pet ? roomMode(r, roomStates) : null);
    const cols = colsOf(this._config.columns, 2), petRows = Math.ceil(pets.length / cols);
    const fill = this._config.height ? `grid-template-rows:${[people.length && `repeat(${people.length}, 3fr)`, petRows && `repeat(${petRows}, 2fr)`].filter(Boolean).join(" ")}` : "";
    const line3 = (r) => {
      const w = company.get(r.id) || [];
      return (r.away ? [fmtDistance(r.distance), r.place && r.moving?.label]  // the room line is the town then, so "Driving" goes here
        : [fmtStay(r.stay, true), !this._config.precise && spotIn(spotIn(r.spot, r.room), r.name), w.length && `with ${joinNames(w.map((x) => x.name))}`]).filter(Boolean).join(" · ");
    };
    const tile = (r, cls, m = modeOf(r)) => html`<button class="gt ${cls} ${r.away ? "away" : ""} ${r.activity?.key === "still" ? "resting" : ""} ${m && ms === "badge" ? "moded" : ""}" @click=${() => this._more(r.id)}>${this._gface(r, false, false, true)}${this._rest(r)}
      ${m && ms === "badge" ? html`<span class="mb" title=${m}><ha-icon icon=${modeIcon(m)}></ha-icon></span>` : nothing}
      <span class="txt">${cls !== "big" ? nothing : m && ms === "pill"  // the pill sits by the name so the room keeps the whole line
          ? html`<span class="nm m"><span class="rt">${r.name}</span><span class="mp"><ha-icon icon=${modeIcon(m)}></ha-icon><span class="mt">${m}</span></span></span>`
          : html`<span class="nm">${r.name}</span>`}
        <span class="room" title=${this._where(r, false)}>${this._gwhere(r)}</span>
        ${cls === "big" ? (line3(r) ? html`<span class="l3" title=${line3(r)}>${line3(r)}</span>` : nothing)
          : html`<span class="nm">${r.name}${fmtStay(r.stay, true) ? ` · ${fmtStay(r.stay, true)}` : ""}</span>`}</span></button>`;
    return html`<div class="glance ${fill ? "fill" : ""}" style="--cols:${cols};${fill}">${people.map((r) => tile(r, "big"))}${pets.map((r) => tile(r, "small"))}</div>`;
  }

  // Faces: photos ringed in their floor's colour, the room under each and the name under that; people (and
  // dogs) above the line, pets below. Each part takes the fewest rows the column limit allows, spread as
  // evenly as they go (5 is 3 + 2, not 3 + 1 + 1), the short row centred; with height, the faces grow to fill it.
  _faces(rows) {
    const max = colsOf(this._config.columns, 3);
    const part = (rs, cls) => {
      const cols = balancedCols(rs.length, max), lines = Math.ceil(rs.length / cols);
      return html`<div class="fpart ${cls}" style="--cols:${cols};--lines:${lines}">${rs.map((r) => html`
        <button class="fcell ${r.away ? "away" : ""}" @click=${() => this._more(r.id)}><span class="fbox">${this._gface(r, true)}</span>
          <span class="room" title=${this._where(r, false)}>${this._gwhere(r)}</span><span class="nm">${r.name}</span></button>`)}</div>`;
    };
    const people = rows.filter(big), pets = rows.filter((r) => !big(r));
    return html`<div class="faces ${this._config.height ? "fill" : ""}">${people.length ? part(people, "big") : nothing}
      ${people.length && pets.length ? html`<hr>` : nothing}${pets.length ? part(pets, "small") : nothing}</div>`;
  }

  _faceLines() {
    const rows = this.hass ? whereRows(this.hass.states, this._config.entities, Date.now() / 1000) : [];
    const max = colsOf(this._config.columns, 3), lines = (k) => Math.ceil(k / balancedCols(k, max));
    const people = rows.filter(big).length;
    return this.hass ? lines(people) + lines(rows.length - people) : Math.ceil((this._config.entities?.length || 0) / max);
  }

  render() {
    if (!this._config || !this.hass) return nothing;
    const rows = whereRows(this.hass.states, this._config.entities, Date.now() / 1000);
    const body = { tiles: this._tiles, rooms: this._rooms, strip: this._strip, rings: this._rings, pets: this._pets, glance: this._glance, faces: this._faces }[this._config.layout].call(this, rows);
    // tiles, strip and glance sit straight on the dashboard like the tile and chips cards; the others get a card.
    return ["tiles", "strip", "glance"].includes(this._config.layout) ? body : html`<ha-card class=${this._config.layout === "faces" && this._config.height ? "fill" : ""}>${body}</ha-card>`;
  }

  static styles = css`
    :host { display: block; }
    ha-card { padding: 12px; }
    button { font: inherit; color: inherit; background: none; border: 0; padding: 0; text-align: start; cursor: pointer; }
    button:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; border-radius: 8px; }
    .sub, .stay, .fl { color: var(--secondary-text-color); }
    .room, .sub, .who { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

    .ring { position: relative; flex: none; display: inline-grid; padding: var(--pad); border-radius: 50%; isolation: isolate; --pad: 3px;
      background: conic-gradient(var(--c) calc(var(--p) * 1%), color-mix(in srgb, var(--c) 18%, transparent) 0); --s: 40px; }
    .ring.lg { --s: 50px; } .ring.sm { --s: 28px; --pad: 2px; } .ring.xs { --s: 20px; --pad: 2px; }
    /* The glow (ring_style) sits behind the ring in ::before, sized to the face so the small rings glow less. */
    .ring.lit::before { content: ""; position: absolute; inset: calc(var(--s) * -.04); border-radius: 50%; z-index: -1; }
    :host([ring="arc"]) .ring.lit::before, :host([ring="comet"]) .ring.lit::before {
      background: conic-gradient(var(--c) calc(var(--p) * 1%), transparent 0); filter: blur(calc(var(--s) * .1)); }
    :host([ring="comet"]) .ring.lit::before { opacity: .5; }
    :host([ring="comet"]) .ring.lit { background: conic-gradient(color-mix(in srgb, var(--c) 10%, transparent), var(--c) calc(var(--p) * 1%), color-mix(in srgb, var(--c) 14%, transparent) 0); }
    /* comet's tip: a lit dot on the middle of the ring at the confidence */
    :host([ring="comet"]) .ring.lit::after { content: ""; position: absolute; left: 50%; top: 50%; z-index: 1; pointer-events: none;
      width: max(5px, calc(var(--s) * .13)); aspect-ratio: 1; border-radius: 50%; background: #fff; translate: -50% -50%;
      box-shadow: 0 0 4px 2px var(--c), 0 0 calc(var(--s) * .16) calc(var(--s) * .05) color-mix(in srgb, var(--c) 60%, transparent);
      transform: rotate(calc(var(--p) * 3.6deg)) translateY(calc((var(--s) + 4px + var(--pad)) / -2)); }
    :host([ring="scaled"]) .ring.lit::before { inset: 0;
      box-shadow: 0 0 calc(var(--s) * var(--p) * .0026) calc(var(--s) * var(--p) * .0005) color-mix(in srgb, var(--c) calc(var(--p) * .7%), transparent); }
    /* moved: a room change in the last pulse_minutes; the glow breathes */
    @keyframes pulse { 50% { opacity: .25; scale: .94; } }
    @keyframes tip { 50% { box-shadow: 0 0 6px 4px var(--c), 0 0 calc(var(--s) * .3) calc(var(--s) * .1) color-mix(in srgb, var(--c) 70%, transparent); } } /* not scale: it would scale the radius too */
    .ring.moved::before { animation: pulse 2.4s ease-in-out infinite; }
    :host([ring="comet"]) .ring.moved::after { animation: tip 2.4s ease-in-out infinite; }
    .ring .badge { z-index: 2; } /* over comet's tip */
    @media (prefers-reduced-motion: reduce) { :host([ring]) .ring.moved::before, :host([ring]) .ring.moved::after { animation: none; } } /* :host([ring]) to outrank comet's */
    .av { width: var(--s); height: var(--s); border-radius: 50%; overflow: hidden; display: grid; place-items: center;
      background: var(--secondary-background-color); border: 2px solid var(--card-background-color, var(--ha-card-background));
      font-weight: 600; font-size: calc(var(--s) * .4); --mdc-icon-size: calc(var(--s) * .6); }
    .av img { width: 100%; height: 100%; object-fit: cover; }
    .badge { position: absolute; right: -3px; top: -3px; width: 18px; height: 18px; border-radius: 50%; display: grid; place-items: center;
      background: var(--green-color, #4caf50); color: #fff; border: 2px solid var(--card-background-color, var(--ha-card-background)); --mdc-icon-size: 12px; }
    .badge.mode { top: 19px; right: -12px; background: var(--purple-color, #926bc7); } /* the room's mode at 3 o'clock, as far out as the device badge (31px), purple as on the rooms layout */
    .badge ha-icon { display: flex; } /* inline ha-icon sits on the text baseline, off centre */
    .stack { display: flex; flex: none; } .stack .ring + .ring { margin-left: -9px; }
    .fact { display: inline-flex; align-items: center; gap: 4px; padding: 1px 8px 1px 6px; border-radius: 999px; font-size: 12px; font-weight: 400;
      color: color-mix(in srgb, var(--purple-color, #926bc7) 40%, var(--primary-text-color)); background: color-mix(in srgb, var(--purple-color, #926bc7) 16%, transparent); --mdc-icon-size: 14px; }
    .fact ha-icon { color: var(--purple-color, #926bc7); }

    .tiles { display: grid; grid-template-columns: repeat(var(--cols), minmax(0, 1fr)); gap: 8px; }
    .tile { display: flex; gap: 10px; align-items: center; min-width: 0; overflow: hidden; padding: 6px 10px; border-radius: var(--ha-card-border-radius, 12px);
      background: var(--ha-card-background, var(--card-background-color)); border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--divider-color)); }
    .tile .txt { display: flex; flex-direction: column; min-width: 0; flex: 1; line-height: 1.2; }
    /* No line under it (away, or precise): a long place, "Valley Parkway Connector, Ohio", gets both lines. */
    .room.two { white-space: normal; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; }
    .tile .n { font-weight: 600; display: flex; gap: 6px; align-items: baseline; }
    .tile .nm { min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .tile .stay { margin-left: auto; flex: none; font-weight: 400; font-size: 11px; }
    .tile .sub { font-size: 12px; }

    .rrow { display: flex; align-items: center; gap: 10px; padding: 7px 0; border-top: 1px solid var(--divider-color); }
    .rrow:first-child { border-top: 0; padding-top: 0; } .rrow:last-child { padding-bottom: 0; }
    .rrow .stack { width: 90px; } /* three 36px faces overlapping by 9px */
    .rbody { display: flex; flex-direction: column; min-width: 0; flex: 1; }
    .rtitle { display: flex; gap: 6px; align-items: center; font-weight: 600; }
    .rtitle .fl { font-weight: 400; font-size: 12px; } .rtitle .fact { margin-left: auto; }
    .who { font-size: 12px; color: var(--secondary-text-color); }
    .who b { color: var(--primary-text-color); font-weight: 500; }
    .who .link + .link::before { content: "·"; margin: 0 4px; } /* a leading space in a button's ::before collapses */

    .strip { display: flex; flex-wrap: wrap; gap: 6px; }
    .chip { display: inline-flex; align-items: center; gap: 6px; padding: 2px 10px 2px 2px; border-radius: 999px; font-size: 13px; white-space: nowrap;
      background: var(--ha-card-background, var(--card-background-color)); border: 1px solid var(--divider-color); }
    .chip .stack .ring + .ring { margin-left: -7px; }
    .chip .stay { font-size: 11px; }

    .rings { display: grid; grid-template-columns: repeat(var(--cols), minmax(0, 1fr)); gap: 10px 4px; }
    .cell { position: relative; display: flex; flex-direction: column; align-items: center; min-width: 0; text-align: center; }
    .cell .t { position: absolute; top: 47px; left: 50%; transform: translateX(-50%); font-size: 10px; padding: 0 5px; border-radius: 999px;
      background: var(--secondary-background-color); border: 1px solid var(--divider-color); display: flex; align-items: center; gap: 2px; white-space: nowrap; }
    .cell .t ha-icon { display: flex; --mdc-icon-size: 12px; color: var(--purple-color, #926bc7); }
    .cell .n { font-weight: 600; font-size: 13px; margin-top: 7px; }
    .cell .room, .cell .sub { font-size: 12px; max-width: 100%; } .cell .sub { font-size: 11px; }
    .pets { display: flex; flex-wrap: wrap; gap: 4px 10px; margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--divider-color); font-size: 12px; }
    .pet { display: inline-flex; gap: 4px; align-items: center; white-space: nowrap; }

    .ring.xl { --s: 76px; } /* the pets layout: every pet as big as the dog, to read a face */
    @supports (width: 1cqw) { .ptile .ring.xl { --s: min(76px, 36cqw); } } /* a narrow tile (two across a phone) keeps room for the name; without cqw it stays 76px */
    /* A pill per person; they wrap onto more lines when the tile is narrow. */
    .with { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 3px; max-width: 100%; font-size: 12px; line-height: 16px; }
    .with > span { padding: 2px 8px; border-radius: 10px; min-width: 0; overflow-wrap: anywhere;
      color: color-mix(in srgb, var(--blue-color, #2196f3) 45%, var(--primary-text-color)); background: color-mix(in srgb, var(--blue-color, #2196f3) 15%, transparent); }
    .dog { display: flex; gap: 14px; align-items: center; width: 100%; min-width: 0; }
    .dog + .dog { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--divider-color); }
    .dog .txt, .ptile .txt { display: flex; flex-direction: column; min-width: 0; flex: 1; line-height: 1.25; }
    .dog .n { font-weight: 600; font-size: 17px; }
    .dog .head { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 10px; margin-bottom: 2px; } .dog .head .n { min-width: 0; overflow-wrap: anywhere; }
    .dog .room { font-size: 15px; }
    .ring.xl .badge { width: 22px; height: 22px; }
    .st { font-size: 12px; padding: 1px 8px; border-radius: 999px; border: 1px solid var(--divider-color); color: var(--secondary-text-color); }
    .st.on { border-color: transparent; color: #fff; } .st.inside { background: var(--green-color, #4caf50); }
    .st.outside { background: var(--amber-color, #ffc107); color: #000; } .st.away { background: var(--red-color, #f44336); }
    .ptiles { display: grid; grid-template-columns: repeat(var(--cols), minmax(0, 1fr)); gap: 12px 8px; }
    .ptiles.below { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--divider-color); }
    .ptile { display: flex; gap: 10px; align-items: center; min-width: 0; container-type: inline-size; }
    .ptile .n { font-weight: 600; display: flex; gap: 6px; align-items: baseline; }
    .ptile .nm { min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .ptile .rline { display: flex; gap: 4px; min-width: 0; overflow: hidden; } .ptile .rline .stay { flex: none; } /* as the dog's "Room · 1h"; the room gives way, the time stays */

    .act { display: inline-flex; flex: none; align-self: center; margin-left: 3px; --mdc-icon-size: 14px; }
    .act.still { color: var(--indigo-color, #3f51b5); } .act.moving, .act.shake { color: var(--teal-color, #009688); } .act.fall { color: var(--orange-color, #ff9800); }
    .dog .act { --mdc-icon-size: 17px; vertical-align: -2px; }
    .tile .act, .ptile .act, .chip .act { margin-left: 0; } /* the row's gap already spaces it */

    /* Glance and faces */
    .gf { position: relative; flex: none; display: inline-grid; width: var(--s); height: var(--s); }
    .gf .av { width: 100%; height: 100%; box-sizing: border-box; border: 0; font-size: calc(var(--s) * .4); }
    .gf.ring-f .av { border: max(2px, calc(var(--s) * .05)) solid var(--fc, var(--divider-color)); }
    .gb { position: absolute; display: grid; place-items: center; border-radius: 999px; color: #fff; border: 2px solid var(--card-background-color, var(--ha-card-background)); }
    .gb.rest { right: -2px; bottom: -2px; width: max(16px, calc(var(--s) * .3)); height: max(16px, calc(var(--s) * .3)); box-sizing: border-box;
      background: var(--indigo-color, #3f51b5); --mdc-icon-size: max(10px, calc(var(--s) * .18)); }
    .gb.rest ha-icon { display: flex; }
    .gb.low { right: -6px; top: -4px; padding: 0 4px; font-size: 10px; font-weight: 700; line-height: 14px; background: var(--red-color, #f44336); }
    .away .room { color: var(--secondary-text-color); }

    .glance { display: grid; grid-template-columns: repeat(var(--cols), minmax(0, 1fr)); grid-auto-rows: auto; gap: 8px; }
    .glance.fill { height: 100%; }
    .gt { display: flex; gap: 14px; align-items: stretch; min-width: 0; min-height: 60px; overflow: hidden; box-sizing: border-box; padding: 0; padding-inline-end: 12px;
      border-radius: var(--ha-card-border-radius, 12px); background: var(--ha-card-background, var(--card-background-color));
      border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--divider-color)); box-shadow: var(--ha-card-box-shadow, none); }
    .gt.big { grid-column: 1 / -1; min-height: 84px; --s: 64px; } .gt.small { gap: 10px; padding-inline-end: 8px; --s: 44px; }
    /* The photo is a square the tile's full height, flush with its left edge (the tile's corners round it). */
    .gt .gf { width: auto; height: auto; aspect-ratio: 1; max-width: 40%; } .gt .gf .av { border-radius: 0; }
    /* Glance: the confidence as a bar down the photo's left edge, always full height, in the level's colour (grey
       away); lit, it glows over the photo, and after a room change (pulse_minutes) the glow pulses. */
    .gt .gf.bar { --bw: 5px; --bc: var(--c); padding-inline-start: var(--bw); box-sizing: content-box; background: var(--bc); }
    @supports (color: color-mix(in srgb, red, blue)) { /* without color-mix the bar keeps its full colour */
      :host([bar="pastel"]) .gt .gf.bar { --bc: color-mix(in srgb, var(--c) 50%, white); } :host([bar="muted"]) .gt .gf.bar { --bc: color-mix(in srgb, var(--c) 60%, #9e9e9e); } } .gt.small .gf.bar { --bw: 4px; }
    .gf .gb { z-index: 2; }
    .gt .gf.bar.lit::before { content: ""; position: absolute; inset-block: 0; inset-inline-start: var(--bw); width: 1px; z-index: 1; pointer-events: none;
      background: var(--bc); box-shadow: 0 0 calc(var(--s) * .22) calc(var(--s) * .05) color-mix(in srgb, var(--bc) 75%, transparent); }
    @keyframes bar { 50% { opacity: .3; } }
    .gt .gf.bar.moved::before { animation: bar 2.4s ease-in-out infinite; }
    @media (prefers-reduced-motion: reduce) { .gt .gf.bar.moved::before { animation: none; } }
    .gt { position: relative; } .gt .gb.low { right: auto; inset-inline-end: 4px; top: 4px; }
    /* The moon sits in the tile's top-right corner, off the photo; the text keeps clear of it. */
    .gt > .gb.rest { top: 6px; right: auto; inset-inline-end: 6px; bottom: auto; width: 24px; height: 24px; --mdc-icon-size: 15px; }
    .gt.big > .gb.rest { width: 28px; height: 28px; --mdc-icon-size: 18px; }
    .gt.resting .txt { padding-inline-end: 22px; } .gt.big.resting .txt { padding-inline-end: 26px; }
    /* A person's room mode (mode_style): a pill after the name, or a badge in the tile's corner where a pet's moon goes. */
    .gt .nm.m { display: flex; align-items: center; gap: 8px; min-width: 0; } .gt .nm.m .rt { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .mp { display: inline-flex; align-items: center; gap: 4px; flex: 0 1 auto; min-width: 0; max-width: 55%; padding: 2px 9px 2px 7px; border-radius: 12px; font-size: 13px; font-weight: 500; line-height: 18px;
      color: var(--indigo-color, #5c6bc0); background: color-mix(in srgb, var(--indigo-color, #5c6bc0) 13%, transparent); --mdc-icon-size: 16px; }
    .mp ha-icon { flex: none; } .mp .mt { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .gt > .mb { position: absolute; top: 8px; inset-inline-end: 8px; width: 30px; height: 30px; border-radius: 50%; display: grid; place-items: center; color: #fff;
      background: var(--indigo-color, #5c6bc0); box-shadow: 0 1px 3px rgba(0, 0, 0, .25); --mdc-icon-size: 18px; }
    .gt.moded .txt { padding-inline-end: 30px; }
    .gt .txt { display: flex; flex-direction: column; justify-content: center; min-width: 0; flex: 1; line-height: 1.25; text-align: start; }
    .gt .nm, .gt .l3 { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .gt.big .nm { font-size: 14px; color: var(--secondary-text-color); }
    .gt.big .room { font-size: 22px; font-weight: 500; }
    .gt .l3 { font-size: 13px; color: var(--secondary-text-color); margin-top: 2px; }
    /* A pet's room wraps to a second line before it ends in "…". */
    .gt.small .room { font-size: 15px; font-weight: 500; line-height: 1.15; white-space: normal; overflow-wrap: break-word; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; }
    .gt.small .nm { font-size: 12px; color: var(--secondary-text-color); }

    .faces { display: flex; flex-direction: column; gap: 10px; }
    .faces.fill { height: 100%; box-sizing: border-box; }
    ha-card.fill { height: 100%; box-sizing: border-box; }
    .faces hr { width: 100%; margin: 0; border: 0; border-top: 1px solid var(--divider-color); }
    .fpart { display: flex; flex-wrap: wrap; justify-content: center; align-content: space-around; row-gap: 10px; }
    .faces.fill .fpart.big { flex: calc(var(--lines) * 3) 1 0; min-height: 0; } .faces.fill .fpart.small { flex: calc(var(--lines) * 2.6) 1 0; min-height: 0; }
    .fcell { flex: 0 0 calc(100% / var(--cols)); display: flex; flex-direction: column; align-items: center; justify-content: center; min-width: 0; text-align: center; box-sizing: border-box; padding: 0 3px; }
    /* Without height the photo fills a fixed box; with it the cell is the container and the photo takes what
       the cell has left after two lines of text, pets a little smaller than people. */
    .fbox { container-type: size; width: 100%; height: 72px; display: grid; place-items: center; }
    .small .fbox { height: 56px; }
    .fbox .gf { --s: 64px; } .small .fbox .gf { --s: 50px; }
    .faces.fill .fcell { height: calc((100% - (var(--lines) - 1) * 10px) / var(--lines)); }
    @supports (width: 1cqw) {
    .fbox .gf, .small .fbox .gf { --s: min(100cqw, 100cqh); }
    .faces.fill .fcell { container-type: size; }
    .faces.fill .fbox { container-type: normal; height: auto; }
    .faces.fill .big .gf { --s: max(32px, min(100cqw - 4px, 100cqh - 50px)); } .faces.fill .small .gf { --s: max(28px, min(88cqw, 100cqh - 44px)); }
    }
    .faces.fill .big .room { font-size: 17px; } .faces.fill .big .nm { font-size: 13px; } .faces.fill .small .room { font-size: 15px; }
    .fcell .room { font-size: 15px; font-weight: 500; max-width: 100%; margin-top: 4px; }
    .fcell .nm { font-size: 12px; color: var(--secondary-text-color); max-width: 100%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .small .fcell .room { font-size: 14px; }

    /* No color-mix (Safari before 16.4): plain rings and chips. */
    @supports not (color: color-mix(in srgb, red, blue)) { .ring, :host([ring="comet"]) .ring.lit { background: var(--c); } .with > span { background: var(--secondary-background-color); color: var(--primary-text-color); } .fact { background: var(--secondary-background-color); color: var(--primary-text-color); } }
  `;
}

const WHERE_LABELS = {
  layout: "Layout",
  entities: "People and pets",
  rooms: "Rooms whose mode to show",
  show_floor: "Show the floor",
  precise: "Only the most precise place (spot, room, floor, home)",
  mode_in_pill: "Mode icon in the time pill (off: a badge under the device badge)",
  hide_time: "Hide the time in the room",
  height: "Height to fill (CSS, e.g. calc(100vh - 24px); blank: as tall as it needs)",
  ring_style: "Confidence ring glow",
  pulse_minutes: "Pulse after a room change for (minutes; 0: never)",
  bar_color: "Confidence bar colour",
  mode_style: "Room mode for people (needs rooms)",
};

class SextantWhereCardEditor extends LitElement {
  static properties = { hass: { attribute: false }, _config: { state: true }, _ready: { state: true } };

  constructor() { super(); forwardHaContext(this); }

  setConfig(config) { this._config = config; }

  connectedCallback() { super.connectedCallback(); loadHaEditors().then(() => { this._ready = true; }); }

  _changed(e) {
    e.stopPropagation();
    const v = e.detail.value;
    // A sensor already listed keeps its entry (name, person); a new one gets its person when there is one.
    // Entries queued per sensor, so a sensor listed twice keeps both of its entries.
    const had = new Map();
    for (const x of this._config.entities || []) { const id = normEntry(x).entity; had.set(id, [...(had.get(id) || []), x]); }
    const entities = (v.entities || []).flatMap((id) => had.get(id)?.splice(0) ?? [withPerson(this.hass.states, id, this.hass.entities)]);
    const config = { ...this._config, layout: v.layout || "tiles", entities };
    for (const k of ["columns", "rooms", "show_floor", "precise", "mode_in_pill", "hide_time", "height", "ring_style", "pulse_minutes", "bar_color", "mode_style"]) { if (v[k] == null || v[k] === false || (Array.isArray(v[k]) && !v[k].length) || v[k] === { ring_style: "arc", pulse_minutes: 5, bar_color: "full", mode_style: "" }[k]) delete config[k]; else config[k] = v[k]; }
    this._config = config;
    this.dispatchEvent(new CustomEvent("config-changed", { detail: { config }, bubbles: true, composed: true }));
  }

  render() {
    if (!this.hass || !this._config) return nothing;
    if (!this._ready) return html`<div class="wait">Loading…</div>`;
    const c = this._config, layout = c.layout || "tiles", states = this.hass.states;
    const ids = (c.entities || []).map((x) => normEntry(x).entity);
    const schema = [
      { name: "layout", selector: { select: { mode: "dropdown", options: LAYOUTS.map((l) => ({ value: l, label: l[0].toUpperCase() + l.slice(1) })) } } },
      { name: "entities", selector: { select: { multiple: true, reorder: true, mode: "dropdown", options: entityOptions(states, (id) => /^sensor\..+_sextant_(person|pet)_location$/.test(id), (id, s) => (s.attributes.friendly_name || id).replace(/ Location$/, ""), ids) } } },
      ...(["tiles", "rings", "pets", "glance", "faces"].includes(layout) ? [{ name: "columns", selector: { number: { min: 1, max: 6, mode: "box" } } }] : []),
      ...(["glance", "faces"].includes(layout) ? [{ name: "height", selector: { text: {} } }] : []),
      ...(layout === "rooms" || layout === "pets" ? [] : [{ name: "precise", selector: { boolean: {} } }]),
      ...(["strip", "pets", "glance", "faces"].includes(layout) || (c.precise && layout !== "rooms") ? [] : [{ name: "show_floor", selector: { boolean: {} } }]),
      ...(["rooms", "rings", "glance"].includes(layout) ? [{ name: "rooms", selector: { select: { multiple: true, mode: "dropdown", options: entityOptions(states, (id) => /^binary_sensor\..+_sextant_occupancy$/.test(id), (id, s) => [s.attributes.room || id, s.attributes.floor].filter(Boolean).join(" · "), c.rooms || []) } } }] : []),
      ...(layout === "rings" ? [{ name: "mode_in_pill", selector: { boolean: {} } }, { name: "hide_time", selector: { boolean: {} } }] : []),
      ...(["glance", "faces"].includes(layout) ? [] : [{ name: "ring_style", selector: { select: { mode: "dropdown", options: [["arc", "Arc: the filled part glows"], ["comet", "Comet: a lit tip at the confidence"], ["scaled", "Scaled: surer glows brighter"], ["plain", "Plain: no glow"]].map(([value, label]) => ({ value, label })) } } },
      ]),
      ...(layout === "glance" ? [{ name: "mode_style", selector: { select: { mode: "dropdown", options: [["", "None"], ["pill", "Pill beside the name"], ["badge", "Badge in the corner"]].map(([value, label]) => ({ value, label })) } } }] : []),
      ...(layout === "glance" ? [{ name: "bar_color", selector: { select: { mode: "dropdown", options: [["full", "Full colour"], ["pastel", "Pastel: washed with white"], ["muted", "Muted: greyed"]].map(([value, label]) => ({ value, label })) } } }] : []),
      ...(layout === "faces" ? [] : [{ name: "pulse_minutes", selector: { number: { min: 0, max: 120, mode: "box", unit_of_measurement: "min" } } }]),
    ];
    const data = { layout, entities: ids, columns: c.columns, rooms: c.rooms || [], show_floor: !!c.show_floor, precise: !!c.precise, mode_in_pill: !!c.mode_in_pill, hide_time: !!c.hide_time, height: c.height || "", ring_style: c.ring_style || "arc", pulse_minutes: c.pulse_minutes ?? 5, bar_color: c.bar_color || "full", mode_style: c.mode_style || "" };
    return html`<ha-form .hass=${this.hass} .data=${data} .schema=${schema} .computeLabel=${(s) => s.name === "columns" ? (layout === "faces" ? "Columns at most (blank: 3)" : `Columns (blank: ${layout === "rings" ? 4 : 2})`) : WHERE_LABELS[s.name] || s.name} @value-changed=${this._changed}></ha-form>
      ${layout === "pets" ? html`<p class="hint">Pets layout: people listed here are not drawn; a pet placed confidently (green ring) in the same room as one shows "with" them.</p>` : nothing}
      <p class="hint">Names and photos come from each person; set <code>name</code> or <code>person</code> on an entry in YAML to change them.</p>`;
  }

  static styles = css`.hint { color: var(--secondary-text-color); font-size: 13px; } .wait { padding: 16px; color: var(--secondary-text-color); }`;
}

if (!customElements.get("sextant-where-card")) customElements.define("sextant-where-card", SextantWhereCard);
if (!customElements.get("sextant-where-card-editor")) customElements.define("sextant-where-card-editor", SextantWhereCardEditor);
window.customCards = window.customCards || [];
window.customCards.push({ type: "sextant-where-card", name: "Sextant Where", description: "Where everyone is: room, spot, floor, time there and how sure.", documentationURL: "https://github.com/davidcoulson/sextant" });
