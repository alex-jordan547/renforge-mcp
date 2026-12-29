"""The shared control contract (``renforge.interaction``) the bridge also runs."""

from __future__ import annotations

from renforge.interaction import (
    assign_control_ids,
    image_basename,
    normalize_role,
    operations_for,
    strip_text_tags,
)


def test_roles_normalize_to_what_a_control_does():
    assert normalize_role("imagebutton") == "button"
    assert normalize_role(" Hotspot ") == "button"
    assert normalize_role("slider") == "bar"
    assert normalize_role("input") == "input"
    assert normalize_role("drag_group") == "drag"
    assert normalize_role("viewport") == "viewport"
    assert normalize_role(None) == "unknown"


def test_operations_follow_the_role():
    assert operations_for("button") == ["click"]
    assert operations_for("input") == ["text"]
    assert operations_for("bar") == operations_for("viewport") == ["value"]
    assert operations_for("drag") == ["drop"]
    assert operations_for("text") == []


def test_image_names_keep_their_tag():
    assert image_basename(("portrait", "smile")) == "portrait smile"
    assert image_basename("portrait smile") == "portrait smile"
    assert image_basename("images/ui/icon.webp") == "icon.webp"
    assert image_basename("C:\\game\\images\\icon.webp") == "icon.webp"
    assert image_basename("..") is None
    assert image_basename(3) is None


def test_ids_prefer_widget_then_menu_item_then_drag_then_action_then_image():
    controls = assign_control_ids([
        {"screen": "hud", "role": "textbutton", "widget_id": "map"},
        {"screen": "choice", "role": "button", "menu_index": 2},
        {"screen": "board", "role": "drag", "drag_name": "piece"},
        {"screen": "hud", "role": "button", "action": "Jump(\"town\")"},
        {"screen": "hud", "role": "imagebutton", "image_name": "images/bell.png"},
        {"screen": "hud", "role": "bar", "ordinal": 7},
    ])
    assert [control["id"] for control in controls] == [
        "hud/map", "choice/item/2", "board/piece", "hud/Jump(\"town\")", "hud/bell.png", "hud/bar/7"]
    assert [control["synthetic"] for control in controls] == [False] * 5 + [True]
    assert controls[0]["role"] == "button" and controls[0]["operations"] == ["click"]
    assert controls[5]["operations"] == ["value"]


def test_shared_actions_split_by_image_then_number_repeats():
    controls = assign_control_ids([
        {"screen": "map", "role": "imagebutton", "action": "Call(\"visit\")", "image_name": "inn.png"},
        {"screen": "map", "role": "imagebutton", "action": "Call(\"visit\")", "image_name": "mill.png"},
        {"screen": "map", "role": "button", "widget_id": "close"},
        {"screen": "map", "role": "button", "widget_id": "close"},
    ])
    assert [control["id"] for control in controls] == [
        "map/Call(\"visit\")/inn.png", "map/Call(\"visit\")/mill.png", "map/close", "map/close#2"]


def test_listed_operations_are_kept():
    [control] = assign_control_ids([{"role": "button", "operations": ("click", "value")}])
    assert control["operations"] == ["click", "value"]
    assert control["id"] == "screen/button/0"


def test_text_tags_are_removed_and_words_kept_apart():
    assert strip_text_tags("Hello.{p=1.0}World") == "Hello.\nWorld"
    assert strip_text_tags("a{space=10}b") == "a b"
    assert strip_text_tags("a{vspace=10}b") == "a\nb"
    assert strip_text_tags("{i}a{/i}{w=0.5}b") == "ab"
    assert strip_text_tags("Use {{b}} here") == "Use {b} here"
    assert strip_text_tags(None) == ""


def test_a_repeat_never_takes_an_id_a_named_control_holds():
    controls = assign_control_ids([
        {"screen": "hud", "role": "button", "action": "GameAction"},
        {"screen": "hud", "role": "button", "action": "GameAction"},
        {"screen": "hud", "role": "button", "widget_id": "GameAction#2"},
        {"screen": "hud", "role": "button", "action": "GameAction"},
    ])
    ids = [control["id"] for control in controls]
    assert ids == ["hud/GameAction", "hud/GameAction#2", "hud/GameAction#2#2", "hud/GameAction#3"]
    assert len(set(ids)) == len(ids)


def test_a_named_control_keeps_its_id_and_a_later_repeat_skips_it():
    controls = assign_control_ids([
        {"screen": "hud", "role": "button", "widget_id": "GameAction#2"},
        {"screen": "hud", "role": "button", "action": "GameAction"},
        {"screen": "hud", "role": "button", "action": "GameAction"},
    ])
    assert [control["id"] for control in controls] == [
        "hud/GameAction#2", "hud/GameAction", "hud/GameAction#3"]


def test_private_use_characters_in_text_are_kept():
    assert strip_text_tags(" and ") == " and "
    assert strip_text_tags("{b}x{/b}") == "x"
    assert strip_text_tags("{{b}} and }}") == "{b} and }"


class _CountingText(str):
    """Text that counts the characters each search for ``}}`` (and, separately, ``{``) scans."""

    scanned = 0
    opening_scanned = 0

    def find(self, sub, start=0, *args):
        found = str.find(self, sub, start, *args)
        if sub == "}}":
            type(self).scanned += (found if found >= 0 else len(self)) - start
        elif sub == "{":
            type(self).opening_scanned += (found if found >= 0 else len(self)) - start
        return found


def test_stripping_tags_scans_for_escaped_braces_once_through_the_text():
    """Searching the whole rest of a long readout for ``}}`` at every tag would make stripping quadratic."""
    text = _CountingText("{b}x" * 5000)
    _CountingText.scanned = 0
    assert strip_text_tags(text) == "x" * 5000
    assert _CountingText.scanned <= 2 * len(text)


def test_escaped_braces_around_and_after_tags_still_strip_alike():
    assert strip_text_tags("{b}a}}b{/b}}}c") == "a}b}c"
    assert strip_text_tags("}}{i}x{/i}}}") == "}x}"
    assert strip_text_tags("{b}}}") == "}"
    assert strip_text_tags("a{b") == "a{b"


def test_a_run_of_escaped_closing_braces_scans_for_an_opening_brace_once():
    """Searching the rest of the text for ``{`` at every ``}}`` pair made stripping quadratic."""
    for tail in ("", "{b}y{/b}"):
        text = _CountingText("}}" * 5000 + tail)
        _CountingText.scanned = _CountingText.opening_scanned = 0
        assert strip_text_tags(text) == "}" * 5000 + ("y" if tail else "")
        assert _CountingText.opening_scanned <= 2 * len(text)
        assert _CountingText.scanned <= 2 * len(text)
