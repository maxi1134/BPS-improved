"""Which sensor BPS reads each tracker's distance to a receiver from.

BPS reads sensor.<tracker>_distance_to_<receiver>. Bermuda names that sensor
once, after the scanner's name when it makes it, so a probe renamed later keeps
its old name in the sensors made before: the receiver silently stops counting
for those trackers. Bermuda's unique_id, though, carries the scanner's
identity whatever the names say, so the receiver's own sensor can still be
found (survey_core.identity_links, which only answers when the match is
unambiguous).

The links are worked out here, off the 1 s tracking path: when the entity
registry changes, when the layout is saved, and once a minute (a probe going
offline or coming back changes which sensors count). The tracking loop only
looks them up (linked_sensors).

hass.data[DOMAIN][IDENTITY_LINKS_KEY]: {tracker: {receiver: sensor entity id}},
only for the receivers read through another sensor than the one named after
them. Never holds a scanner key: those are addresses.
"""
import logging
import time

from homeassistant.core import callback
from homeassistant.util import slugify

from . import survey_core as core
from .const import DOMAIN, IDENTITY_LINKS_KEY

_LOGGER = logging.getLogger(__name__)

REFRESH_INTERVAL = 60.0      # s, a refresh with nothing changed
REFRESH_MIN_GAP = 5.0        # s, between refreshes when something did
_STATE_KEY = "_identity_links_state"
_NEVER = object()            # no layout refreshed against yet


def _bucket(hass):
    data = getattr(hass, "data", None)
    bucket = data.get(DOMAIN) if isinstance(data, dict) else None
    return bucket if isinstance(bucket, dict) else None


def linked_sensors(hass, tracker):
    """{receiver: sensor entity id} for the tracker's receivers read through
    their scanner's identity; {} for nearly every tracker. Cheap: the 1 s
    tracking loop calls it."""
    bucket = _bucket(hass)
    links = bucket.get(IDENTITY_LINKS_KEY) if bucket is not None else None
    found = links.get(tracker) if isinstance(links, dict) else None
    return found if isinstance(found, dict) else {}


def loop_receivers(layout):
    """The receivers the tracking loop reads: every floor's with a scale."""
    out = []
    floors = layout.get("floor") if isinstance(layout, dict) else None
    for floor in floors or ():
        if not isinstance(floor, dict) or floor.get("scale") is None:
            continue
        for receiver in floor.get("receivers") or ():
            rid = receiver.get("entity_id") if isinstance(receiver, dict) else None
            if isinstance(rid, str) and rid:
                out.append(rid)
    return list(dict.fromkeys(out))


def label_slug(name):
    """Home Assistant's slug of the scanner name in a Bermuda distance
    sensor's name ("Distance to Køkken" -> kokken), for the names
    survey_core compares; None if it has none."""
    text = core._scanner_text(name)
    try:
        return (slugify(text) or None) if text else None
    except Exception:  # noqa: BLE001 - the raw name is the fallback
        return None


def distance_entries(hass):
    """survey.bermuda_distance_entries, or [] on any trouble."""
    try:
        from .survey import bermuda_distance_entries   # survey imports this module
        return bermuda_distance_entries(hass)
    except Exception as e:  # noqa: BLE001 - only the wording depends on it
        _LOGGER.debug("BPS could not list the Bermuda distance sensors: %s", e)
        return []


def placed_anywhere(layout):
    """Every floor's receivers, scaled or not."""
    out = []
    floors = layout.get("floor") if isinstance(layout, dict) else None
    for floor in floors or ():
        for receiver in (floor.get("receivers") if isinstance(floor, dict) else None) or ():
            rid = receiver.get("entity_id") if isinstance(receiver, dict) else None
            if isinstance(rid, str) and rid:
                out.append(rid)
    return out


def compute_identity_links(layout, sensors):
    """{tracker: {receiver: sensor}} for every tracker with a Bermuda distance
    sensor (enabled or not). `sensors` as survey_core.receiver_links takes them.
    A receiver placed on a floor with no scale isn't read, but its sensor is
    still never taken for another receiver."""
    return core.identity_links_all(loop_receivers(layout), sensors,
                                   also_placed=placed_anywhere(layout))


def mark_dirty(hass):
    """Something the links depend on changed: refresh soon (at most every
    REFRESH_MIN_GAP s). The entity registry listener calls it."""
    bucket = _bucket(hass)
    if bucket is not None:
        bucket.setdefault(_STATE_KEY, {})["dirty"] = True


def refresh_due(hass, now=None):
    """Whether the tracking loop should call refresh_identity_links now."""
    bucket = _bucket(hass)
    if bucket is None:
        return False
    st = bucket.get(_STATE_KEY) or {}
    now = time.time() if now is None else now
    since = now - st.get("at", float("-inf"))
    # The layout object itself, not its id(): a saved layout replaces the
    # dict, and a freed dict's address can come back for the next one.
    if st.get("layout", _NEVER) is not bucket.get("layout") or st.get("dirty"):
        return since >= REFRESH_MIN_GAP
    return since >= REFRESH_INTERVAL


def refresh_identity_links(hass, now=None):
    """Work the links out again from the entity registry, the states and the
    layout, and store them. Never raises: the tracking loop calls it, and on
    trouble the previous links stay (the names are the fallback anyway)."""
    bucket = _bucket(hass)
    if bucket is None:
        return None
    layout = bucket.get("layout")
    bucket[_STATE_KEY] = {"at": time.time() if now is None else now,
                          "layout": layout, "dirty": False}
    try:
        from .survey import bermuda_distance_entries   # survey imports this module
        links = compute_identity_links(layout, bermuda_distance_entries(hass))
    except Exception as e:  # noqa: BLE001 - never stop tracking over this
        _LOGGER.debug("BPS could not work out the receivers' sensor links: %s", e)
        return None
    old = bucket.get(IDENTITY_LINKS_KEY)
    if links != old:
        for tracker, found in sorted(links.items()):
            if (old or {}).get(tracker) != found:
                _LOGGER.info("BPS reads %s's distance to %s through the sensors Bermuda "
                             "made for those probes under other names: %s", tracker,
                             ", ".join(sorted(found)),
                             ", ".join(f"{rx} <- {eid}" for rx, eid in sorted(found.items())))
        for tracker in sorted(set(old or {}) - set(links)):
            _LOGGER.info("BPS reads %s's distances by the receivers' names again", tracker)
    bucket[IDENTITY_LINKS_KEY] = links
    return links


def on_registry_updated(hass):
    """An entity_registry_updated listener: a Bermuda distance sensor added,
    renamed, enabled or removed marks the links for a refresh."""
    @callback
    def _listener(event):
        data = getattr(event, "data", None) or {}
        ids = (data.get("entity_id"), data.get("old_entity_id"))
        if any(isinstance(e, str) and "_distance_to_" in e for e in ids):
            mark_dirty(hass)
    return _listener
