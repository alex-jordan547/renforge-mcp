"""Classifier and host observe tests. No Ren'Py process."""

from __future__ import annotations

import base64
import hashlib

import pytest

from renforge.interaction import classify, guard_identity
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
