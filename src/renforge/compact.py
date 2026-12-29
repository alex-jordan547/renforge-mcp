"""Compact observations for agents: the same facts without defaults or repeats.

``renforge_observe`` always returns this form, and so does an observation a
refused click or choice carries; ``renforge_list_ui_elements`` gives a
control's full record, and ``renforge_explain(id=...)`` adds the code behind
a control. It keeps every fact an agent acts on and drops fields
that only restate defaults (``null``, ``false``, empty lists), per-occurrence
render paths, and data repeated elsewhere. Chrome (the game's menu and
quick-menu buttons) is reduced to ids and labels.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Shown only when they say something other than the usual "yes".
_TRUE_BY_DEFAULT = ("enabled", "clickable", "visible")
_DROPPED = {"occurrences", "layer", "screen", "synthetic", "semantic", "render_path"}


def _centre(bounds: Any) -> dict[str, int] | None:
    """The centre point of ``bounds``, or None when they are not a complete rectangle."""
    if not isinstance(bounds, Mapping):
        return None
    try:
        return {"x": int(bounds["x"] + bounds["width"] // 2), "y": int(bounds["y"] + bounds["height"] // 2)}
    except (KeyError, TypeError):
        return None


def compact_control(control: Mapping[str, Any], *, chrome: bool = False) -> dict[str, Any]:
    """Return one control without default values, render detail or a click point at its centre.

    ``chrome`` keeps only the id, text and any unusual enabled, clickable,
    visible or covered state.
    """
    out: dict[str, Any] = {}
    for key, value in control.items():
        if key in _DROPPED:
            continue
        if key in _TRUE_BY_DEFAULT:
            if value is not True:
                out[key] = value
            continue
        if value is None or value is False or value == [] or value == {}:
            continue
        if key == "click_point" and value == _centre(control.get("bounds")):
            continue
        out[key] = value
    if chrome:
        keep = {"id", "text", *_TRUE_BY_DEFAULT, "covered"}
        out = {key: value for key, value in out.items() if key in keep}
    return out


def compact_observation(snapshot: Any) -> Any:
    """Return the compact observation; never mutates the snapshot."""
    if not isinstance(snapshot, Mapping):
        return snapshot
    out: dict[str, Any] = {}
    for key, value in snapshot.items():
        if value is None:
            continue
        if key == "keys" and not value:
            continue
        if key in ("controls", "input_candidates") and isinstance(value, list):
            out[key] = [compact_control(item) for item in value if isinstance(item, Mapping)]
        elif key == "chrome" and isinstance(value, list):
            out[key] = [compact_control(item, chrome=True) for item in value if isinstance(item, Mapping)]
        elif key == "readout" and isinstance(value, list):
            out[key] = [{k: v for k, v in item.items() if k != "bounds"} if isinstance(item, Mapping) else item
                        for item in value]
        elif key == "omitted" and isinstance(value, Mapping):
            flagged = {k: v for k, v in value.items() if v}
            if flagged:
                out[key] = flagged
        elif key == "frame" and isinstance(value, Mapping):
            # Kept whole, session_id included: it is click_at's frame descriptor.
            out[key] = dict(value)
        elif key == "screenshot" and isinstance(snapshot.get("frame"), Mapping):
            continue  # the frame already gives the image size
        elif key == "frame_hash" and value == snapshot.get("frame_id"):
            continue
        elif (key == "frame_id" and isinstance(snapshot.get("frame"), Mapping)
              and snapshot["frame"].get("frame_id") == value):
            continue  # frame carries it
        elif key == "screens" and isinstance(value, list):
            out[key] = [{k: v for k, v in item.items() if v is not False} if isinstance(item, Mapping) else item
                        for item in value]
        else:
            out[key] = value
    return out
