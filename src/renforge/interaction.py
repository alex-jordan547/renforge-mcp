"""Pure gameplay contract shared by the host and the injected Ren'Py bridge.

Only standard-library imports belong here. The launcher embeds this source in
an ordinary Python module, outside Ren'Py store/rollback, so control ids, roles
and operations have exactly one implementation on both sides.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Longest text the bridge keeps for one scene node or label.
READOUT_TEXT_LIMIT = 400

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


