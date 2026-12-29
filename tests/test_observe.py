"""Classifier and host play-loop tests for observe, act, and advance_until. No Ren'Py process."""

from __future__ import annotations

import base64
import hashlib
from types import SimpleNamespace

import pytest

from renforge.interaction import (
    classify,
    crossed_transcript,
    guard_act,
    guard_dismiss,
    guard_identity,
    progression_boundary,
)
from renforge.observe import apply_screenshot


def _element(**overrides):
    element = {
        "screen": "say",
        "role": "button",
        "text": None,
        "enabled": True,
        "clickable": True,
        "covered": False,
        "widget_id": None,
        "image_name": None,
        "menu_index": None,
        "ordinal": 0,
        "action": "Return",
        "bounds": {"x": 10, "y": 20, "width": 40, "height": 16},
    }
    element.update(overrides)
    return element


def _raw(**overrides):
    raw = {
        "interaction": 4,
        "stable": True,
        "unstable_reason": None,
        "statement": {"file": "game/script.rpy", "line": 22},
        "label": "start",
        "dialogue": {"who": None, "what": "Hello"},
        "screens": [{"name": "say", "layer": "screens", "modal": False}],
        "say_dismiss": "dismiss",
        "overlay_screens": ["quick_menu"],
        "elements": [],
        "omitted": {"focus_truncated": False, "unclassified": False},
        "frame_hash": None,
    }
    raw.update(overrides)
    return raw


def _ids(snapshot, bucket="controls"):
    return [item["id"] for item in snapshot[bucket]]


def test_dialogue_what_drops_text_tags():
    shown = classify(
        _raw(dialogue={"who": "GUIDE", "what": "{alpha=0.5}{i}Hello{/i}{w=2.0}{nw}"})
    )
    assert shown["dialogue"] == {"who": "GUIDE", "what": "Hello"}

    paragraph = classify(_raw(dialogue={"who": None, "what": "One{p}Two"}))
    assert paragraph["dialogue"]["what"] == "One\nTwo"


def test_text_the_bridge_already_stripped_keeps_its_literal_braces():
    """Stripping twice would drop an escaped brace: ``{{b}}`` is ``{b}`` once, nothing twice."""
    plain = classify(_raw(plain_text=True, dialogue={"who": "GUIDE", "what": "Press {b} now"},
                          readout=[{"screen": "hud", "text": "Score {b}"}]))
    assert plain["dialogue"] == {"who": "GUIDE", "what": "Press {b} now"}
    assert [item["text"] for item in plain["readout"]] == ["Score {b}"]
    # A reply without the flag (an older bridge, a hand-built raw) is stripped here.
    legacy = classify(_raw(dialogue={"who": None, "what": "Press {{b}} now"},
                           readout=[{"screen": "hud", "text": "Score {{b}}"}]))
    assert legacy["dialogue"]["what"] == "Press {b} now"
    assert [item["text"] for item in legacy["readout"]] == ["Score {b}"]


def test_classify_drops_tag_only_text_and_say_window_repeats():
    tags_only = classify(_raw(dialogue={"who": None, "what": "{w}{nw}"}))
    assert tags_only["dialogue"] is None

    literal = classify(_raw(dialogue={"who": None, "what": "Use {{b}} here"}))
    assert literal["dialogue"]["what"] == "Use {b} here"

    # The say window's own texts are dialogue, not readout as well.
    repeated = classify(_raw(dialogue={"who": "Mira", "what": "A fine name."},
                             readout=[{"screen": "say", "text": "Mira"},
                                      {"screen": "say", "text": "A fine name."},
                                      {"screen": "day_overlay", "text": "13"}]))
    assert [r["text"] for r in repeated["readout"]] == ["13"]

    # A nameless narrator voice is a name made only of tags.
    nameless = classify(_raw(dialogue={"who": "{noalt}{/noalt}", "what": "She smiles."}))
    assert nameless["dialogue"] == {"who": None, "what": "She smiles."}
    assert classify(_raw(dialogue={"who": "{b}Mira{/b}", "what": "Hi."}))["dialogue"]["who"] == "Mira"


def test_only_the_say_screen_texts_are_dropped_as_dialogue():
    """A HUD that shows the speaker's name is not the say window repeating it."""
    snapshot = classify(_raw(dialogue={"who": "Mira", "what": "A fine name."}, dialogue_screen="say",
                             readout=[{"screen": "say", "text": "Mira"},
                                      {"screen": "say", "text": "A fine name."},
                                      {"screen": "party_hud", "text": "Mira"}]))
    assert snapshot["readout"] == [{"screen": "party_hud", "text": "Mira"}]


def test_readout_does_not_change_forward_or_become_a_control():
    snapshot = classify(
        _raw(
            say_dismiss="dismiss",
            readout=[
                {
                    "screen": "sandbox",
                    "text": "Day 1",
                    "bounds": {"x": 1, "y": 2, "width": 80, "height": 20},
                },
                {"screen": "sandbox", "text": "{b}Evening{/b}"},
                {"screen": "sandbox", "text": "   "},
                {"screen": "quick_menu", "text": "Skip"},
            ],
            elements=[
                _element(screen="quick_menu", text="Skip", action="Skip", ordinal=1),
            ],
        )
    )

    assert snapshot["forward"] == "dismiss"
    assert snapshot["controls"] == []
    assert snapshot["readout"] == [
        {
            "screen": "sandbox",
            "text": "Day 1",
            "bounds": {"x": 1, "y": 2, "width": 80, "height": 20},
        },
        {"screen": "sandbox", "text": "Evening"},
        {"screen": "quick_menu", "text": "Skip"},
    ]

    capped = classify(_raw(readout=[{"screen": "notes", "text": "line %s" % index} for index in range(80)]))
    assert len(capped["readout"]) == 64
    assert capped["forward"] == "dismiss"


def test_say_with_quick_menu_is_dismiss_and_chrome():
    snapshot = classify(
        _raw(
            elements=[
                _element(screen="quick_menu", text="Skip", action="Skip", ordinal=1),
                _element(screen="quick_menu", text="Save", action="ShowMenu", ordinal=2),
            ]
        )
    )

    assert snapshot["forward"] == "dismiss"
    assert snapshot["controls"] == []
    assert [item["text"] for item in snapshot["chrome"]] == ["Skip", "Save"]


def test_menu_items_choose_with_caption_ids():
    snapshot = classify(
        _raw(
            say_dismiss=None,
            dialogue=None,
            screens=[{"name": "choice", "layer": "screens", "modal": True}],
            elements=[
                _element(screen="choice", role="textbutton", text="Left", menu_index=0, ordinal=0),
                _element(screen="choice", role="button", text="Right", menu_index=1, ordinal=1),
            ],
        )
    )

    assert snapshot["forward"] == "choose"
    assert _ids(snapshot) == ["choice/item/0", "choice/item/1"]
    assert [item["text"] for item in snapshot["controls"]] == ["Left", "Right"]


def test_hard_pause_imagebuttons_choose_by_idle_image_name():
    snapshot = classify(
        _raw(
            say_dismiss="dismiss_hard_pause",
            label="hub",
            screens=[{"name": "hub", "layer": "master", "modal": False}],
            elements=[
                _element(
                    screen="hub",
                    role="imagebutton",
                    text=None,
                    widget_id=None,
                    image_name="images/gate_tile_1.png",
                    action="Function",
                    ordinal=3,
                )
            ],
        )
    )

    assert snapshot["forward"] == "choose"
    assert snapshot["screens"][0]["modal"] is False
    assert _ids(snapshot) == ["hub/Function"]
    assert snapshot["controls"][0]["image"] == "gate_tile_1.png"
    assert snapshot["controls"][0]["synthetic"] is False
    assert snapshot["controls"][0]["action"] == "Function"


def test_text_field_stops_dismiss_even_when_say_is_listening():
    snapshot = classify(
        _raw(
            say_dismiss="dismiss",
            elements=[
                _element(
                    screen="input",
                    role="input",
                    text="Your name...",
                    widget_id="input",
                    action=None,
                )
            ],
        )
    )

    assert snapshot["forward"] == "choose"
    assert snapshot["controls"][0]["id"] == "input/input"
    assert snapshot["controls"][0]["operations"] == ["text"]


def test_hard_pause_without_decisions_is_wait_and_not_dismissed():
    snapshot = classify(
        _raw(
            say_dismiss="dismiss_hard_pause",
            elements=[_element(screen="quick_menu", text="Skip", action="Skip")],
        )
    )

    assert snapshot["forward"] == "wait"
    assert snapshot["controls"] == []
    assert snapshot["chrome"][0]["text"] == "Skip"


def test_modal_call_screen_chooses_without_say_behavior():
    snapshot = classify(
        _raw(
            say_dismiss=None,
            dialogue=None,
            screens=[{"name": "codex", "layer": "screens", "modal": True}],
            elements=[
                _element(
                    screen="codex",
                    role="imagebutton",
                    widget_id="codex_close",
                    image_name="gui/close.png",
                )
            ],
        )
    )

    assert snapshot["forward"] == "choose"
    assert _ids(snapshot) == ["codex/codex_close"]
    assert snapshot["controls"][0]["image"] == "close.png"


def test_imagebutton_and_hotspot_are_clickable_buttons():
    snapshot = classify(
        _raw(
            say_dismiss=None,
            screens=[{"name": "map", "layer": "master", "modal": True}],
            elements=[
                _element(screen="map", role="imagebutton", widget_id="door"),
                _element(screen="map", role="hotspot", widget_id="path", ordinal=1),
            ],
        )
    )

    assert [(item["role"], item["operations"]) for item in snapshot["controls"]] == [
        ("button", ["click"]),
        ("button", ["click"]),
    ]


