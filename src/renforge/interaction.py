"""Pure gameplay contract shared by the host and the injected Ren'Py bridge.

Only standard-library imports belong here. The launcher embeds this source in
an ordinary Python module, outside Ren'Py store/rollback, so control ids, roles,
operations, observation classification and its guards have exactly one
implementation on both sides.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

# Most readout records one observation keeps.
READOUT_LIMIT = 64
# Longest text the bridge keeps for one scene node, label or readout record.
READOUT_TEXT_LIMIT = 400


# Fields only a delivered-image frame descriptor carries. A screenshot hash
# guard dict holds a digest (frame_id, sha256, hash, id or base64) and at most
# a width and height, so any of these makes the dict a descriptor.
FRAME_DESCRIPTOR_KEYS = ("session_id", "original_width", "original_height",
                         "logical_width", "logical_height", "scaled")


def is_frame_descriptor(value: Any) -> bool:
    """Whether ``value`` is (or claims to be) an observation frame descriptor.

    An incomplete one is still a descriptor, so validate_frame refuses it
    instead of it passing as a hash guard with the wrong coordinate scale.
    """
    return isinstance(value, Mapping) and any(key in value for key in FRAME_DESCRIPTOR_KEYS)


def validate_frame(frame: Mapping[str, Any], *, session_id: Any,
                   logical_size: tuple[Any, Any], source_size: tuple[Any, Any]) -> str | None:
    """Validate a delivered-image descriptor before posting coordinate input."""
    for key in ("width", "height", "original_width", "original_height", "logical_width", "logical_height"):
        value = frame.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return "invalid frame dimensions"
    if not isinstance(frame.get("frame_id"), str) or not frame["frame_id"]:
        return "invalid frame identity"
    if not session_id or frame.get("session_id") != session_id:
        return "frame session guard failed"
    if (frame["logical_width"], frame["logical_height"]) != logical_size:
        return "frame logical dimensions guard failed"
    if (frame["original_width"], frame["original_height"]) != source_size:
        return "frame capture dimensions guard failed"
    return None



_BUTTON_ROLES = {"button", "imagebutton", "textbutton", "hotspot", "imagemap"}
_BAR_ROLES = {"bar", "slider"}
_TEXT_ROLES = {"input"}


def normalize_role(role: Any) -> str:
    """Map a bridge widget role to button, bar, input, drag, its own name, or ``unknown``."""
    raw = role.strip().casefold() if isinstance(role, str) else ""
    if raw in _BUTTON_ROLES or "button" in raw or "hotspot" in raw:
        return "button"
    if raw in _BAR_ROLES:
        return "bar"
    if raw in _TEXT_ROLES:
        return "input"
    if raw.startswith("drag"):
        return "drag"
    return raw or "unknown"


def operations_for(role: str) -> list[str]:
    """Return the operations a control of this normalized role supports (empty for none)."""
    if role == "button":
        return ["click"]
    if role == "input":
        return ["text"]
    if role == "bar" or role == "viewport":
        return ["value"]
    if role == "drag":
        return ["drop"]
    return []


def image_basename(image_name: Any) -> str | None:
    """Return an image's name without directories, or None when there is none.

    A Ren'Py image name (tag and attributes) is joined with spaces.
    """
    if isinstance(image_name, (list, tuple)):
        # A Ren'Py image name: tag and attributes, never a path.
        parts = [part.strip() for part in image_name if isinstance(part, str) and part.strip()]
        return " ".join(parts) or None
    if not isinstance(image_name, str):
        return None
    name = image_name.strip().replace("\\", "/")
    if not name or name in {".", ".."}:
        return None
    base = name.rsplit("/", 1)[-1].strip()
    if not base or base in {".", ".."}:
        return None
    return base


def _screen_name(value: Any) -> str | None:
    """The screen name of a name or a name tuple, stripped, or None."""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def _int_or_none(value: Any) -> int | None:
    """``value`` when it is an int (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _nonempty_str(value: Any) -> str | None:
    """``value`` stripped when it is a non-blank string, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def assign_control_ids(elements: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Assign canonical ids. The bridge copies this order.

    Widget id, else menu item index, else ``drag_name``, else the action
    string, else the idle-image basename, else ``screen/role/ordinal`` with
    ``synthetic`` set. A drag name or action shared by siblings gains that
    image basename. Further duplicates gain ``#2``. ``image`` is always the
    basename, or null.
    """
    drafts: list[tuple[str, str, str | None, str | None, str, bool, Mapping[str, Any]]] = []
    split_counts: dict[str, int] = {}
    for fallback, element in enumerate(elements):
        screen = _screen_name(element.get("screen"))
        role = normalize_role(element.get("role"))
        widget_id = _nonempty_str(element.get("widget_id"))
        menu_index = _int_or_none(element.get("menu_index"))
        drag_name = _nonempty_str(element.get("drag_name"))
        image = image_basename(element.get("image_name"))
        action = _nonempty_str(element.get("action"))
        synthetic = False
        if widget_id:
            base = f"{screen}/{widget_id}" if screen else widget_id
            source = "widget"
        elif menu_index is not None:
            base = f"{screen or 'choice'}/item/{menu_index}"
            source = "menu"
        elif drag_name:
            base = f"{screen or 'screen'}/{drag_name}"
            source = "drag"
        elif action:
            base = f"{screen or 'screen'}/{action}"
            source = "action"
        elif image:
            base = f"{screen or 'screen'}/{image}"
            source = "image"
        else:
            ordinal = _int_or_none(element.get("ordinal"))
            if ordinal is None:
                ordinal = fallback
            base = f"{screen or 'screen'}/{role}/{ordinal}"
            source = "synthetic"
            synthetic = True
        if source in {"action", "drag"}:
            split_counts[base] = split_counts.get(base, 0) + 1
        drafts.append((base, source, image, screen, role, synthetic, element))

    used: dict[str, int] = {}
    emitted: set[str] = set()
    assigned: list[dict[str, Any]] = []
    for base, source, image, screen, role, synthetic, element in drafts:
        if source in {"action", "drag"} and split_counts.get(base, 0) > 1 and image:
            base = f"{base}/{image}"
        # A repeat takes the next number no earlier control already holds: a
        # widget may be named like a numbered repeat ("GameAction#2").
        count = used.get(base, 0) + 1
        control_id = base if count == 1 else f"{base}#{count}"
        while control_id in emitted:
            count += 1
            control_id = f"{base}#{count}"
        used[base] = count
        emitted.add(control_id)
        record = dict(element)
        record["id"] = control_id
        record["role"] = role
        record["screen"] = screen
        record["image"] = image
        record["operations"] = list(element["operations"]) if isinstance(element.get("operations"), (list, tuple)) else operations_for(role)
        record["synthetic"] = synthetic
        assigned.append(record)
    return assigned


# Ren'Py's standard game-menu screens: their interface buttons stay chrome.
_GAME_MENU_SCREENS = frozenset({"game_menu", "save", "load", "preferences", "history", "help", "about",
                                "main_menu", "navigation", "confirm", "yesno_prompt"})


def _is_chrome(screen: str | None) -> bool:
    """True for the game's interface screens: ``quick_menu`` and injected ``_renforge_`` ones."""
    if not screen:
        return False
    return screen == "quick_menu" or screen.startswith("_renforge_")


def normalize_say_dismiss(value: Any) -> str | None:
    """Return ``dismiss``, else ``dismiss_hard_pause``, when the interaction listens for it, else None."""
    names: list[str] = []
    if isinstance(value, str):
        names = [value]
    elif isinstance(value, (list, tuple, set)):
        names = [item for item in value if isinstance(item, str)]
    found = set(names)
    if "dismiss" in found:
        return "dismiss"
    if "dismiss_hard_pause" in found:
        return "dismiss_hard_pause"
    return None


def _bool(value: Any, default: bool) -> bool:
    """Return ``value`` when it is a bool, else ``default``."""
    if isinstance(value, bool):
        return value
    return default


def is_real_number(value: Any) -> bool:
    """True for a finite int or float that is not a bool.

    The one number check for act payloads, adjustment values and time
    budgets: the host and the injected bridge both call it. An int of any
    size passes; a caller that turns it into a float checks the size.
    """
    return not isinstance(value, bool) and (isinstance(value, int) or isinstance(value, float) and math.isfinite(value))


def _public_axis(value: Any) -> dict[str, Any] | None:
    """Keep an adjustment axis's finite ``value``/``range``/``step``/``page``; None when it has none."""
    if not isinstance(value, Mapping):
        return None
    axis = {
        key: value.get(key) if is_real_number(value.get(key)) else None
        for key in ("value", "range", "step", "page")
    }
    if all(item is None for item in axis.values()):
        return None
    return axis


def _public_adjustment(value: Any) -> dict[str, Any] | None:
    """Public form of a bar's adjustment, or a viewport's ``x``/``y`` axes; None when empty."""
    if not isinstance(value, Mapping):
        return None
    if any(key in value for key in ("value", "range", "step", "page")):
        return _public_axis(value)
    axes = {}
    for name in ("x", "y"):
        axis = _public_axis(value.get(name))
        if axis is not None:
            axes[name] = axis
    return axes or None


def _public_control(control: Mapping[str, Any]) -> dict[str, Any]:
    """Project one raw bridge control onto the public observation fields, with typed defaults."""
    enabled = _bool(control.get("enabled"), True)
    covered = None if "covered" in control and control["covered"] is None else _bool(control.get("covered"), False)
    clickable = control.get("clickable")
    if not isinstance(clickable, bool):
        clickable = enabled and not covered
    bounds = control.get("bounds") if isinstance(control.get("bounds"), dict) else None
    action = control.get("action") if isinstance(control.get("action"), str) else None
    text = control.get("text") if isinstance(control.get("text"), str) else None
    image = control.get("image") if isinstance(control.get("image"), str) else None
    alternate = control.get("alternate") if isinstance(control.get("alternate"), str) else None
    hovered = control.get("hovered") if isinstance(control.get("hovered"), str) else None
    tooltip = control.get("tooltip") if isinstance(control.get("tooltip"), str) else None
    selected = control.get("selected") if isinstance(control.get("selected"), bool) else None
    return {
        "id": control.get("id"),
        "role": control.get("role"),
        "text": text or None,
        "screen": control.get("screen"),
        "action": action,
        "image": image or None,
        # The game's own tooltip, often the only words an image button has.
        "tooltip": tooltip or None,
        "alternate": alternate or None,
        "hovered": hovered or None,
        "selected": selected,
        "adjustment": _public_adjustment(control.get("adjustment")),
        # An input field's current text.
        "value": control.get("value") if isinstance(control.get("value"), str) else None,
        "draggable": control.get("draggable"),
        "droppable": control.get("droppable"),
        # Only scrolls what the screen shows (a viewport or its scrollbar).
        "scroll": control.get("scroll") is True,
        # Runs only NullAction or sound/state actions: a click changes nothing.
        "inert": control.get("inert") is True,
        "operations": list(control.get("operations") or []),
        "enabled": enabled,
        "clickable": clickable,
        "covered": covered,
        "bounds": bounds,
        "visible": control.get("visible"),
        "bounds_reason": control.get("bounds_reason"),
        "coverage_reason": control.get("coverage_reason"),
        "click_point": control.get("click_point"),
        "semantic": bool(control.get("semantic")),
        "occurrences": control.get("occurrences") or [],
        "layer": control.get("layer"),
        "synthetic": bool(control.get("synthetic")),
        "source": control.get("source") if isinstance(control.get("source"), str) else None,
    }


def _is_decision(control: Mapping[str, Any]) -> bool:
    """True when a control can move the game on: enabled, operable, not inert or scroll-only, reachable."""
    if not control.get("enabled", True):
        return False
    if not control.get("operations"):
        # Nothing can be done with it (a bar that only shows a value).
        return False
    if control.get("inert"):
        # A click does nothing (NullAction, a click sound), so a pause
        # showing such buttons is still clicked past.
        return False
    if control.get("scroll"):
        # Scrolling never ends an interaction, so a chat log or task list
        # beside a line of dialogue does not stop the line.
        return False
    if control.get("covered"):
        return False
    if control.get("clickable") is False:
        return False
    bounds = control.get("bounds")
    if isinstance(bounds, dict):
        width = bounds.get("width")
        height = bounds.get("height")
        if isinstance(width, int) and not isinstance(width, bool) and width <= 0:
            return False
        if isinstance(height, int) and not isinstance(height, bool) and height <= 0:
            return False
    return True


def _screens(raw: Mapping[str, Any], overlay_screens: set[str]) -> list[dict[str, Any]]:
    """The shown screens, one per name and layer, with ``modal``, ``overlay`` and ``kept_up`` flags."""
    screens = []
    seen: set[tuple[str, str | None]] = set()
    for item in raw.get("screens") or []:
        if not isinstance(item, Mapping):
            continue
        name = _screen_name(item.get("name"))
        if not name:
            continue
        layer = item.get("layer") if isinstance(item.get("layer"), str) else None
        key = (name, layer)
        if key in seen:
            continue
        seen.add(key)
        screens.append(
            {
                "name": name,
                "layer": layer,
                "modal": item.get("modal") is True,
                "overlay": name in overlay_screens or name.startswith("_renforge_"),
                "kept_up": item.get("kept_up") is True,
            }
        )
    return screens


def strip_text_tags(value: str) -> str:
    """Remove Ren'Py say tags, leaving the words the player would read.

    ``{p}``, ``{p=N}`` and ``{vspace=N}`` become a newline and ``{space=N}`` a
    space, so words never run together. ``{{`` and ``}}`` stay as literal braces.
    The injected bridge runs this same module, so host and game strip alike.
    """
    if not isinstance(value, str) or not value:
        return ""
    out: list[str] = []
    index = 0
    length = len(value)
    # The next "}}" at or after index, searched again only once index passes
    # it, so long text is scanned once rather than once per tag. -1 once none
    # is left.
    close = value.find("}}")
    # The next "{" at or after index, kept the same way, so a run of "}}"
    # pairs does not search the rest of the text for "{" once per pair.
    start = value.find("{")
    while index < length:
        if 0 <= start < index:
            start = value.find("{", index)
        if 0 <= close < index:
            close = value.find("}}", index)
        if close >= 0 and (start < 0 or close < start):
            # A doubled closing brace outside a tag is one literal brace.
            out.append(value[index:close] + "}")
            index = close + 2
            continue
        if start < 0:
            out.append(value[index:])
            break
        out.append(value[index:start])
        if value.startswith("{{", start):
            out.append("{")
            index = start + 2
            continue
        end = value.find("}", start + 1)
        if end < 0:
            out.append(value[start:])
            break
        body = value[start + 1 : end]
        kind = body[1:] if body.startswith("/") else body
        if kind.startswith("="):
            kind = ""
        else:
            kind = kind.split("=", 1)[0].split(":", 1)[0]
        tag = False
        if body.startswith("="):
            tag = True
        elif kind:
            probe = kind[1:] if kind.startswith("#") else kind
            tag = bool(probe) and probe.replace("_", "a").isalnum() and not probe[0].isdigit()
        if not tag:
            out.append(value[start : end + 1])
        elif body.startswith("/"):
            pass
        elif kind in ("p", "vspace"):
            out.append("\n")
        elif kind == "space":
            out.append(" ")
        index = end + 1
    return "".join(out).strip()


def _plain(raw: Mapping[str, Any], text: str) -> str:
    """``text`` without text tags, unless the bridge already removed them (``plain_text``)."""
    return text if raw.get("plain_text") is True else strip_text_tags(text)


def crossed_transcript(events: list[Any], frames: list[Any]) -> list[dict[str, Any]]:
    """Label changes and say lines, in the order the player reached them.

    ``events`` are bridge label and say records with ``seq``. ``frames`` are
    the stable snapshots progression already read, each stamped with
    ``event_seq``. A say event and a frame that show the same line are one
    entry, marked ``seen`` when either says the line is a repeat. The label
    is recorded only when it changes. Text tags are removed,
    except from a frame or event marked ``plain_text`` (the bridge removed
    them already; a second pass would drop an escaped brace).
    """
    ordered = [
        event
        for event in events
        if isinstance(event, Mapping) and event.get("type") in {"label", "say"}
    ]
    ordered.sort(key=lambda event: event.get("seq") if isinstance(event.get("seq"), int) and not isinstance(event.get("seq"), bool) else 0)
    notes: list[dict[str, Any]] = []
    last_label: str | None = None
    last_say: tuple[str | None, str] | None = None
    seen_occurrences: dict[Any, int] = {}
    index = 0

    def emit_label(name: Any) -> None:
        nonlocal last_label
        # Ren'Py's own labels (_start, _main_menu, _gl_test) are not sections
        # the player entered. A game label may still be named main_menu.
        if not isinstance(name, str) or not name or name.startswith("_") or name == last_label:
            return
        last_label = name
        notes.append({"type": "label", "label": name})

    def emit_say(who: Any, what: Any, *, occurrence: Any = None, event: bool = False,
                 seen: Any = None, plain: bool = False) -> None:
        nonlocal last_say
        if not isinstance(what, str):
            return
        text = what if plain else strip_text_tags(what)
        if not text:
            return
        # Speaker names carry text tags too ({noalt}{/noalt} for a nameless voice).
        if isinstance(who, str):
            speaker = (who if plain else strip_text_tags(who)).strip() or None
        else:
            speaker = None
        key = (speaker, text)
        if occurrence is not None:
            if occurrence in seen_occurrences:
                # Older engines queue the un-interpolated source line. The
                # rendered snapshot is authoritative for that same occurrence.
                if not event:
                    notes[seen_occurrences[occurrence]].update({"who": speaker, "what": text})
                    if seen is True:
                        notes[seen_occurrences[occurrence]]["seen"] = True
                    last_say = key
                return
            seen_occurrences[occurrence] = len(notes)
        elif not event and key == last_say:
            return
        last_say = key
        note = {"type": "say", "who": speaker, "what": text}
        if seen is True:
            note["seen"] = True  # already read once since launch: a repeat
        notes.append(note)

    def drain(through: int) -> None:
        nonlocal index
        while index < len(ordered):
            event = ordered[index]
            seq = event.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq > through:
                break
            index += 1
            if event.get("type") == "label":
                emit_label(event.get("label"))
            else:
                emit_say(event.get("who"), event.get("what"), occurrence=event.get("say_id"), event=True,
                         seen=event.get("seen"), plain=event.get("plain_text") is True)

    for frame in frames:
        if not isinstance(frame, Mapping):
            continue
        seq = frame.get("event_seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            drain(seq)
        emit_label(frame.get("label"))
        dialogue = frame.get("dialogue")
        if isinstance(dialogue, Mapping):
            emit_say(dialogue.get("who"), dialogue.get("what"), occurrence=frame.get("say_id"),
                     seen=frame.get("seen"), plain=frame.get("plain_text") is True)
    drain(2**31 - 1)
    return notes


def _dialogue(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """The say window's ``who`` and ``what`` with text tags removed; None when neither is set."""
    dialogue = raw.get("dialogue")
    if not isinstance(dialogue, Mapping):
        return None
    who = dialogue.get("who") if isinstance(dialogue.get("who"), str) else None
    if isinstance(who, str):
        who = _plain(raw, who).strip() or None
    what = dialogue.get("what") if isinstance(dialogue.get("what"), str) else None
    if isinstance(what, str):
        what = _plain(raw, what) or None
    if who is None and what is None:
        return None
    return {"who": who, "what": what}


def _readout(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Other text on screen, tags removed, each entry and the list bounded, with valid int bounds kept."""
    records: list[dict[str, Any]] = []
    for item in raw.get("readout") or []:
        if len(records) >= READOUT_LIMIT:
            break
        if not isinstance(item, Mapping):
            continue
        text = item.get("text")
        if not isinstance(text, str):
            continue
        text = _plain(raw, text)
        if not text:
            continue
        if len(text) > READOUT_TEXT_LIMIT:
            text = text[: READOUT_TEXT_LIMIT - 3] + "..."
        screen = item.get("screen") if isinstance(item.get("screen"), str) and item.get("screen") else None
        record: dict[str, Any] = {"screen": screen, "text": text}
        bounds = item.get("bounds")
        if isinstance(bounds, Mapping):
            cleaned: dict[str, int] = {}
            valid = True
            for key in ("x", "y", "width", "height"):
                value = bounds.get(key)
                if isinstance(value, bool) or not isinstance(value, int):
                    valid = False
                    break
                cleaned[key] = value
            if valid:
                record["bounds"] = cleaned
        records.append(record)
    return records


def _without_dialogue(readout: list[dict[str, Any]], dialogue: Mapping[str, Any] | None,
                      raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Drop readout that only repeats the say window's name and line; ``dialogue`` has them.

    When the bridge names the say screen the line came from
    (``dialogue_screen``), only that screen's texts are dropped: a HUD that
    shows the speaker's name keeps it. Without a name, any matching text goes.
    """
    if not dialogue:
        return readout
    said = {dialogue.get("who"), dialogue.get("what")} - {None}
    source = raw.get("dialogue_screen") if isinstance(raw.get("dialogue_screen"), str) else None
    return [record for record in readout
            if record.get("text") not in said or (source is not None and record.get("screen") != source)]


def _statement(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """The running statement's ``file`` and ``line``; None when neither is known."""
    statement = raw.get("statement")
    if not isinstance(statement, Mapping):
        return None
    file_name = statement.get("file") if isinstance(statement.get("file"), str) else None
    line = statement.get("line")
    if isinstance(line, bool) or not isinstance(line, int):
        line = None
    if file_name is None and line is None:
        return None
    return {"file": file_name, "line": line}


def _on_screen(control: Mapping[str, Any], layers: Mapping[Any, str | None],
               screens: list[dict[str, Any]]) -> bool:
    """Whether ``control`` belongs to one of ``screens``: same name, and same layer when both are known."""
    name = control.get("screen")
    layer = layers.get(control.get("id"))
    return any(screen["name"] == name and (layer is None or screen["layer"] is None or screen["layer"] == layer)
               for screen in screens)


def classify(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Turn the bridge's observe records into the snapshot ``renforge_observe`` returns."""
    overlay_screens = {
        name
        for name in (raw.get("overlay_screens") or [])
        if isinstance(name, str) and name
    }
    screens = _screens(raw, overlay_screens)
    elements = [item for item in (raw.get("elements") or []) if isinstance(item, Mapping)]
    controls = []
    chrome = []
    # The layer each control was drawn on: a screen is one name on one layer.
    layers: dict[Any, str | None] = {}
    for item in assign_control_ids(elements):
        control = _public_control(item)
        layers[control.get("id")] = item.get("layer") if isinstance(item.get("layer"), str) else None
        # Screen-name chrome, or controls whose actions are only Ren'Py interface
        # actions (menus, skip, rollback, saves), never story decisions.
        if _is_chrome(control.get("screen")) or item.get("chrome") is True:
            chrome.append(control)
        else:
            controls.append(control)

    say_dismiss = normalize_say_dismiss(raw.get("say_dismiss"))
    modal = any(screen["modal"] for screen in screens)
    decisions = [control for control in controls if _is_decision(control)]
    if not decisions and say_dismiss is None:
        # Nothing else moves the game on, so interface actions on this
        # interaction's own screen are its choices: a splash disclaimer whose
        # buttons are MainMenu() and Quit(). A HUD kept
        # up, the quick menu, and Ren'Py's game menu keep them as chrome.
        own = [screen for screen in screens if not screen["kept_up"]]
        promoted = [control for control in chrome
                    if _on_screen(control, layers, own) and not _is_chrome(control.get("screen"))
                    and control.get("screen") not in _GAME_MENU_SCREENS]
        if any(_is_decision(control) for control in promoted):
            controls.extend(promoted)
            chrome = [control for control in chrome if control not in promoted]
            decisions = [control for control in controls if _is_decision(control)]
    dialogue = _dialogue(raw)
    first_pause = dialogue is None and raw.get("seen") is False
    if say_dismiss == "dismiss" and not modal and (dialogue is not None or first_pause):
        # Ren'Py ends this line on a plain click. Buttons on screens kept up
        # from earlier lines (a phone or codex HUD) are not what this line
        # waits for, so they stay controls rather than a choice. Screens that
        # belong to this moment (shown with the line, or the interaction's
        # own) still stop it. A pause with no line is clicked past the same
        # way the first time (a title card during a cutscene); one already
        # passed is a hub the game keeps coming back to, so it is a choice.
        kept_up = [screen for screen in screens if screen["kept_up"]]
        decisions = [control for control in decisions if not _on_screen(control, layers, kept_up)]
    omitted = raw.get("omitted") if isinstance(raw.get("omitted"), Mapping) else {}
    if modal or decisions:
        forward = "choose"
    elif omitted.get("unclassified") or omitted.get("focus_truncated"):
        forward = "none"
    elif say_dismiss == "dismiss_hard_pause":
        forward = "wait"
    elif say_dismiss == "dismiss":
        forward = "dismiss"
    else:
        forward = "none"

    stable = raw.get("stable") is True
    reason = raw.get("unstable_reason")
    if reason not in {"transition", "not_ready", "pause"}:
        reason = None
    if stable:
        reason = None
    elif reason is None:
        reason = "not_ready"

    label = raw.get("label") if isinstance(raw.get("label"), str) else None
    frame_hash = raw.get("frame_hash") if isinstance(raw.get("frame_hash"), str) else None
    lifecycle = raw.get("lifecycle")
    lifecycle = lifecycle if isinstance(lifecycle, Mapping) else {}
    phase = lifecycle.get("phase")
    if phase not in {"unknown", "playing", "main_menu", "ended"}:
        phase = "unknown"
    ending = lifecycle.get("ending")
    ending = dict(ending) if phase == "ended" and isinstance(ending, Mapping) and ending.get("reason") == "script_return" else None
    if phase == "ended" and ending is None:
        phase = "main_menu"
    return {
        "session_id": raw.get("session_id"),
        "observation_id": raw.get("observation_id"),
        "interaction": _int_or_none(raw.get("interaction")),
        "stable": stable,
        "unstable_reason": reason,
        "statement": _statement(raw),
        "label": label,
        # True when this statement already finished once since launch.
        "seen": raw.get("seen") if isinstance(raw.get("seen"), bool) else None,
        "lifecycle": {"phase": phase, "ending": ending},
        "dialogue": dialogue,
        "text_revealing": raw.get("text_revealing"),
        # Set while Ren'Py's exception screen is up: {"message", "traceback_file"}.
        "game_error": dict(raw["game_error"]) if isinstance(raw.get("game_error"), Mapping) else None,
        "screens": screens,
        "say_dismiss": say_dismiss,
        "forward": forward,
        "controls": controls,
        "chrome": chrome,
        "readout": _without_dialogue(_readout(raw), dialogue, raw),
        "input_candidates": list(raw.get("input_candidates") or []),
        # Key bindings of the screens shown: a screen may continue only on a
        # key ("Press SPACE to go on"); `act` sends the given key/<name>.
        "keys": [dict(item) for item in raw.get("keys") or () if isinstance(item, Mapping)],
        "frame_hash": frame_hash or None,
        "frame_id": raw.get("frame_id"),
        "frame": raw.get("frame"),
        "screenshot": raw.get("screenshot"),
        "omitted": {
            "focus_truncated": bool(omitted.get("focus_truncated")),
            "unclassified": bool(omitted.get("unclassified")),
            "readout_truncated": bool(omitted.get("readout_truncated")),
        },
    }


def progression_boundary(snapshot: Mapping[str, Any]) -> str | None:
    """A menu is always a boundary; only engine evidence establishes an end."""
    if snapshot.get("game_error"):
        return "error"
    lifecycle = snapshot.get("lifecycle") or {}
    if lifecycle.get("phase") == "ended":
        return "end"
    if lifecycle.get("phase") == "main_menu":
        return "main_menu"
    omitted = snapshot.get("omitted") or {}
    if omitted.get("unclassified") or omitted.get("focus_truncated"):
        return "unsupported"
    forward = snapshot.get("forward")
    return forward if forward in ("choose", "none") else None


def _find_control(snapshot: Mapping[str, Any], control_id: str) -> dict[str, Any] | None:
    """A copy of the control or chrome entry with this id, or None."""
    for bucket in ("controls", "chrome"):
        for item in snapshot.get(bucket) or []:
            if isinstance(item, Mapping) and item.get("id") == control_id:
                return dict(item)
    return None


def validate_act_payload(payload: Mapping[str, Any]) -> str | None:
    """Validate every supplied field before the bridge can mutate anything."""
    # observation_id alone is enough: it already covers interaction and session.
    if payload.get("interaction") is None:
        if payload.get("observation_id") is None:
            return "stale"
    elif _int_or_none(payload.get("interaction")) is None:
        return "stale"
    has_id = isinstance(payload.get("id"), str) and bool(payload.get("id"))
    has_key = payload.get("key") is not None
    if "input" in payload:
        # One value for any control type; the bridge expands it per control.
        if has_key or any(payload.get(name) is not None for name in ("text", "value", "x", "y", "drop")):
            return "unsupported"
        item = payload["input"]
        if not (item is None or isinstance(item, (str, bool)) or is_real_number(item)
                or (isinstance(item, Mapping) and set(item) <= {"x", "y"}
                    and all(v is None or is_real_number(v) for v in item.values()))):
            return "unsupported_input"
    if has_key and (has_id or any(payload.get(name) is not None for name in ("text", "value", "x", "y", "drop"))):
        return "key_or_control"
    if not has_id and not has_key:
        return "missing"
    if payload.get("text") is not None and not isinstance(payload["text"], str):
        return "text_required"
    for name in ("value", "x", "y"):
        if payload.get(name) is not None and not is_real_number(payload[name]):
            return "value_required"
    if payload.get("drop") is not None and not isinstance(payload["drop"], str):
        return "unsupported"
    if payload.get("hold") is not None and (not isinstance(payload["hold"], bool) or not has_key):
        return "unsupported"
    if "submit" in payload and not isinstance(payload["submit"], bool):
        return "unsupported"
    for name in ("session_id", "observation_id"):
        if payload.get(name) is not None and (not isinstance(payload[name], str) or not payload[name]):
            return "stale"
    return None


def guard_identity(snapshot: Mapping[str, Any], interaction: Any, *,
                   session_id: str | None = None, observation_id: str | None = None,
                   allow_pause: bool = False) -> str | None:
    """Return ``"stale"`` or ``"unstable"``, or None when the token still names this frame.

    A given ``session_id`` or ``observation_id`` must match; ``observation_id``
    alone (``interaction`` None) is enough, since it covers the interaction.
    The frame must be stable; ``allow_pause`` also accepts a frame that is
    unstable only because a short pause is pending.
    """
    if session_id is not None and snapshot.get("session_id") != session_id:
        return "stale"
    if observation_id is not None and snapshot.get("observation_id") != observation_id:
        return "stale"
    pausing = allow_pause and snapshot.get("unstable_reason") == "pause"
    if snapshot.get("stable") is not True and not pausing:
        return "unstable"
    if interaction is None and observation_id is not None:
        return None
    if _int_or_none(interaction) is None or snapshot.get("interaction") != interaction:
        return "stale"
    return None


def guard_act(
    snapshot: Mapping[str, Any],
    interaction: Any,
    control_id: str,
    *,
    text: str | None = None,
    value: Any = None,
    x: Any = None,
    y: Any = None,
    drop: str | None = None,
    session_id: str | None = None,
    observation_id: str | None = None,
) -> str | None:
    """Return a refusal, or None when the bridge may post this control's input.

    ``stable`` false is never a legal token, even when ``interaction`` matches.
    """
    refusal = guard_identity(snapshot, interaction, session_id=session_id, observation_id=observation_id)
    if refusal:
        return refusal
    found = _find_control(snapshot, control_id)
    if found is None:
        return "missing"
    if not found.get("enabled", True):
        return "disabled"
    if found.get("covered") or found.get("clickable") is False:
        return "covered"
    operations = found.get("operations") or []
    if "click" in operations and drop is None:
        # Text or a value the control cannot take is refused, not dropped
        # on the way to a click.
        if text is not None and "text" not in operations:
            return "unsupported"
        if any(item is not None for item in (value, x, y)) and "value" not in operations:
            return "unsupported"
        return None
    if "text" in operations:
        if not isinstance(text, str):
            return "text_required"
        return None
    if "value" in operations:
        if found.get("role") == "viewport":
            if x is None and y is None:
                return "value_required"
            if x is not None and not is_real_number(x):
                return "value_required"
            if y is not None and not is_real_number(y):
                return "value_required"
            return None
        if not is_real_number(value):
            return "value_required"
        return None
    if "drop" in operations:
        if drop is not None and not isinstance(drop, str):
            return "unsupported"
        return None
    return "unsupported"


def guard_dismiss(snapshot: Mapping[str, Any], interaction: Any, *,
                  session_id: str | None = None, observation_id: str | None = None,
                  past_optional_controls: bool = False, allow_pause: bool = False) -> str | None:
    """Return a refusal, or None when ``queue_event('dismiss')`` is legal.

    ``allow_pause`` lets a line whose pause never ends (``{w=1.0}{nw}`` that
    stays a pause) be clicked once; every other check still applies.
    """
    refusal = guard_identity(snapshot, interaction, session_id=session_id, observation_id=observation_id,
                             allow_pause=allow_pause)
    if refusal:
        return refusal
    omitted = snapshot.get("omitted") or {}
    if omitted.get("unclassified") or omitted.get("focus_truncated"):
        return "unsupported"
    modal = any(
        isinstance(screen, Mapping) and screen.get("modal") is True
        for screen in snapshot.get("screens") or []
    )
    if snapshot.get("say_dismiss") != "dismiss" or modal:
        return "not_dismiss"
    if past_optional_controls:
        # The line accepts a plain click; menus and inputs never do.
        return None
    # classify already weighed the controls (buttons on a HUD kept up from
    # earlier lines do not hold a line), so the guard follows its verdict.
    if snapshot.get("forward") != "dismiss":
        return "not_dismiss"
    return None
