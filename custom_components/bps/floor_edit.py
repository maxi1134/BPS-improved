"""Edit a floor once it's saved: rename it, or change its picture (issue #134).

A floor has no id. Its name is its key everywhere: the picture in
config/bps_maps is ``<name>.<ext>``, the layout finds the floor by ``name``,
the calibration state keeps its solves and the corrections it applied by it,
the robot survey keeps its line-up, plan, runs and the places switched off
under it, robot calibration its stops, Undo and joint solve, and the position
history writes it on every point. Renaming moves all of them together.

The rename started from upstream Hogster/BPS 0.4.2 (floor_rename.py, #63/#64,
MIT licence, credit to Hogster), which moves the picture, the layout and the
calibration state; this fork keeps a lot more under the name. Pure functions here: the HTTP views in ``__init__`` do the I/O
under the locks.

Names compare ignoring case and spaces at either end, as everywhere else in
BPS (panel, card, calibration).
"""
import re
from pathlib import PurePath

NAME_MAX = 60
# The name becomes a file name: no path separators, nothing Windows or a Samba
# share would choke on, no control characters (a newline included), no dot at
# either end (Windows drops a trailing one, so the file would lose its floor).
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
BAD_NAME_TEXT = 'A floor name can\'t contain / \\ : * ? " < > |, a line break, or start or end with a dot.'


def norm(value):
    return str(value if value is not None else "").strip().lower()


def same(a, b):
    return isinstance(a, str) and isinstance(b, str) and norm(a) == norm(b)


def file_safe(name):
    """Whether a floor name can be a picture's file name as it is. A floor
    saved before the rename rules (or by hand) may have a name that can't."""
    return isinstance(name, str) and bool(name.strip()) and not _BAD_CHARS.search(name) \
        and not name.startswith(".") and not name.endswith(".")


def floors_named(layout, name):
    """Every floor in the layout with this name (the panel folds floors that
    differ only in case or spaces into one, but a hand-edited file may not)."""
    return [f for f in (layout or {}).get("floor") or []
            if isinstance(f, dict) and same(f.get("name"), name)]


def validate_name(layout, old, new):
    """(the new name, cleaned, None) or (None, why not, for the user)."""
    if not isinstance(new, str):
        return None, "Give the floor a name."
    new = new.strip()
    if not new:
        return None, "Give the floor a name."
    if len(new) > NAME_MAX:
        return None, f"Keep the name to {NAME_MAX} characters or fewer."
    if new.startswith(".") or new.endswith(".") or _BAD_CHARS.search(new):
        return None, BAD_NAME_TEXT
    mine = floors_named(layout, old) if isinstance(old, str) else []
    if not mine:
        return None, f'There is no floor named "{old}".'
    if all(f.get("name") == new for f in mine):
        return None, "That is already the floor's name."
    clash = [f for f in floors_named(layout, new) if not any(f is m for m in mine)]
    if clash:
        return None, f'There is already a floor named "{clash[0].get("name")}".'
    return new, None


def floor_files(file_names, name, exts):
    """The pictures in bps_maps that belong to floor `name` (the stem, up to
    the last dot, matches it), sorted. More than one when a picture was once
    replaced under another extension."""
    out = []
    for file_name in file_names or []:
        path = PurePath(str(file_name))
        if path.suffix.lower() in exts and same(path.stem, name):
            out.append(path.name)
    return sorted(out)


def rename_layout(layout, old, new):
    """Rename every floor called `old`. Returns how many."""
    floors = floors_named(layout, old)
    for floor in floors:
        floor["name"] = new
    return len(floors)


def _rekey(mapping, old, new):
    """Move mapping[old] (any spelling of it) to mapping[new]. True if moved.

    What sits under the new name already (any spelling) was left by a floor
    deleted since, as nothing prunes it (no floor has that name, or the
    rename is refused): it goes, so what's found under the name afterwards
    is the renamed floor's own, never a leftover in another case."""
    if not isinstance(mapping, dict):
        return False
    if not same(old, new):
        for key in [k for k in mapping if same(k, new)]:
            mapping.pop(key)
    moved = False
    for key in [k for k in mapping if same(k, old)]:
        value = mapping.pop(key)
        if isinstance(value, dict) and "floor" in value:
            value["floor"] = new
        mapping[new] = value
        moved = True
    return moved


def rename_calibration(cal, old, new):
    """The live calibration state: its solves, the corrections it applied, its
    receiver map and a manual run's floor. True when anything moved."""
    if not isinstance(cal, dict):
        return False
    changed = _rekey(cal.get("results"), old, new)
    changed = _rekey(cal.get("applied"), old, new) or changed
    if same(cal.get("floor"), old):
        cal["floor"] = new
        changed = True
    for info in (cal.get("receivers") or {}).values():
        if isinstance(info, dict) and same(info.get("floor"), old):
            info["floor"] = new
            changed = True
    return changed


def rename_survey(state, old, new, fingerprint):
    """The robot survey's saved state: what's picked, the line-up and its
    plan, the runs and the places switched off. A plan made for the line-up
    still matches it afterwards (fingerprint: survey_core's
    registration_fingerprint, which includes the floor); one made for another
    line-up stays refused, as before. True when anything moved."""
    if not isinstance(state, dict):
        return False
    changed = False

    def move(holder, key="floor"):
        nonlocal changed
        if isinstance(holder, dict) and same(holder.get(key), old):
            holder[key] = new
            changed = True

    move(state.get("settings"))
    move(state.get("fit_for"))
    reg, plan = state.get("registration"), state.get("plan")
    if isinstance(reg, dict) and same(reg.get("floor"), old):
        was = fingerprint(reg)
        reg["floor"] = new
        changed = True
        if isinstance(plan, dict) and plan.get("registration") == was:
            plan["registration"] = fingerprint(reg)
    move(plan)
    for run in state.get("runs") or []:
        move(run)
    for place in state.get("off_places") or []:
        move(place)
    return changed