def test_bar_viewport_and_drag_use_their_renpy_operations():
    snapshot = classify(
        _raw(
            say_dismiss="dismiss_hard_pause",
            screens=[{"name": "puzzle", "layer": "master", "modal": False}],
            elements=[
                _element(
                    screen="puzzle",
                    role="bar",
                    widget_id="volume",
                    action="Preference",
                    adjustment={"value": 2, "range": 10, "step": 1, "page": 2},
                    selected=True,
                ),
                _element(
                    screen="puzzle",
                    role="viewport",
                    widget_id="log",
                    action=None,
                    adjustment={"x": {"value": 0, "range": 80, "step": 8, "page": 40}, "y": {"value": 12, "range": 90, "step": 9, "page": 45}},
                    ordinal=1,
                ),
                _element(
                    screen="puzzle",
                    role="drag",
                    widget_id="token",
                    action="Drag",
                    alternate='ShowMenu("load")',
                    hovered="Function(ShowHint)",
                    tooltip="Drag the token onto the board.",
                    ordinal=2,
                ),
            ],
        )
    )

    assert snapshot["forward"] == "choose"
    assert [item["operations"] for item in snapshot["controls"]] == [["value"], ["value"], ["drop"]]
    assert snapshot["controls"][0]["adjustment"]["value"] == 2
    assert snapshot["controls"][0]["selected"] is True
    assert snapshot["controls"][1]["adjustment"]["y"]["value"] == 12
    assert snapshot["controls"][2]["alternate"] == 'ShowMenu("load")'
    assert snapshot["controls"][2]["hovered"] == "Function(ShowHint)"
    assert snapshot["controls"][2]["tooltip"] == "Drag the token onto the board."


def test_unstable_snapshot_is_not_a_choice_token():
    """A guarded select_choice refuses a frame that is still changing, whatever its ids."""
    snapshot = classify(
        _raw(
            stable=False,
            unstable_reason="transition",
            elements=[_element(screen="choice", widget_id="go", menu_index=0)],
            screens=[{"name": "choice", "layer": "screens", "modal": True}],
        )
    )

    assert snapshot["stable"] is False
    assert snapshot["unstable_reason"] == "transition"
    assert guard_identity(snapshot, snapshot["interaction"]) == "unstable"


def test_say_with_non_modal_hotspot_stops_before_actionable_ui():
    snapshot = classify(
        _raw(
            say_dismiss="dismiss",
            screens=[
                {"name": "say", "layer": "screens", "modal": False},
                {"name": "shrine", "layer": "master", "modal": False},
            ],
            elements=[_element(screen="shrine", role="hotspot", widget_id="touch")],
        )
    )

    assert snapshot["forward"] == "choose"
    assert _ids(snapshot) == ["shrine/touch"]


def test_disabled_hard_pause_control_does_not_force_choose():
    snapshot = classify(
        _raw(
            say_dismiss="dismiss_hard_pause",
            screens=[{"name": "map", "layer": "master", "modal": False}],
            elements=[_element(screen="map", widget_id="door", enabled=False, clickable=False)],
        )
    )

    assert snapshot["forward"] == "wait"
    assert snapshot["controls"][0]["id"] == "map/door"


def test_action_names_the_control_and_image_only_splits_siblings():
    snapshot = classify(
        _raw(
            say_dismiss="dismiss_hard_pause",
            screens=[{"name": "sandbox", "layer": "screens", "modal": False}],
            elements=[
                _element(
                    screen="sandbox",
                    role="imagebutton",
                    text=None,
                    image_name="images/dial_tile.png",
                    action="Function(NextHour)",
                    ordinal=0,
                ),
                _element(
                    screen="sandbox",
                    role="imagebutton",
                    text=None,
                    image_name="images/chart_tile.png",
                    action="Function(ShowMap)",
                    ordinal=1,
                ),
                _element(
                    screen="map",
                    role="imagebutton",
                    text=None,
                    image_name="ok.png",
                    action="Return",
                    ordinal=0,
                ),
                _element(
                    screen="map",
                    role="imagebutton",
                    text=None,
                    image_name="cancel.png",
                    action="Return",
                    ordinal=1,
                ),
                _element(
                    screen="map",
                    role="imagebutton",
                    text=None,
                    image_name="door.png",
                    action="Return",
                    ordinal=2,
                ),
                _element(
                    screen="map",
                    role="imagebutton",
                    text=None,
                    image_name="images/door.png",
                    action="Return",
                    ordinal=3,
                ),
            ],
        )
    )

    assert _ids(snapshot) == [
        "sandbox/Function(NextHour)",
        "sandbox/Function(ShowMap)",
        "map/Return/ok.png",
        "map/Return/cancel.png",
        "map/Return/door.png",
        "map/Return/door.png#2",
    ]
    assert [item["image"] for item in snapshot["controls"]] == [
        "dial_tile.png",
        "chart_tile.png",
        "ok.png",
        "cancel.png",
        "door.png",
        "door.png",
    ]


def test_drag_name_is_the_id_and_image_only_splits_siblings():
    snapshot = classify(
        _raw(
            say_dismiss="dismiss_hard_pause",
            screens=[{"name": "minigame", "layer": "screens", "modal": False}],
            elements=[
                _element(
                    screen="minigame",
                    role="drag",
                    text=None,
                    action="Function(Place)",
                    drag_name="ribbon",
                    image_name="images/ribbon.png",
                    ordinal=0,
                ),
                _element(
                    screen="minigame",
                    role="drag",
                    text=None,
                    action="Function(Place)",
                    drag_name="vase",
                    image_name="images/vase.png",
                    ordinal=1,
                ),
                _element(
                    screen="minigame",
                    role="drag",
                    text=None,
                    action="Function(Place)",
                    drag_name="vase",
                    image_name="images/vase_b.png",
                    ordinal=2,
                ),
            ],
        )
    )

    assert _ids(snapshot) == ["minigame/ribbon", "minigame/vase/vase.png", "minigame/vase/vase_b.png"]
    assert [item["image"] for item in snapshot["controls"]] == ["ribbon.png", "vase.png", "vase_b.png"]


def test_modal_say_stops_kinetic_advance():
    snapshot = classify(
        _raw(screens=[{"name": "say", "layer": "screens", "modal": True}])
    )

    assert snapshot["forward"] == "choose"
    assert snapshot["say_dismiss"] == "dismiss"


def test_dismiss_wins_when_both_say_events_are_present():
    snapshot = classify(_raw(say_dismiss=["dismiss_hard_pause", "dismiss"]))

    assert snapshot["say_dismiss"] == "dismiss"
    assert snapshot["forward"] == "dismiss"


def _real_png(width=64, height=32):
    import io

    from PIL import Image

    output = io.BytesIO()
    Image.new("RGB", (width, height)).save(output, format="PNG")
    return output.getvalue()


def test_screenshot_hash_matches_the_attached_bytes():
    png = _real_png()
    raw, attached = apply_screenshot(
        _raw(screenshot_base64=base64.b64encode(png).decode("ascii"), sha256="stale")
    )

    assert attached == png
    assert raw["frame_hash"] == hashlib.sha256(png).hexdigest()
    assert "screenshot_base64" not in raw
    assert classify(raw)["frame_hash"] == hashlib.sha256(png).hexdigest()


def test_screen_or_label_names_do_not_establish_ending():
    raw = _raw(interaction=1, say_dismiss="dismiss",
               screens=[{"name": "main_menu", "layer": "screens", "modal": False}])
    raw["label"] = "ending"
    assert classify(raw)["lifecycle"] == {"phase": "unknown", "ending": None}


def test_apply_screenshot_rejects_invalid_payload():
    with pytest.raises(ValueError):
        apply_screenshot(_raw(screenshot_base64="not-base64"))


def _png_with_bad_pixels():
    """A whole PNG whose chunk CRCs are right but whose image data does not inflate."""
    import zlib

    png = _real_png()
    start = png.index(b"IDAT") - 4
    length = int.from_bytes(png[start:start + 4], "big")
    body = b"\x78\x9c" + b"\xff" * (length - 2)  # a zlib header, then a broken stream
    chunk = length.to_bytes(4, "big") + b"IDAT" + body + zlib.crc32(b"IDAT" + body).to_bytes(4, "big")
    return png[:start] + chunk + png[start + 12 + length:]


@pytest.mark.parametrize("data", [
    b"\x89PNG\r\n\x1a\n",                                        # a signature and no chunks
    b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + (64).to_bytes(4, "big") + (32).to_bytes(4, "big") + b"rest",
    _real_png()[:-20],                                                # cut before IEND
    _png_with_bad_pixels(),                                           # right CRCs, broken pixels
    b"GIF89a not a png at all",
])
def test_apply_screenshot_rejects_a_small_image_that_is_not_a_whole_png(data):
    """Valid base64 under the size limit is still checked as a PNG."""
    with pytest.raises(ValueError):
        apply_screenshot(_raw(screenshot_base64=base64.b64encode(data).decode("ascii")))


def test_apply_screenshot_rejects_a_large_png_cut_before_its_end():
    """Over the size limit, a PNG missing its last chunk is refused, not converted."""
    import io
    import os

    from PIL import Image
    from renforge.util.images import MCP_PNG_MAX_BYTES

    output = io.BytesIO()
    Image.frombytes("RGB", (400, 400), os.urandom(400 * 400 * 3)).save(output, format="PNG")
    png = output.getvalue()
    assert len(png) > MCP_PNG_MAX_BYTES
    with pytest.raises(ValueError):
        apply_screenshot(_raw(screenshot_base64=base64.b64encode(png[:-12]).decode("ascii")))
    raw, attached = apply_screenshot(_raw(screenshot_base64=base64.b64encode(png).decode("ascii")))
    assert len(attached) <= MCP_PNG_MAX_BYTES


@pytest.mark.parametrize("size", ["small", "large"])
@pytest.mark.parametrize("damage", ["crc_cut", "crc_flipped", "trailing_bytes",
                                    "bad_iend_then_good", "second_iend"])
def test_bounded_png_refuses_a_damaged_end_chunk(size, damage):
    """Pillow does not check IEND's CRC, so a cut or damaged end is caught first."""
    import io
    import os

    from PIL import Image
    from renforge.util.images import MCP_PNG_MAX_BYTES, bounded_png

    side = 20 if size == "small" else 400
    output = io.BytesIO()
    Image.frombytes("RGB", (side, side), os.urandom(side * side * 3)).save(output, format="PNG")
    png = output.getvalue()
    assert (len(png) > MCP_PNG_MAX_BYTES) == (size == "large")
    iend = png[-12:]
    damaged = {"crc_cut": png[:-4],
               "crc_flipped": png[:-1] + bytes([png[-1] ^ 1]),
               "trailing_bytes": png + b"\x00",
               # A corrupt IEND hidden before an intact one: the first IEND counts.
               "bad_iend_then_good": png[:-1] + bytes([png[-1] ^ 1]) + iend,
               "second_iend": png + iend}[damage]
    with pytest.raises(ValueError, match="IEND|CRC|cut"):
        bounded_png(damaged)
    data, meta = bounded_png(png)
    if size == "small":
        assert data == png and meta["scaled"] is False
    else:
        assert len(data) <= MCP_PNG_MAX_BYTES


@pytest.mark.parametrize("kind", [b"a1!x", b"ab_c", b"\xc3\xa9bc"])
def test_bounded_png_refuses_a_chunk_not_named_by_four_letters(kind):
    """Pillow's load() skips a misnamed chunk after the image data; its CRC is right."""
    import zlib

    from renforge.util.images import bounded_png

    png = _real_png()
    body = b"hi"
    chunk = len(body).to_bytes(4, "big") + kind + body + zlib.crc32(kind + body).to_bytes(4, "big")
    damaged = png[:-12] + chunk + png[-12:]
    with pytest.raises(ValueError, match="four ASCII letters"):
        bounded_png(damaged)
    # An ancillary chunk with a proper name still passes.
    named = len(body).to_bytes(4, "big") + b"teXt" + body + zlib.crc32(b"teXt" + body).to_bytes(4, "big")
    data, _meta = bounded_png(png[:-12] + named + png[-12:])
    assert data.endswith(png[-12:])


def test_custom_overlay_hub_and_input_remain_decisions():
    for role in ("button", "input"):
        snapshot = classify(_raw(
            overlay_screens=["region_chart"], say_dismiss="dismiss_hard_pause",
            elements=[_element(screen="region_chart", role=role)],
        ))
        assert snapshot["forward"] == "choose"
        assert len(snapshot["controls"]) == 1
        assert snapshot["chrome"] == []


def test_gameplay_png_is_bounded_and_hashes_returned_bytes():
    import io
    import random
    from PIL import Image
    from renforge.util.images import MCP_PNG_MAX_BYTES

    source = Image.frombytes("RGB", (1600, 900), random.Random(1).randbytes(1600 * 900 * 3))
    output = io.BytesIO()
    source.save(output, format="PNG")
    original = output.getvalue()
    raw, png = apply_screenshot(_raw(screenshot_base64=base64.b64encode(original).decode()))
    assert len(original) > 1024 * 1024
    assert len(png) <= MCP_PNG_MAX_BYTES
    assert raw["frame_hash"] == hashlib.sha256(png).hexdigest()
    assert raw["screenshot"]["original_width"] == 1600
    assert raw["screenshot"]["scaled"]
    assert raw["screenshot"]["width"] < 1600
    assert raw["frame_id"] == hashlib.sha256(original).hexdigest()
    assert raw["frame"]["width"] == raw["screenshot"]["width"]
    assert classify(raw)["frame"] == raw["frame"]


def test_hud_buttons_kept_up_from_earlier_lines_do_not_hold_a_clickable_line():
    hud = [_element(screen="notebook_button", action="Show('Notebook')", text="Notebook")]
    screens = [{"name": "say", "layer": "screens", "modal": False},
               {"name": "notebook_button", "layer": "screens", "modal": False, "kept_up": True}]
    line = classify(_raw(elements=hud, screens=screens))
    assert line["forward"] == "dismiss"
    assert [c["id"] for c in line["controls"]] == ["notebook_button/Show('Notebook')"]  # still usable

    # Screens of this moment, a hard pause, or no line: a choice.
    called = [dict(s, kept_up=False) for s in screens]
    assert classify(_raw(elements=hud, screens=called))["forward"] == "choose"
    assert classify(_raw(elements=hud, screens=screens, say_dismiss="dismiss_hard_pause"))["forward"] == "choose"
    assert classify(_raw(elements=hud, screens=screens, dialogue=None))["forward"] == "choose"


def test_a_kept_up_screen_is_one_name_on_one_layer():
    """An old HUD ``panel`` kept up on overlay does not hide a new ``panel`` on screens."""
    old_hud = _element(screen="panel", action="Show('Map')", text="Map", layer="overlay", ordinal=0)
    story = _element(screen="panel", action="Jump('cellar')", text="Go down", layer="screens", ordinal=1)
    screens = [{"name": "say", "layer": "screens", "modal": False},
               {"name": "panel", "layer": "overlay", "modal": False, "kept_up": True},
               {"name": "panel", "layer": "screens", "modal": False}]
    snapshot = classify(_raw(elements=[old_hud, story], screens=screens))
    assert snapshot["forward"] == "choose"
    # The disclaimer rule: interface buttons on the kept-up panel stay chrome.
    chrome = _element(screen="panel", action="MainMenu", layer="overlay", chrome=True)
    own = _element(screen="panel", action="Quit", layer="screens", chrome=True, ordinal=1)
    menu = classify(_raw(elements=[chrome, own], screens=screens[1:], dialogue=None, say_dismiss=None))
    assert [c["action"] for c in menu["controls"]] == ["Quit"]
    assert [c["action"] for c in menu["chrome"]] == ["MainMenu"]


def test_a_first_pause_with_only_hud_buttons_is_clicked_past():
    # `show text "Title Card"` then `pause`, under a kept-up HUD button.
    hud = [_element(screen="profile_button", action="ShowMenu('profile_card_menu')")]
    screens = [{"name": "profile_button", "layer": "screens", "modal": False, "kept_up": True}]
    card = classify(_raw(elements=hud, screens=screens, dialogue=None, seen=False))
    assert card["forward"] == "dismiss"
    assert [c["screen"] for c in card["controls"]] == ["profile_button"]  # still usable
    # A pause the game already came back to is a hub waiting on those buttons.
    assert classify(_raw(elements=hud, screens=screens, dialogue=None, seen=True))["forward"] == "choose"
    assert classify(_raw(elements=hud, screens=screens, dialogue=None))["forward"] == "choose"


def test_interface_buttons_are_the_choice_when_nothing_else_moves_the_game():
    """A `call screen` disclaimer whose buttons are MainMenu() and Quit()."""
    buttons = [_element(screen="disclaimer", action="MainMenu", chrome=True),
               _element(screen="disclaimer", action="Quit", chrome=True)]
    screens = [{"name": "disclaimer", "layer": "screens", "modal": False}]
    snapshot = classify(_raw(elements=buttons, screens=screens, dialogue=None, say_dismiss=None))
    assert snapshot["forward"] == "choose"
    assert [c["action"] for c in snapshot["controls"]] == ["MainMenu", "Quit"]
    assert snapshot["chrome"] == []
    # Beside a line, or on a kept-up HUD or the game menu, they stay chrome.
    line = classify(_raw(elements=buttons, screens=screens))
    assert line["controls"] == [] and len(line["chrome"]) == 2
    hud = [dict(screens[0], kept_up=True)]
    assert classify(_raw(elements=buttons, screens=hud, dialogue=None, say_dismiss=None))["controls"] == []
    menu = [_element(screen="save", action="Quit", chrome=True)]
    saved = classify(_raw(elements=menu, screens=[{"name": "save", "layer": "screens", "modal": False}],
                          dialogue=None, say_dismiss=None))
    assert saved["controls"] == [] and saved["forward"] == "none"


def test_an_exception_screen_is_reported_as_a_game_error():
    """A game exception showed as an ordinary screen to choose from."""
    error = {"message": "NameError: name 'visitedTower' is not defined", "traceback_file": "traceback.txt"}
    buttons = [_element(screen="_exception", action="Partial", text="Ignore"),
               _element(screen="_exception", action="ErrorQuit", text="Quit")]
    screens = [{"name": "_exception", "layer": "screens", "modal": False}]
    snapshot = classify(_raw(elements=buttons, screens=screens, dialogue=None, say_dismiss=None, game_error=error))
    assert snapshot["game_error"] == error
    assert classify(_raw())["game_error"] is None


def test_a_scrolling_panel_beside_a_line_does_not_hold_it():
    # A livestream chat: a viewport and its scrollbar, re-shown with the line.
    chat = [_element(screen="stream", role="viewport", scroll=True),
            _element(screen="stream", role="bar", text="viewport vertical scroll", scroll=True)]
    screens = [{"name": "say", "layer": "screens", "modal": False},
               {"name": "stream", "layer": "screens", "modal": False}]
    line = classify(_raw(elements=chat, screens=screens))
    assert line["forward"] == "dismiss"
    assert all(c["scroll"] for c in line["controls"])  # still there to scroll
    # A slider bound to a value is input, so it still stops the line.
    slider = [_element(screen="stream", role="bar", text="volume")]
    assert classify(_raw(elements=slider, screens=screens))["forward"] == "choose"


def test_a_bar_that_only_shows_a_value_does_not_hold_a_line():
    """Health bars: ``bar value hp range max_hp`` is not adjustable."""
    snapshot = classify(
        _raw(
            screens=[{"name": "stamina_bars", "layer": "screens", "modal": False}],
            elements=[_element(screen="stamina_bars", role="bar", action=None, operations=[],
                               adjustment={"value": 80, "range": 100, "step": 1, "page": 10})],
        )
    )
    assert snapshot["forward"] == "dismiss"
    assert snapshot["controls"][0]["operations"] == []


def test_a_pause_beside_buttons_that_do_nothing_is_dismissed():
    elements = [_element(screen="tutorial", role="imagebutton", text=None, inert=True,
                         image_name="chest_locked.png", operations=["click"])]
    screens = [{"name": "tutorial", "layer": "screens", "modal": False}]
    snapshot = classify(_raw(dialogue=None, screens=screens, elements=elements))
    assert snapshot["forward"] == "dismiss"
    assert snapshot["controls"][0]["inert"] is True


def test_a_screens_key_bindings_are_reported_with_the_key_to_send():
    """A settings screen continues only on `key "K_SPACE" action Return()`."""
    from renforge.compact import compact_observation

    keys = [{"screen": "intro_prefs", "binding": "K_SPACE", "action": "Return()"}]
    snapshot = classify(_raw(dialogue=None, say_dismiss=None, keys=keys,
                             screens=[{"name": "intro_prefs", "layer": "screens", "modal": True}]))
    assert snapshot["keys"] == keys
    assert compact_observation(snapshot)["keys"] == keys
    assert "keys" not in compact_observation(classify(_raw()))


# --- host tools: live.observe, select_choice, click_element ------------------


def test_observe_passes_its_deadline_to_the_bridge(monkeypatch) -> None:
    from renforge.tools import live

    seen = []

    class _Client:
        def observe(self, *, screenshot=False, deadline=None):
            seen.append(deadline)
            return {"ok": True, "interaction": 1, "stable": True}

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    live.observe("/tmp/renforge-observe-deadline", screenshot=False, deadline=1234.5)
    live.observe("/tmp/renforge-observe-deadline", screenshot=False)
    assert seen == [1234.5, None]


def test_observe_returns_the_classified_snapshot_and_its_png(monkeypatch) -> None:
    from renforge.tools import live

    png = _real_png(64, 32)
    digest = hashlib.sha256(png).hexdigest()
    reply = _raw(session_id="s1", screenshot_base64=base64.b64encode(png).decode("ascii"), sha256=digest,
                 frame={"frame_id": digest, "session_id": "s1", "width": 64, "height": 32,
                        "original_width": 64, "original_height": 32,
                        "logical_width": 1280, "logical_height": 640})

    class _Client:
        def observe(self, **_kwargs):
            return dict(reply)

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    snapshot = live.observe("/tmp/renforge-observe-png")
    assert snapshot["ok"] is True and snapshot["forward"] in {"choose", "dismiss", "wait", "none"}
    assert snapshot["_png"] == png
    assert snapshot["frame_hash"] == digest
    # The frame is a complete click_at descriptor: session, source and delivered sizes.
    assert snapshot["frame"]["session_id"] == "s1" and snapshot["frame"]["frame_id"] == digest
    assert (snapshot["frame"]["width"], snapshot["frame"]["original_width"]) == (64, 64)


def test_observe_without_a_running_game_names_the_launch_tool(tmp_path) -> None:
    from renforge.tools import live

    (tmp_path / "game").mkdir()
    reply = live.observe(str(tmp_path))
    assert reply["ok"] is False and reply["code"] == "NO_RUNNING_GAME"
    assert "renforge_launch" in reply["error"]


def test_observe_while_the_game_starts_says_so(tmp_path) -> None:
    from renforge.bridge.control import write_starting_bridge_info
    from renforge.tools import live

    (tmp_path / "game").mkdir()
    write_starting_bridge_info(tmp_path, session_id="a" * 32, token="b" * 64)
    reply = live.observe(str(tmp_path))
    assert reply["ok"] is False and reply["code"] == "GAME_STARTING"
    assert "renforge_launch_status" in reply["error"]


@pytest.mark.parametrize("encoded", ["not base64!", base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")])
def test_observe_reports_a_screenshot_that_does_not_decode(monkeypatch, encoded) -> None:
    from renforge.tools import live

    class _Client:
        def observe(self, **_kwargs):
            return _raw(screenshot_base64=encoded)

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    reply = live.observe("/tmp/renforge-observe-bad-png")
    assert reply["ok"] is False and reply["error"].startswith("invalid screenshot")


def test_observe_reports_a_requested_screenshot_the_bridge_could_not_capture(monkeypatch) -> None:
    """The bridge leaves the PNG out when the capture fails; only an unasked-for one may be absent."""
    from renforge.tools import live

    class _Client:
        def observe(self, **_kwargs):
            return _raw(frame_hash=None)

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    reply = live.observe("/tmp/renforge-observe-no-png")
    assert reply["ok"] is False and reply["error"].startswith("screenshot capture failed")
    snapshot = live.observe("/tmp/renforge-observe-no-png", screenshot=False)
    assert snapshot["ok"] is True and "_png" not in snapshot


def test_select_choice_sends_only_the_guards_given_and_classifies_a_refusal(monkeypatch) -> None:
    from renforge.tools import live

    sent = []

    class _Client:
        def select_choice(self, **kwargs):
            sent.append(kwargs)
            return {"ok": False, "error": "stale", "observation": _raw(interaction=5)}

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    reply = live.select_choice("/tmp/renforge-choice", text="Go", observation_id="o1")
    assert sent == [{"text": "Go", "index": None, "observation_id": "o1"}]
    assert reply["error"] == "stale"
    observation = reply["observation"]
    assert observation["interaction"] == 5 and "elements" not in observation and "controls" in observation
    live.select_choice("/tmp/renforge-choice", index=1, interaction=4, session_id="s")
    assert sent[1] == {"text": None, "index": 1, "interaction": 4, "session_id": "s"}


def test_click_element_classifies_the_observation_a_refusal_carries(monkeypatch) -> None:
    from renforge.tools import live

    class _Client:
        def click_element(self, **_kwargs):
            return {"ok": False, "error": "unstable", "observation": _raw(stable=False, unstable_reason="pause")}

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    reply = live.click_element("/tmp/renforge-click", id="say/go")
    assert reply["error"] == "unstable"
    assert reply["observation"]["unstable_reason"] == "pause"
    assert "elements" not in reply["observation"]


class _FakeBridge:
    """A bridge client for host-side play tests, without a game.

    ``observe`` returns what *observe* gives (or raises what it raises); the
    default is to fail the test, for flows that never observe. ``poll_events``
    returns no events unless *poll* answers for a cursor. ``send_act`` records
    each payload in ``acts`` and answers with *act(payload)*.
    """

    def __init__(self, token, *, observe=None, poll=None, act=None):
        self.config = SimpleNamespace(host="127.0.0.1", port=1, token=token)
        self._observe = observe
        self._poll = poll
        self._act = act
        self.acts = []

    def send_act(self, payload, **_kwargs):
        self.acts.append(payload)
        return self._act(payload)

    def observe(self, **_kwargs):
        if self._observe is None:
            raise AssertionError("this flow must not observe")
        return self._observe()

    def poll_events(self, cursor, **_kwargs):
        if self._poll is not None:
            return self._poll(cursor)
        return {"ok": True, "events": [], "cursor": cursor}


def _raise(error):
    raise error


def test_unstable_snapshot_is_not_an_act_token():
    snapshot = classify(
        _raw(
            stable=False,
            unstable_reason="transition",
            elements=[_element(screen="choice", widget_id="go", menu_index=0)],
            screens=[{"name": "choice", "layer": "screens", "modal": True}],
        )
    )

    assert snapshot["stable"] is False
    assert snapshot["unstable_reason"] == "transition"
    assert guard_act(snapshot, snapshot["interaction"], snapshot["controls"][0]["id"]) == "unstable"
    assert guard_dismiss(snapshot, snapshot["interaction"]) == "unstable"


def test_stale_covered_and_missing_act_guards():
    snapshot = classify(
        _raw(
            elements=[
                _element(screen="map", widget_id="door", covered=True, clickable=False),
            ],
            screens=[{"name": "map", "layer": "master", "modal": True}],
        )
    )

    assert guard_act(snapshot, 3, "map/door") == "stale"
    assert guard_act(snapshot, 4, "map/missing") == "missing"
    assert guard_act(snapshot, 4, "map/door") == "covered"


@pytest.mark.parametrize("phase,stop", [("ended", "end"), ("main_menu", "main_menu")])
def test_progression_stops_at_engine_menu_even_without_controls(phase, stop):
    raw = _raw(interaction=1, say_dismiss="dismiss")
    raw["lifecycle"] = {"phase": phase, "ending": {"reason": "script_return"} if phase == "ended" else None}
    assert progression_boundary(classify(raw)) == stop


@pytest.mark.parametrize("ready,keep_frame", [(True, True), (False, False), (False, True)])
def test_progression_requires_settled_current_frame_to_report_end(monkeypatch, ready, keep_frame):
    from renforge.tools import live

    ending = {"id": 1, "reason": "script_return", "statement": {"file": "game/story.rpy", "line": 42}}
    final = classify(_raw(lifecycle={"phase": "ended", "ending": ending}))

    monkeypatch.setattr(live, "run_native_skip", lambda *args, **kwargs: {
        "ok": True, "stop": "end", "observation": final, "steps": 1})
    monkeypatch.setattr(live, "settle", lambda *args, **kwargs:
                        (final, "ready", None) if ready else
                        (final if keep_frame else None, "timeout", "no frame"))
    result = live._advance_with_client("/tmp/ending-frame", _FakeBridge("ending-test"), max_steps=10, timeout=2,
                                       screenshot=False)
    assert result["stop"] == ("end" if ready else "timeout")
    assert result["ending"] == (ending if ready else None)
    if not ready and not keep_frame:
        assert result["observation"] is None
        assert result["last_observation"] == final


@pytest.mark.parametrize('initial_stop,unclassified,expected', [
    ('none', False, 'choose'), ('none', True, 'unsupported'), ('max_steps', False, 'max_steps')])
def test_progression_reports_settled_boundary_without_replacing_budget_stop(monkeypatch, initial_stop, unclassified, expected):
    from renforge.tools import live

    final = classify(_raw(interaction=2, elements=[_element(screen='branch_picker', text='Next')],
                          omitted={'unclassified': unclassified}))

    monkeypatch.setattr(live, 'run_native_skip', lambda *args, **kwargs: {
        'ok': True, 'stop': initial_stop, 'observation': classify(_raw()), 'steps': 0})
    monkeypatch.setattr(live, 'settle', lambda *args, **kwargs: (final, 'ready', None))
    result = live._advance_with_client('/tmp/settled-boundary', _FakeBridge('settled-boundary'), max_steps=10,
                                       timeout=2, screenshot=False)
    assert result['stop'] == expected
    assert result['observation'] == final
    assert result['steps'] == 0


def test_crossed_transcript_keeps_labels_queued_before_the_first_frame():
    events = [
        {"seq": 0, "type": "label", "label": "_start"},
        {"seq": 1, "type": "label", "label": "tick_clock"},
        {"seq": 2, "type": "label", "label": "chapter1_scene_a"},
        {"seq": 3, "type": "say", "who": "Guide", "what": "{b}Line one.{/b}"},
        {"seq": 4, "type": "business", "name": "ignored"},
        {"seq": 6, "type": "label", "label": "chapter1_scene_b"},
        {"seq": 7, "type": "say", "who": None, "what": "A stranger appears beside you."},
    ]
    frames = [
        {
            "event_seq": 5,
            "label": "chapter1_scene_a",
            "dialogue": {"who": "Guide", "what": "{b}Line one.{/b}"},
        },
        {
            "event_seq": 8,
            "label": "chapter1_scene_b",
            "dialogue": {"who": None, "what": "A stranger appears beside you."},
        },
    ]

    assert crossed_transcript(events, frames) == [
        {"type": "label", "label": "tick_clock"},
        {"type": "label", "label": "chapter1_scene_a"},
        {"type": "say", "who": "Guide", "what": "Line one."},
        {"type": "label", "label": "chapter1_scene_b"},
        {"type": "say", "who": None, "what": "A stranger appears beside you."},
    ]


def test_crossed_transcript_strips_tags_once():
    """Frames and progression-updated events are already plain; raw say events still carry tags."""
    frames = [{"label": "start", "event_seq": 3, "say_id": 2, "plain_text": True,
               "dialogue": {"who": "GUIDE", "what": "Press {b} now"}}]
    events = [
        {"seq": 1, "type": "say", "who": "{b}GUIDE{/b}", "what": "Use {{i}} here", "say_id": 1},
        {"seq": 2, "type": "say", "who": "GUIDE", "what": "Press {b} now", "say_id": 2, "plain_text": True},
        {"seq": 4, "type": "say", "who": None, "what": "Then {u}.", "say_id": 3, "plain_text": True},
    ]
    assert [(note.get("who"), note.get("what")) for note in crossed_transcript(events, frames)
            if note["type"] == "say"] == [
        ("GUIDE", "Use {i} here"), ("GUIDE", "Press {b} now"), (None, "Then {u}.")]


def test_crossed_transcript_records_a_line_the_callback_missed():
    frames = [
        {"event_seq": 4, "label": "start", "dialogue": {"who": None, "what": "One{p}Two"}},
        {"event_seq": 5, "label": "start", "dialogue": {"who": "Wisp", "what": "The tide is out."}},
    ]

    assert crossed_transcript([], frames) == [
        {"type": "label", "label": "start"},
        {"type": "say", "who": None, "what": "One\nTwo"},
        {"type": "say", "who": "Wisp", "what": "The tide is out."},
    ]


def test_advance_until_returns_lines_queued_before_its_first_look(monkeypatch):
    from renforge.tools import live

    frames = [
        _raw(
            interaction=1,
            label="chapter1_scene_a",
            dialogue={"who": "Guide", "what": "Line one."},
            event_seq=5,
            say_dismiss="dismiss",
        ),
        _raw(
            interaction=2,
            label="chapter1_scene_b",
            dialogue=None,
            event_seq=8,
            say_dismiss=None,
            screens=[{"name": "minigame", "layer": "master", "modal": True}],
            elements=[_element(screen="minigame", text="Skip")],
        ),
    ]
    index = {"i": 0}

    class Client:
        def __init__(self):
            self.config = type("Cfg", (), {"host": "127.0.0.1", "port": 9, "token": "tok"})()

        def observe(self, screenshot=False, deadline=None):
            return frames[min(index["i"], len(frames) - 1)]

        def progression(self, action, operation_id, **_kwargs):
            # The bridge skips past the line in one operation.
            if action == "start":
                index["i"] += 1
                return {"ok": True, "progression": {"id": operation_id, "active": False,
                                                    "stop": "choose", "steps": 1}}
            return {"ok": True, "progression": {"id": operation_id, "steps": 1}}

        def poll_events(self, since=0, deadline=None):
            events = [
                {"seq": 1, "type": "label", "label": "hub"},
                {"seq": 3, "type": "label", "label": "tick_clock"},
                {"seq": 4, "type": "label", "label": "chapter1_scene_a"},
                {"seq": 6, "type": "label", "label": "chapter1_scene_b"},
            ]
            return {"events": [event for event in events if event["seq"] > since], "cursor": 8}

    client = Client()
    monkeypatch.setattr(live, "_client", lambda _path: client)
    session = ("127.0.0.1", 9, "tok")
    monkeypatch.setitem(live._crossed_after, (live._key("/tmp/renforge-crossed"), session), 2)

    result = live._advance_until("/tmp/renforge-crossed", max_steps=5, timeout=2, screenshot=False)

    assert result["stop"] == "choose"
    assert result["steps"] == 1
    assert result["crossed"] == [
        {"type": "label", "label": "tick_clock"},
        {"type": "label", "label": "chapter1_scene_a"},
        {"type": "say", "who": "Guide", "what": "Line one."},
        {"type": "label", "label": "chapter1_scene_b"},
    ]
    assert live._crossed_after[(live._key("/tmp/renforge-crossed"), session)] == 8

    again = live._advance_until("/tmp/renforge-crossed", max_steps=1, timeout=2, screenshot=False)
    assert again["crossed"] == []


def test_advance_until_rejects_bad_budgets():
    from renforge.tools import live

    for budget in ({"max_steps": 0}, {"max_steps": True}, {"timeout": 0.0}, {"timeout": float("nan")}):
        result = live._advance_until("/tmp/renforge-bad-budget", **budget)
        assert result["ok"] is False
        assert result["stop"] == "invalid_arguments"


def test_event_occurrences_preserve_repeated_lines_and_deduplicate_frames():
    events = [
        {"seq": 1, "type": "say", "say_id": 1, "who": "A", "what": "Yes."},
        {"seq": 2, "type": "say", "say_id": 2, "who": "A", "what": "Yes."},
        {"seq": 3, "type": "say", "say_id": 3, "who": "B", "what": "Yes."},
    ]
    frames = [{"event_seq": 2, "say_id": 2, "dialogue": {"who": "A", "what": "Yes."}}]
    assert crossed_transcript(events, frames) == [
        {"type": "say", "who": "A", "what": "Yes."},
        {"type": "say", "who": "A", "what": "Yes."},
        {"type": "say", "who": "B", "what": "Yes."},
    ]


def test_identity_guards_include_session_and_rebuilt_controls():
    snapshot = classify(_raw(session_id="launch-a", observation_id="revision-a",
                             elements=[_element(widget_id="go")]))
    assert guard_act(snapshot, 4, "say/go", session_id="launch-a", observation_id="revision-a") is None
    assert guard_act(snapshot, 4, "say/go", session_id="launch-b") == "stale"
    assert guard_act(snapshot, 4, "say/go", observation_id="revision-b") == "stale"


def test_a_click_only_control_refuses_text_or_a_value_instead_of_clicking():
    snapshot = classify(_raw(elements=[_element(widget_id="go")]))
    assert guard_act(snapshot, 4, "say/go") is None
    for extra in ({"text": ""}, {"text": "Jun"}, {"value": 1}, {"x": 3}, {"y": 0}):
        assert guard_act(snapshot, 4, "say/go", **extra) == "unsupported", extra


def test_act_reports_followup_failure_without_retrying_successful_input(monkeypatch):
    from renforge.tools import live
    from renforge.bridge.client import BridgeError

    client = _FakeBridge("followup", observe=lambda: _raise(BridgeError("disconnected")),
                         act=lambda _payload: {"ok": True, "operation": "click"})
    monkeypatch.setattr(live, "_client", lambda path: client)
    result = live._act("/tmp/action-flow", 4, "say/go", timeout=1)
    assert result["ok"] is True
    assert result["action_outcome"] == "succeeded"
    assert result["observation_status"] == "transport_error"
    assert result["observation"] is None
    assert len(client.acts) == 1


def test_act_forwards_its_guard_then_progresses(monkeypatch):
    from renforge.tools import live

    client = _FakeBridge("act-progress", act=lambda _payload: {"ok": True})
    monkeypatch.setattr(live, "_client", lambda path: client)
    calls = []

    def progress(project, active_client, **kwargs):
        calls.append((active_client, kwargs))
        return {"ok": True, "stop": "choose", "steps": 2,
                "observation": classify(_raw()), "observation_status": "ready", "crossed": []}

    monkeypatch.setattr(live, "_advance_with_client", progress)
    result = live._act("/tmp/action-flow", 4, "say/go", screenshot=False, session_id="a", observation_id="old")
    assert client.acts == [{"interaction": 4, "id": "say/go", "session_id": "a", "observation_id": "old"}]
    assert result["observation_status"] == "ready"
    assert result["progress"]["stop"] == "choose"
    assert result["progress"]["steps"] == 2
    assert calls[0][0] is client and calls[0][1]["screenshot"] is False


@pytest.mark.parametrize("submit", [False, True])
def test_act_keeps_submit_for_a_string_input(monkeypatch, submit):
    """``input_value="Jun"`` becomes text on the bridge; ``submit=False`` must reach it to edit without Enter."""
    from renforge.tools import live

    client = _FakeBridge("act-submit", act=lambda _payload: {"ok": False, "error": "stale"})
    monkeypatch.setattr(live, "_client", lambda path: client)
    live._act("/tmp/action-flow", control_id="form/name", observation_id="o1", input_value="Jun", submit=submit)
    assert client.acts == [{"id": "form/name", "observation_id": "o1", "input": "Jun", "submit": submit}]
    # A number never becomes text: no submit rides with it.
    live._act("/tmp/action-flow", control_id="form/volume", observation_id="o1", input_value=3, submit=submit)
    assert "submit" not in client.acts[-1]


def test_rendered_frame_replaces_raw_callback_text_for_the_same_occurrence():
    events = [{"seq": 1, "type": "say", "say_id": 1, "who": None, "what": "Hello [name]."}]
    frames = [{"event_seq": 1, "say_id": 1, "dialogue": {"who": None, "what": "Hello Jun."}}]
    assert crossed_transcript(events, frames) == [{"type": "say", "who": None, "what": "Hello Jun."}]


def test_lost_action_reply_is_explicitly_uncertain(monkeypatch):
    from renforge.tools import live
    from renforge.bridge.client import BridgeProtocolError
    from renforge.util.frames import FRAME_TIMEOUT

    class Client:
        def send_act(self, payload, **kwargs):
            raise BridgeProtocolError("timed out waiting for a frame", code=FRAME_TIMEOUT)

    monkeypatch.setattr(live, "_client", lambda path: Client())
    result = live._act("/tmp/lost-action", 4, "say/go")
    assert result["action_outcome"] == "unknown"
    assert result["retry_safe"] is False
    assert result["observation_status"] == "timeout"


@pytest.mark.parametrize("error", ["stale", "unstable"])
def test_a_refused_action_reports_its_current_observation_as_ready(monkeypatch, error):
    """A stale action, or a key pressed during a splash-screen pause, is refused at once."""
    from renforge.tools import live

    if error == "stale":
        raw, step = _raw(interaction=5), {"control_id": "say/go"}
    else:
        raw, step = _raw(stable=False, unstable_reason="pause", dialogue=None), {"key": "escape"}

    class Client:
        def send_act(self, payload, **kwargs):
            return {"ok": False, "error": error, "observation": raw}

    monkeypatch.setattr(live, "_client", lambda path: Client())
    result = live._act("/tmp/refused-action", 4, screenshot=False, **step)
    assert result["action_outcome"] == "refused"
    assert result["observation_status"] == "ready"
    if error == "stale":
        assert result["observation"]["interaction"] == 5
        assert "controls" in result["observation"]
    else:
        assert result["observation"]["unstable_reason"] == "pause"
        assert "observe again" in result["hint"]


def test_settle_rejects_departing_stable_frame(monkeypatch):
    from renforge.progression import settle
    frames = iter([
        _raw(interaction=1, observation_id="old"),
        _raw(interaction=1, observation_id="old", stable=False),
        _raw(interaction=2, observation_id="new"),
        _raw(interaction=2, observation_id="new"),
    ])
    import time
    result, status, error = settle(lambda shot: next(frames), time.monotonic() + 1, screenshot=False)
    assert status == "ready" and error is None
    assert result["interaction"] == 2


def test_settle_with_less_than_one_poll_left_still_sees_the_second_frame(monkeypatch):
    """With under POLL_SECONDS left after the first stable frame, settle looks again instead of sleeping out the budget."""
    from renforge.progression import POLL_SECONDS, settle
    # A fake clock that only a sleep moves: a descheduled runner cannot run
    # out the budget, and sleeping it out still ends in timeout.
    clock = _progression_clock(monkeypatch)
    calls = []

    def fetch(shot):
        calls.append(shot)
        return _raw(interaction=7, observation_id="same")

    result, status, error = settle(fetch, clock["now"] + POLL_SECONDS / 2, screenshot=False)
    assert status == "ready" and error is None
    assert result["interaction"] == 7
    assert len(calls) == 2


def test_settle_accepts_a_screen_that_keeps_changing_within_one_interaction():
    """A music room: a timer rebuilds its buttons every frame."""
    from renforge.progression import settle
    import itertools
    import time
    counter = itertools.count()
    result, status, error = settle(
        lambda shot: _raw(interaction=3, observation_id="frame-%d" % next(counter)),
        time.monotonic() + 2, screenshot=True)
    assert status == "ready" and error is None
    assert result["interaction"] == 3
    # Unstable frames do not count toward the run.
    flicker = itertools.count()
    result, status, _error = settle(
        lambda shot: _raw(interaction=3, observation_id="f%d" % next(flicker), stable=False),
        time.monotonic() + 0.3, screenshot=False)
    assert status == "timeout" and result is None
    # Inside a pause when the budget ends: the pause is the current state.
    result, status, _error = settle(
        lambda shot: _raw(interaction=4, stable=False, unstable_reason="pause"),
        time.monotonic() + 0.2, screenshot=True)
    assert status == "ready" and result["unstable_reason"] == "pause"


def test_settle_starts_a_new_run_when_the_screenshot_shows_a_new_interaction(monkeypatch):
    """The old interaction's run of reads must not count for the next one."""
    from renforge import progression
    import time
    monkeypatch.setattr(progression, "POLL_SECONDS", 0.001)
    reads = []

    def fetch(shot):
        # Four changing reads of interaction 1, then interaction 2 changing on every read.
        n = len(reads)
        reads.append(n)
        return _raw(interaction=1 if n < 4 else 2, observation_id="r%d" % n)

    result, status, _error = progression.settle(fetch, time.monotonic() + 2, screenshot=True)
    assert status == "ready" and result["interaction"] == 2
    # A fresh interaction that never repeats needs a full run of plain reads plus the screenshot.
    second = len(reads) - 4
    assert second >= progression.SETTLE_SAME_INTERACTION + 1, second


def _progression_clock(monkeypatch):
    """Give progression (only) a fake clock: each sleep moves it, so a slow runner changes nothing."""
    from renforge import progression

    clock = {"now": 1000.0}

    def sleep(seconds):
        clock["now"] += max(seconds, 0.001)

    monkeypatch.setattr(progression, "time", SimpleNamespace(monotonic=lambda: clock["now"], sleep=sleep,
                                                             time=lambda: 9000.0 + clock["now"]))
    return clock


def test_a_pause_that_outlasts_any_short_pause_is_clicked_past_once(monkeypatch):
    """A {w=1.0}{nw} line still pausing after a short pause is clicked past, not waited out."""
    from renforge import progression
    clock = _progression_clock(monkeypatch)
    monkeypatch.setattr(progression, "STUCK_PAUSE_SECONDS", 0.05)
    stuck = _raw(interaction=7, stable=False, unstable_reason="pause", say_dismiss="dismiss",
                 session_id="s1", observation_id="o1")
    verdicts = []

    def nudge(interaction):
        # The bridge's own verdict on the fresh frame, as dismiss_if computes it.
        snapshot = classify(stuck)
        verdicts.append(guard_dismiss(snapshot, interaction, session_id="s1", observation_id="o1",
                                      allow_pause=True))
        return {"ok": verdicts[-1] is None, "error": verdicts[-1]}

    class Client:
        def progression(self, *args, **kwargs):
            raise AssertionError("progression must not start from an unstable frame")

    progression.run_native_skip(Client(), lambda shot: stuck, max_steps=5,
                                deadline=clock["now"] + 0.3, total_deadline=clock["now"] + 0.4,
                                nudge=nudge)
    assert verdicts == [None]
    # Without a way to click (no nudge), it only waits.
    waited = progression.run_native_skip(Client(), lambda shot: stuck, max_steps=5,
                                         deadline=clock["now"] + 0.1, total_deadline=clock["now"] + 0.2)
    assert waited["ok"] is True and waited["stop"] == "timeout"
    assert verdicts == [None]


def test_the_stuck_pause_timer_starts_when_the_pause_appears(monkeypatch):
    """A long transition before a short pause must not make that pause look stuck."""
    from renforge import progression

    # A fake clock: each read costs 10 ms and a sleep advances it, so no
    # wall-clock stall on a busy runner can change what the loop sees.
    clock = {"now": 1000.0}

    def sleep(seconds):
        clock["now"] += max(seconds, 0.001)

    # Replace only progression's own ``time`` name: patching attributes of the
    # shared time module would also stall threads other tests leaked.
    monkeypatch.setattr(progression, "time", SimpleNamespace(monotonic=lambda: clock["now"], sleep=sleep))
    monkeypatch.setattr(progression, "STUCK_PAUSE_SECONDS", 1.5)
    transition = _raw(interaction=7, stable=False, unstable_reason="transition",
                      session_id="s1", observation_id="t1")
    pause = _raw(interaction=8, stable=False, unstable_reason="pause", say_dismiss="dismiss",
                 session_id="s1", observation_id="p1")
    other_pause = _raw(interaction=9, stable=False, unstable_reason="pause", say_dismiss="dismiss",
                       session_id="s1", observation_id="p2")
    start = clock["now"]
    nudged_at = []

    def fetch(_shot):
        clock["now"] += 0.01
        elapsed = clock["now"] - start
        if elapsed < 2.0:
            return transition          # longer than STUCK_PAUSE_SECONDS
        if elapsed < 3.0:
            return pause               # a fresh pause, shorter than it
        return other_pause             # a new interaction: its own timer

    class Client:
        def progression(self, *args, **kwargs):
            raise AssertionError("progression must not start from an unstable frame")

    def nudge(interaction):
        nudged_at.append((interaction, clock["now"] - start))
        return {"ok": True}

    progression.run_native_skip(Client(), fetch, max_steps=5, deadline=start + 6.0,
                                total_deadline=start + 7.0, nudge=nudge)
    # Only the last pause stayed a pause past the limit, measured from when it appeared.
    assert len(nudged_at) == 1, nudged_at
    interaction, when = nudged_at[0]
    assert interaction == 9
    assert 3.0 + 1.5 <= when < 3.0 + 1.5 + 0.1, when


@pytest.mark.parametrize("first,expected", [
    ({"ok": False, "error": "stale", "interaction": 7}, 2),
    ({"ok": False, "error": "unstable", "interaction": 7}, 2),
    # A lost reply may have clicked: never a second dismiss.
    ({"ok": False, "status": "transport_error", "error": "connection reset"}, 1),
    ({"ok": True, "interaction": 7}, 1),
])
def test_a_stuck_pause_nudge_is_retried_only_after_a_definite_refusal(monkeypatch, first, expected):
    from renforge import progression

    clock = _progression_clock(monkeypatch)
    monkeypatch.setattr(progression, "STUCK_PAUSE_SECONDS", 1.0)
    stuck = _raw(interaction=7, stable=False, unstable_reason="pause", say_dismiss="dismiss",
                 session_id="s1", observation_id="o1")
    replies = iter([first, {"ok": True, "interaction": 7}])
    nudges = []

    def nudge(interaction):
        nudges.append(interaction)
        return next(replies)

    class Client:
        def progression(self, *args, **kwargs):
            raise AssertionError("progression must not start from an unstable frame")

    start = clock["now"]
    progression.run_native_skip(Client(), lambda _shot: stuck, max_steps=5, deadline=start + 3.0,
                                total_deadline=start + 4.0, nudge=nudge)
    assert nudges == [7] * expected


def test_a_stuck_pause_nudge_refused_on_every_read_stops_after_a_few_tries(monkeypatch):
    """A pause frame whose id changes on every read is refused stale each time; the nudge gives up."""
    from renforge import progression

    clock = _progression_clock(monkeypatch)
    monkeypatch.setattr(progression, "STUCK_PAUSE_SECONDS", 1.0)
    stuck = _raw(interaction=7, stable=False, unstable_reason="pause", say_dismiss="dismiss",
                 session_id="s1", observation_id="o1")
    nudges = []

    def nudge(interaction):
        nudges.append(interaction)
        return {"ok": False, "error": "stale", "interaction": interaction}

    class Client:
        def progression(self, *args, **kwargs):
            raise AssertionError("progression must not start from an unstable frame")

    start = clock["now"]
    result = progression.run_native_skip(Client(), lambda _shot: stuck, max_steps=5, deadline=start + 10.0,
                                         total_deadline=start + 11.0, nudge=nudge)
    assert len(nudges) == 3, len(nudges)
    assert result["stop"] == "timeout"


@pytest.mark.parametrize("record,expected", [
    ({"id": "op", "active": False, "stop": "error", "steps": 3, "error": "RuntimeError: walk failed"},
     {"ok": False, "stop": "error", "steps": 3, "error": "RuntimeError: walk failed"}),
    # The host's own budget stop stays a timeout when the bridge reports no fault.
    ({"id": "op", "active": False, "stop": "timeout", "steps": 3}, {"ok": True, "stop": "timeout", "steps": 3}),
    # The run reached its own end before the stop arrived: that end, not timeout.
    ({"id": "op", "active": False, "stop": "max_steps", "steps": 5}, {"ok": True, "stop": "max_steps", "steps": 5}),
    ({"id": "op", "active": False, "stop": "loop", "steps": 4}, {"ok": True, "stop": "loop", "steps": 4}),
])
def test_cleanup_reports_a_bridge_fault_the_last_poll_missed(monkeypatch, record, expected):
    """The last status poll saw the operation running; the bridge faulted before the stop arrived."""
    from renforge import progression

    clock = _progression_clock(monkeypatch)
    stable = _raw(interaction=7, session_id="s1", observation_id="o1", say_dismiss="dismiss")

    class Client:
        def progression(self, action, operation_id, **_kwargs):
            if action == "stop":
                return {"ok": True, "progression": dict(record, id=operation_id)}
            return {"ok": True, "progression": {"id": operation_id, "active": True, "stop": None, "steps": 1}}

    start = clock["now"]
    result = progression.run_native_skip(Client(), lambda _shot: stable, max_steps=5, deadline=start + 1.0,
                                         total_deadline=start + 2.0)
    assert {key: result.get(key) for key in expected} == expected
    assert result["cleanup"] == "complete"


@pytest.mark.parametrize('exit_code,expected', [(None, 'transport_error'), (0, 'exited'), (1, 'crash')])
def test_process_failure_preserves_last_observation_without_confirming_an_end(monkeypatch, exit_code, expected):
    from renforge.tools import live
    from renforge.bridge.client import BridgeError
    from renforge.progression import failure_status
    last = classify(_raw(lifecycle={'phase': 'playing', 'ending': None}))
    process = SimpleNamespace(poll=lambda: exit_code)

    client = _FakeBridge('process-test', observe=lambda: _raise(BridgeError('disconnected')))
    monkeypatch.setitem(live._SESSIONS, live._key('/tmp/process-ending'), SimpleNamespace(client=client, process=process))
    monkeypatch.setattr(live, 'run_native_skip', lambda *args, **kwargs: {
        'ok': False, 'stop': 'transport_error', 'steps': 1, 'observation': last})
    result = live._advance_with_client('/tmp/process-ending', client, max_steps=10, timeout=1, screenshot=False)
    assert failure_status(BridgeError('disconnected'), process) == expected
    assert result['observation_status'] == expected
    assert result['stop'] == expected
    assert result['ending'] is None
    assert result['last_observation'] == last
    if exit_code is not None:
        assert result['process']['exit_code'] == exit_code


def test_a_poll_that_fails_once_does_not_truncate_the_transcript(monkeypatch):
    """A busy main thread timed out one poll; the next resumed from the cursor."""
    from renforge.tools import live
    from renforge.bridge.client import BridgeError
    polls = []

    def poll(cursor):
        polls.append(cursor)
        if len(polls) == 1:
            raise BridgeError('timed out waiting for a frame')
        return {'ok': True, 'events': [], 'cursor': cursor + 1}

    client = _FakeBridge('poll-test', observe=lambda: _raw(interaction=3, observation_id='same'), poll=poll)
    monkeypatch.setitem(live._SESSIONS, live._key('/tmp/poll-retry'), SimpleNamespace(client=client, process=None))

    def skip(_client, _fetch, *, between, **_kwargs):
        between()
        between()
        return {'ok': True, 'stop': 'choose', 'steps': 2, 'observation': None}

    monkeypatch.setattr(live, 'run_native_skip', skip)
    result = live._advance_with_client('/tmp/poll-retry', client, max_steps=10, timeout=2, screenshot=False)
    assert result['crossed_truncated'] is False
    assert polls[1] == polls[0]  # the retry asked from the same cursor


def test_observation_id_alone_guards_act():
    from renforge.interaction import validate_act_payload

    snapshot = classify(_raw(observation_id="obs-1", session_id="s-1",
                             elements=[_element(screen="hub", text="Go", action="Jump('x')")]))
    control = snapshot["controls"][0]["id"]

    assert validate_act_payload({"id": control, "observation_id": "obs-1"}) is None
    assert validate_act_payload({"id": control}) == "stale"
    assert guard_act(snapshot, None, control, observation_id="obs-1") is None
    assert guard_act(snapshot, None, control, observation_id="obs-0") == "stale"
    assert guard_act(snapshot, None, control) == "stale"
    # The legacy interaction guard still works on its own.
    assert guard_act(snapshot, 4, control) is None
    assert guard_act(snapshot, 3, control, observation_id="obs-1") == "stale"


def test_seen_marks_repeated_statements_and_lines():
    assert classify(_raw(seen=True))["seen"] is True
    assert classify(_raw(seen=False))["seen"] is False
    assert classify(_raw())["seen"] is None

    events = [
        {"seq": 1, "type": "say", "who": "Elder", "what": "Attack?", "say_id": 1, "seen": False},
        {"seq": 2, "type": "say", "who": "Elder", "what": "You fell.", "say_id": 2, "seen": False},
        {"seq": 3, "type": "say", "who": "Elder", "what": "Attack?", "say_id": 3, "seen": True},
    ]
    assert crossed_transcript(events, []) == [
        {"type": "say", "who": "Elder", "what": "Attack?"},
        {"type": "say", "who": "Elder", "what": "You fell."},
        {"type": "say", "who": "Elder", "what": "Attack?", "seen": True},
    ]


def test_a_repeated_line_recovered_from_a_frame_keeps_its_repeat_marker():
    """The line's say event left the buffer: the stable frame that showed it still says it was seen."""
    frame = {"event_seq": 3, "say_id": 3, "dialogue": {"who": "Elder", "what": "Attack?"}, "seen": True}
    assert crossed_transcript([], [frame]) == [{"type": "say", "who": "Elder", "what": "Attack?", "seen": True}]
    # A frame with no repeat status keeps the event's marker.
    event = {"seq": 3, "type": "say", "who": "Elder", "what": "Attack?", "say_id": 3, "seen": True}
    assert crossed_transcript([event], [dict(frame, seen=None)]) == [
        {"type": "say", "who": "Elder", "what": "Attack?", "seen": True}]
    # A first reading stays unmarked either way.
    assert crossed_transcript([dict(event, seen=False)], [dict(frame, seen=False)]) == [
        {"type": "say", "who": "Elder", "what": "Attack?"}]


def test_the_dismiss_guard_agrees_with_classify_about_kept_up_hud_buttons():
    """The bridge's dismiss_if spun on a kept-up HUD: classify said dismiss, the guard refused."""
    hud = [_element(screen="notebook_button", action="Show('Notebook')", text="Notebook")]
    screens = [{"name": "say", "layer": "screens", "modal": False},
               {"name": "notebook_button", "layer": "screens", "modal": False, "kept_up": True}]
    frames = [_raw(interaction=1, elements=hud, screens=screens),
              _raw(interaction=2, say_dismiss=None, elements=[_element(screen="choice", menu_index=0, text="Go")],
                   screens=[{"name": "choice", "layer": "screens", "modal": True}])]
    line = classify(frames[0])
    assert line["forward"] == "dismiss"
    assert guard_dismiss(line, 1) is None
    # The same HUD shown with this moment still stops the line.
    called = classify(_raw(elements=hud, screens=[dict(s, kept_up=False) for s in screens]))
    assert guard_dismiss(called, 4) == "not_dismiss"
    # The menu after the line is a decision, which the guard never dismisses.
    menu = classify(frames[1])
    assert menu["forward"] == "choose"
    assert guard_dismiss(menu, 2) == "not_dismiss"


def test_dismiss_on_a_pending_pause_needs_the_explicit_pause_opt_in():
    """Only the stuck-pause nudge may click a frame that is still a pause."""
    pause = classify(_raw(interaction=7, stable=False, unstable_reason="pause",
                          session_id="s1", observation_id="o1"))
    assert guard_dismiss(pause, 7) == "unstable"
    assert guard_dismiss(pause, 7, allow_pause=True) is None
    assert guard_dismiss(pause, None, observation_id="o1", allow_pause=True) is None
    # The opt-in skips only the stability check.
    assert guard_dismiss(pause, 7, session_id="other", allow_pause=True) == "stale"
    assert guard_dismiss(pause, 7, observation_id="other", allow_pause=True) == "stale"
    assert guard_dismiss(pause, 8, allow_pause=True) == "stale"
    hard = classify(_raw(stable=False, unstable_reason="pause", say_dismiss="dismiss_hard_pause"))
    assert guard_dismiss(hard, 4, allow_pause=True) == "not_dismiss"
    transition = classify(_raw(stable=False, unstable_reason="transition"))
    assert guard_dismiss(transition, 4, allow_pause=True) == "unstable"
    not_ready = classify(_raw(stable=False, unstable_reason="not_ready"))
    assert guard_dismiss(not_ready, 4, allow_pause=True) == "unstable"


def test_dismiss_past_optional_controls_still_refuses_menus_and_modals():
    hotspot = [_element(screen="shrine", role="hotspot", widget_id="touch")]
    line = classify(_raw(elements=hotspot))
    assert guard_dismiss(line, 4) == "not_dismiss"
    assert guard_dismiss(line, 4, past_optional_controls=True) is None
    modal = classify(_raw(elements=hotspot, screens=[{"name": "shrine", "layer": "screens", "modal": True}]))
    assert guard_dismiss(modal, 4, past_optional_controls=True) == "not_dismiss"
    menu = classify(_raw(say_dismiss=None, elements=[_element(screen="choice", menu_index=0, text="Go")]))
    assert guard_dismiss(menu, 4, past_optional_controls=True) == "not_dismiss"


@pytest.mark.parametrize(
    ("say_dismiss", "expected"),
    [
        ("dismiss", "The line waits under the modal screen stats_page: close it"),
        (None, "Nothing to continue: the game is waiting for one of its controls."),
    ],
)
def test_continue_names_a_modal_screen_holding_a_line(monkeypatch, say_dismiss, expected):
    from renforge.tools import live

    observed = {
        "observation_id": "o1",
        "interaction": 3,
        "forward": "choose",
        "say_dismiss": say_dismiss,
        "dialogue": {"who": "Wren", "what": "The kettle is still warm."},
        "screens": [{"name": "say"}, {"name": "stats_page", "modal": True}],
    }
    monkeypatch.setattr(live, "_observe", lambda *_a, **_k: dict(observed))
    # The bridge refuses to click past a line a modal screen holds.
    monkeypatch.setattr(live, "_with_client", lambda *_a, **_k: {"ok": False, "error": "modal"})
    monkeypatch.setattr(live, "_advance", lambda *_a, **_k: {
        "ok": True, "stop": "choose", "steps": 0, "observation": dict(observed),
        "observation_status": "ready"})

    result = live.play("/tmp/renforge-modal-line", "o1", timeout=0.2)

    assert result["hint"].startswith(expected)


def test_a_reply_that_times_out_while_the_game_is_busy_is_asked_again():
    """Entering a scene can hold the main thread past one reply's deadline."""
    import time

    from renforge.progression import run_native_skip, settle

    busy = {"ok": False, "status": "timeout", "error": "timed out waiting for a frame"}
    frames = iter([busy, _raw(interaction=2, observation_id="new"), _raw(interaction=2, observation_id="new")])
    result, status, error = settle(lambda shot: next(frames), time.monotonic() + 2, screenshot=False)
    assert status == "ready" and error is None and result["interaction"] == 2

    # Progression polls again too, and a menu it then sees is its stop.
    menu = _raw(interaction=3, observation_id="menu", say_dismiss=None, dialogue=None,
                screens=[{"name": "choice", "layer": "screens", "modal": True}],
                elements=[_element(screen="choice", text="Go", menu_index=0)])
    replies = iter([busy, menu])
    progress = run_native_skip(None, lambda shot: next(replies), max_steps=5,
                               deadline=time.monotonic() + 2, total_deadline=time.monotonic() + 2)
    assert progress["ok"] is True and progress["stop"] == "choose"

    # Out of budget, a timeout is still reported.
    stuck = iter([busy] * 100)
    result, status, error = settle(lambda shot: next(stuck), time.monotonic() + 0.01, screenshot=False)
    assert status == "timeout"


def test_act_on_an_id_the_screen_does_not_list_says_so(monkeypatch):
    from renforge.tools import live

    current = {"ok": True, "observation_id": "obs_2", "controls": [{"id": "choice/item/0"}]}
    monkeypatch.setattr(live, "_act", lambda *_a, **_k: {"ok": False, "error": "missing",
                                                        "action_outcome": "refused"})
    monkeypatch.setattr(live, "_observe", lambda *_a, **_k: dict(current))
    result = live.play("/game", "obs_1", "choice/item/7", screenshot=False)
    assert result["error"] == "missing"
    assert "'choice/item/7' is not a control" in result["message"]
    assert result["observation"]["observation_id"] == "obs_2"


@pytest.mark.parametrize(("payload", "error"), [
    ({"interaction": 4}, "missing"),
    ({"interaction": "4", "id": "say/go"}, "stale"),
    ({"interaction": 4, "id": "say/go", "session_id": ""}, "stale"),
    ({"interaction": 4, "key": "a", "id": "say/go"}, "key_or_control"),
    ({"interaction": 4, "key": "a", "text": "x"}, "key_or_control"),
    ({"interaction": 4, "id": "say/go", "text": 5}, "text_required"),
    ({"interaction": 4, "id": "say/go", "x": "left"}, "value_required"),
    ({"interaction": 4, "id": "map/scroll", "x": 1, "y": float("nan")}, "value_required"),
    ({"interaction": 4, "id": "map/scroll", "x": 1, "y": float("inf")}, "value_required"),
    ({"interaction": 4, "id": "map/scroll", "x": 1, "y": -float("inf")}, "value_required"),
    ({"interaction": 4, "id": "map/scroll", "x": 1, "y": True}, "value_required"),
    ({"interaction": 4, "id": "say/go", "drop": 3}, "unsupported"),
    ({"interaction": 4, "id": "say/go", "hold": True}, "unsupported"),
    ({"interaction": 4, "key": "a", "hold": "yes"}, "unsupported"),
    ({"interaction": 4, "id": "say/go", "text": "x", "submit": "yes"}, "unsupported"),
    ({"interaction": 4, "id": "say/go", "input": "x", "value": 1}, "unsupported"),
    ({"interaction": 4, "id": "say/go", "input": {"z": 1}}, "unsupported_input"),
    ({"interaction": 4, "id": "say/go", "input": [1, 2]}, "unsupported_input"),
])
def test_act_payload_refusals_come_before_the_bridge(payload, error):
    from renforge.interaction import validate_act_payload

    assert validate_act_payload(payload) == error


@pytest.mark.parametrize(("args", "kwargs", "error"), [
    (("",), {}, "observation_id from renforge_observe is required"),
    (("o1",), {"timeout": 0}, "timeout must be a number from 0.1 to 120 seconds"),
    (("o1",), {"timeout": True}, "timeout must be a number from 0.1 to 120 seconds"),
    (("o1",), {"screenshot": "yes"}, "screenshot must be a boolean"),
    (("o1", None, "text"), {}, "value needs a control id"),
    (("o1", ""), {}, "id must be a control id or key/<name>"),
    (("o1", "key/a", "down"), {}, "a key takes value true (hold), false (release), or nothing (tap)"),
])
def test_play_refuses_bad_arguments_without_touching_the_game(monkeypatch, args, kwargs, error):
    from renforge.tools import live

    def untouched(*_args, **_kwargs):
        raise AssertionError("a refused step must not reach the game")

    monkeypatch.setattr(live, "_client", untouched)
    monkeypatch.setattr(live, "_observe", untouched)
    assert live.play("/tmp/renforge-play-args", *args, **kwargs) == {"ok": False, "error": error}


def test_act_refuses_bad_options_before_sending_anything(monkeypatch):
    from renforge.tools import live

    monkeypatch.setattr(live, "_client", lambda _path: (_ for _ in ()).throw(AssertionError("sent")))
    base = {"interaction": 4, "control_id": "say/go"}
    assert live._act("/tmp/g", **base, screenshot="yes")["error"] == "observation and input options must be booleans"
    assert live._act("/tmp/g", **base, timeout=500)["error"] == "timeout must be a number from 0.1 to 120 seconds"
    assert live._act("/tmp/g", **base, max_steps=0)["error"] == "max_steps must be an integer from 1 to 200"
