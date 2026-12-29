"""Bridge tests for input, click, hover, hit tests and control discovery.

These drive the real ``bridge.rpy`` body through the shared ``running_bridge``
fixture (a fake ``renpy`` module and a live ``BridgeClient`` connection).
"""

from __future__ import annotations

import struct
import types

import pytest
from bridge_harness import (
    _arm_stable_interaction,
    _completed_render,
    _FakeFocus,
    _FakeMenuEntry,
    _FakeWidget,
    _menu_entry,
)


# --- custom click attributes ----------------------------------------------


class _CountingMapButton:
    """A game's focusable displayable that counts clicks, holding no action."""

    def __init__(self):
        self.click_count = 0


class _FlagButton:
    def __init__(self):
        self.clickable = True


def test_a_custom_click_attribute_that_holds_no_action_is_not_run(running_bridge):
    globs = running_bridge.globs
    for widget in (_CountingMapButton(), _FlagButton()):
        focus = types.SimpleNamespace(widget=widget, screen=None)
        assert globs["_renforge_focus_action_value"](focus) is None


def test_a_custom_click_attribute_must_hold_renpy_actions_when_they_exist(running_bridge):
    renpy = running_bridge.renpy
    globs = running_bridge.globs

    class Action:
        def __call__(self):
            return None

    class Hotspot:
        def __init__(self, click_action):
            self.click_action = click_action

    actions = [Action(), Action()]
    renpy.ui = types.SimpleNamespace(Action=Action)
    try:
        focus = types.SimpleNamespace(widget=Hotspot(actions), screen=None)
        assert globs["_renforge_focus_action_value"](focus) is actions
        # A plain function is not a Ren'Py Action, as discovery requires.
        focus = types.SimpleNamespace(widget=Hotspot(lambda: None), screen=None)
        assert globs["_renforge_focus_action_value"](focus) is None
    finally:
        del renpy.ui


# --- input length ------------------------------------------------------------


def test_input_length_zero_is_no_limit(running_bridge):
    """Input.event checks ``if self.length:``, so 0 means unlimited."""
    widget = types.SimpleNamespace(length=0, allow=None, exclude=None)
    assert running_bridge.globs["_renforge_input_filtered"](widget, "hello") == "hello"
    widget.length = 3
    assert running_bridge.globs["_renforge_input_filtered"](widget, "hello") == "hel"


# --- self-voicing label fallback -------------------------------------------


class _ImageOnlyButton:
    """An image button with no Text child: its label comes from _tts_all."""

    def __init__(self, label, prefix):
        self._label = label
        self.style = types.SimpleNamespace(prefix=prefix)

    def _tts_all(self, raw=False):
        return self._label


def test_selected_is_kept_in_the_alt_of_a_button_that_is_not_selected(running_bridge):
    focus_text = running_bridge.globs["_renforge_focus_text"]
    assert focus_text(_ImageOnlyButton("Delete selected", "idle_")) == "Delete selected"
    # Ren'Py appends " selected" only to a selected button's label.
    assert focus_text(_ImageOnlyButton("Delete selected", "selected_idle_")) == "Delete"


def test_selected_follows_is_selected_on_engines_without_a_style_prefix(running_bridge):
    focus_text = running_bridge.globs["_renforge_focus_text"]

    class OlderButton:
        def __init__(self, selected):
            self._selected = selected
            self.style = types.SimpleNamespace()

        def is_selected(self):
            return self._selected

        def _tts_all(self):
            return "Save selected"

    assert focus_text(OlderButton(False)) == "Save selected"
    assert focus_text(OlderButton(True)) == "Save"


# --- hit tests ---------------------------------------------------------------


def _one_button_elements(running_bridge, monkeypatch, hit):
    globs = running_bridge.globs
    focus = _FakeFocus("Go", 10, 10, 100, 20)
    element = {"id": "go", "text": "Go", "covered": None, "clickable": False,
               "bounds": {"x": 10, "y": 10, "width": 100, "height": 20}}
    monkeypatch.setitem(globs, "_renforge_focusable_elements", lambda *a, **k: [(focus, element)])
    monkeypatch.setitem(globs, "_renforge_render_hit", lambda x, y: hit)
    return element


def test_hit_test_reports_no_receiver_when_the_engine_hits_nothing(running_bridge, monkeypatch):
    """A transparent part of a masked button, or a gap no render focuses."""
    _one_button_elements(running_bridge, monkeypatch, "none")
    hit = running_bridge.client.hit_test(60, 20)
    assert hit["ok"] is True
    assert hit["topmost"] is None
    assert [element["id"] for element in hit["underneath"]] == ["go"]


# --- hover uses the click's point ------------------------------------------


def test_hover_goes_to_the_point_a_click_would_use(running_bridge):
    """Half the control is behind another one: hover the proven visible half."""
    renpy = running_bridge.renpy
    target = _FakeWidget("Partly visible")
    upper = object()
    renpy.display.focus.focus_list[:] = [_FakeFocus("", 10, 10, 100, 20, widget=target)]
    renpy.display.render = types.SimpleNamespace(screen_render=types.SimpleNamespace(
        focus_at_point=lambda x, y, _screen: (target if x < 45 else upper, None, None)))
    element = running_bridge.client.list_ui_elements()[0]
    clicked_x = element["click_point"]["x"]
    assert clicked_x < 45
    hovered = running_bridge.client.hover_element(id=element["id"])
    assert hovered["ok"] is True, hovered
    assert (hovered["x"], hovered["y"]) == (clicked_x, element["click_point"]["y"])


def test_click_element_clicks_the_proven_point_not_a_center_another_widget_owns(running_bridge):
    """A masked button whose center belongs to another widget is clicked where it is proven."""
    renpy = running_bridge.renpy
    target = _FakeWidget("Masked")
    other = object()
    renpy.display.focus.focus_list[:] = [_FakeFocus("", 10, 10, 100, 20, widget=target)]
    renpy.display.render = types.SimpleNamespace(screen_render=types.SimpleNamespace(
        focus_at_point=lambda x, y, _screen: (target if x < 45 else other, None, None)))
    element = running_bridge.client.list_ui_elements()[0]
    point = element["click_point"]
    assert point["x"] < 45

    clicked = running_bridge.client.request("click_element", {"id": element["id"]})
    assert clicked["ok"] is True, clicked
    assert renpy._clicks[-1] == (1, point["x"], point["y"])


def test_hover_refuses_a_control_with_no_reachable_point(running_bridge):
    renpy = running_bridge.renpy
    target = _FakeWidget("Hidden")
    upper = object()
    renpy.display.focus.focus_list[:] = [_FakeFocus("", 10, 10, 100, 20, widget=target)]
    renpy.display.render = types.SimpleNamespace(screen_render=types.SimpleNamespace(
        focus_at_point=lambda x, y, _screen: (upper, None, None)))
    element = running_bridge.client.list_ui_elements()[0]
    assert element["clickable"] is False
    hovered = running_bridge.client.hover_element(id=element["id"])
    assert hovered["ok"] is False
    assert hovered["error"] == "UI element has no eligible click"
    assert renpy._moves == []


# --- input replacement errors ---------------------------------------------


class _FailingInput:
    """Input whose InputValue callback raises, as Input.update_text runs it.

    Like Ren'Py's: the text is drawn first, then stored, then the setter runs
    only when the content changed.
    """

    def __init__(self):
        self.content = "Sam"
        self.caret_pos = 3
        self.displayed = ("Sam", 3)
        self.length = None
        self.allow = None
        self.exclude = None
        self.calls = 0

    def update_text(self, new_content, editable, check_size=False):
        old_content = self.content
        self.displayed = (new_content, self.caret_pos)
        if new_content != old_content:
            self.content = new_content
            self.calls += 1
            raise ValueError("name is reserved")


def test_input_callback_errors_are_reported_not_swallowed(running_bridge):
    widget = _FailingInput()
    with pytest.raises(ValueError, match="reserved"):
        running_bridge.globs["_renforge_replace_input_text"](widget, "Alex")
    assert widget.calls == 1

    class Input(_FailingInput):
        """Named like Ren'Py's Input, which the focused-input check accepts."""

    running_bridge.renpy._focused_widget = Input()
    reply = running_bridge.client.request("send_input", {"text": "Alex"})
    assert reply.get("ok") is not True
    assert "ValueError: name is reserved" in str(reply.get("error"))


def test_a_failed_setter_puts_the_drawn_text_back_without_running_it_again(running_bridge):
    """The field shows the old text again, with its caret, and the setter ran once."""
    widget = _FailingInput()
    with pytest.raises(ValueError, match="reserved"):
        running_bridge.globs["_renforge_replace_input_text"](widget, "Alex")
    assert widget.content == "Sam" and widget.caret_pos == 3
    assert widget.displayed == ("Sam", 3)
    assert widget.calls == 1


def test_a_retry_after_a_failed_setter_runs_the_setter_again(running_bridge):
    """Ren'Py's update_text stores the text, then runs the setter only on a change."""

    class Input:
        """Named like Ren'Py's Input, which the focused-input check accepts."""

        def __init__(self):
            self.content = "Sam"
            self.caret_pos = 3
            self.length = None
            self.allow = None
            self.exclude = None
            self.bound = "Sam"
            self.refuse = True

        def update_text(self, new_content, editable, check_size=False):
            old_content = self.content
            self.content = new_content
            if new_content != old_content:
                if self.refuse:
                    raise ValueError("name is reserved")
                self.bound = new_content

    widget = Input()
    running_bridge.renpy._focused_widget = widget
    reply = running_bridge.client.request("send_input", {"text": "Alex"})
    assert "ValueError: name is reserved" in str(reply.get("error"))
    assert widget.content == "Sam" and widget.caret_pos == 3

    widget.refuse = False
    reply = running_bridge.client.request("send_input", {"text": "Alex"})
    assert reply.get("ok") is True and reply["replaced"] is True, reply
    assert widget.bound == "Alex"


def test_input_value_errors_are_reported_not_swallowed(running_bridge):
    """A widget without update_text is replaced through its InputValue."""

    class Input:
        def __init__(self):
            self.content = "Sam"
            self.value = self

        def set_text(self, text):
            raise ValueError("name is reserved")

    running_bridge.renpy._focused_widget = Input()
    reply = running_bridge.client.request("send_input", {"text": "Alex"})
    assert reply.get("ok") is not True
    assert "ValueError: name is reserved" in str(reply.get("error"))


def test_an_input_the_game_made_not_editable_rejects_text(running_bridge):
    class Input:
        """Named like Ren'Py's Input, which the focused-input check accepts."""

        def __init__(self):
            self.content = "Sam"
            self.editable = False
            self.value = None
            self.allow = self.exclude = self.length = None

        def update_text(self, new_content, editable, check_size=False):
            self.content, self.editable = new_content, editable

    widget = Input()
    running_bridge.renpy._focused_widget = widget
    for text in ("Alex", ""):
        reply = running_bridge.client.request("send_input", {"text": text})
        assert reply == {"ok": False, "error": "text_rejected", "mode": "text"}
    assert widget.content == "Sam" and widget.editable is False
    assert running_bridge.renpy._pygame_events == []


def test_input_update_text_without_check_size_is_still_supported(running_bridge):
    class TwoArgumentInput:
        def __init__(self):
            self.content = ""
            self.length = None
            self.allow = None
            self.exclude = None

        def update_text(self, new_content, editable):
            self.content = new_content

    widget = TwoArgumentInput()
    assert running_bridge.globs["_renforge_replace_input_text"](widget, "Alex") == "Alex"
    assert widget.content == "Alex"


# --- coordinate errors ------------------------------------------------------


def _png_header(width, height):
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", width, height) + b"\x00" * 16


def test_shared_coordinate_errors_do_not_name_click_at(running_bridge):
    running_bridge.renpy.screenshot_to_bytes = lambda size: _png_header(960, 540)
    reply = running_bridge.client.request(
        "hit_test", {"x": 5000, "y": 5, "coordinate_space": "screenshot"})
    assert reply["ok"] is False
    assert reply["error"] == "point is outside the screenshot"


@pytest.mark.parametrize("command, payload", [
    ("hit_test", lambda x: {"x": x, "y": 10}),
    ("send_input", lambda x: {"scroll": {"x": x, "y": 10, "direction": "down"}}),
    ("send_input", lambda x: {"drag": {"points": [[x, 10], [50, 10]]}}),
], ids=["hit_test", "scroll", "drag"])
def test_a_screenshot_point_is_bounded_before_it_is_rounded(running_bridge, command, payload):
    """On a 100 px wide screenshot x=99.75 is inside (as for click_at) and x=100 is not."""
    running_bridge.renpy.screenshot_to_bytes = lambda size: _png_header(100, 50)

    def send(x):
        body = payload(x)
        target = body.get("scroll") or body.get("drag") or body
        target["coordinate_space"] = "screenshot"
        return running_bridge.client.request(command, body)

    inside = send(99.75)
    assert inside["ok"] is True, inside
    outside = send(100)
    assert outside == {"ok": False, "error": "point is outside the screenshot"}


# --- the engine's hit names the receiver ------------------------------------


def test_hit_test_does_not_name_a_listed_control_for_an_unlisted_engine_hit(running_bridge):
    """Ren'Py hits a widget the control list omits: the receiver is unknown."""
    renpy = running_bridge.renpy
    listed = _FakeWidget("Listed")
    unlisted = object()  # beyond the control cap, say
    renpy.display.focus.focus_list[:] = [_FakeFocus("Listed", 10, 10, 100, 20, widget=listed)]
    renpy.display.render = types.SimpleNamespace(screen_render=types.SimpleNamespace(
        focus_at_point=lambda x, y, _screen: (unlisted, None, None)))
    hit = running_bridge.client.hit_test(50, 20)
    assert hit["topmost"] is None, hit
    assert hit["unlisted_receiver"] is True
    assert [element["text"] for element in hit["underneath"]] == ["Listed"]


# --- engine widget subclasses -------------------------------------------------


def _engine_widget_classes(renpy):
    """Install stand-ins for Ren'Py's Viewport, Drag and Input; return a VPGrid, Drag and Input class."""
    class Viewport:
        pass

    class VPGrid(Viewport):
        pass

    class Drag:
        pass

    class Input:
        pass

    renpy.display.viewport = types.SimpleNamespace(Viewport=Viewport)
    renpy.display.dragdrop = types.SimpleNamespace(Drag=Drag)
    renpy.display.behavior = types.SimpleNamespace(Input=Input)
    return VPGrid, Drag, Input


def test_vpgrid_reports_its_scroll_adjustments(running_bridge):
    VPGrid, _Drag, _Input = _engine_widget_classes(running_bridge.renpy)
    grid = VPGrid()
    grid.xadjustment = None
    grid.yadjustment = types.SimpleNamespace(value=40, range=400, step=10, page=200)

    adjustment = running_bridge.globs["_renforge_control_adjustment"](grid)

    assert adjustment == {"y": {"value": 40, "range": 400, "step": 10, "page": 200}}


def test_drag_subclass_keeps_its_drag_name_image_and_dragged_action(running_bridge):
    _VPGrid, Drag, _Input = _engine_widget_classes(running_bridge.renpy)

    class Card(Drag):
        pass

    class Dropped:
        pass

    card = Card()
    card.drag_name = "ace"
    card.child = types.SimpleNamespace(filename="images/cards/ace.png")
    card.dragged = Dropped()
    globs = running_bridge.globs

    assert globs["_renforge_control_drag_name"](card) == "ace"
    assert globs["_renforge_control_drag_image"](card) is not None
    assert globs["_renforge_control_action_class"](card) == "Dropped"


def test_input_subclass_is_an_input(running_bridge):
    _VPGrid, _Drag, Input = _engine_widget_classes(running_bridge.renpy)

    class MaskedInput(Input):
        pass

    assert running_bridge.globs["_renforge_is_input_displayable"](MaskedInput()) is True


def _engine_kinetic_classes(renpy, monkeypatch):
    """Stand-ins for Ren'Py's Bar, Viewport and Drag, with a subclass of each."""
    classes = {name: type(name, (), {}) for name in ("Bar", "Viewport", "Drag")}
    monkeypatch.setattr(renpy.display.behavior, "Bar", classes["Bar"], raising=False)
    monkeypatch.setattr(renpy.display, "viewport", types.SimpleNamespace(Viewport=classes["Viewport"]), raising=False)
    monkeypatch.setattr(renpy.display, "dragdrop", types.SimpleNamespace(Drag=classes["Drag"]), raising=False)
    return {
        "bar": type("VolumeSlider", (classes["Bar"],), {}),
        "viewport": type("VPGrid", (classes["Viewport"],), {}),
        "drag": type("Card", (classes["Drag"],), {}),
    }


def test_kinetic_kind_treats_engine_subclasses_like_their_base(running_bridge, monkeypatch):
    subclasses = _engine_kinetic_classes(running_bridge.renpy, monkeypatch)
    kind = running_bridge.globs["_renforge_kinetic_kind"]

    assert {name: kind(cls()) for name, cls in subclasses.items()} == {name: name for name in subclasses}
    # A game's own class is not a kinetic control because of its name alone,
    assert kind(type("Slider", (), {})()) is None
    # but a class named like the engine's still is where the engine class is unknown.
    assert kind(type("Viewport", (), {})()) == "viewport"
    assert kind(None) is None


# --- scene_tree input candidates ------------------------------------------------


def test_scene_tree_max_nodes_does_not_turn_controls_into_input_candidates(running_bridge):
    """Controls past max_nodes are still controls, not unknown event handlers."""
    renpy = running_bridge.renpy

    class Action:
        pass

    class GameAction(Action):
        def __call__(self):
            pass

    class GameButton:
        def __init__(self, action):
            self.action = action

        def event(self, ev, x, y, st):
            raise AssertionError("the bridge ran a game event handler")

    class HubScreen:
        screen_name = ("hub", None)
        layer = "screens"
        modal = False
        hiding = False
        widgets = {}
        scope = {}

    HubScreen.__name__ = "ScreenDisplayable"
    buttons = [GameButton(GameAction()) for _ in range(4)]
    screen = HubScreen()
    screen.children = buttons
    renpy.ui = types.SimpleNamespace(Action=Action)
    renpy.display.behavior.is_sensitive = lambda action: True
    _arm_stable_interaction(running_bridge, generation=9)
    renpy.game.context = lambda: types.SimpleNamespace(interacting=True, scene_lists=types.SimpleNamespace(
        layers={"screens": [types.SimpleNamespace(displayable=screen)]}))
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    renpy.display.focus.focus_list[:] = []
    renpy.display.render = types.SimpleNamespace(screen_render=_completed_render(800, 600, [screen], children=[
        (_completed_render(60, 40, [button]), 100 * index, 300, True, True) for index, button in enumerate(buttons)]))

    assert running_bridge.client.scene_tree()["input_candidates"] == []
    assert running_bridge.client.scene_tree(max_nodes=2)["input_candidates"] == []


# --- hovering a semantic control needs a pointer that reaches it ------------


def _custom_widget_scene(running_bridge, widgets):
    """Draw ``widgets`` side by side on one settled screen."""
    renpy = running_bridge.renpy

    class ScreenDisplayable:
        screen_name = ("hotspots", None)
        layer = "screens"
        modal = False
        hiding = False
        widgets = {}
        scope = {}

    screen = ScreenDisplayable()
    screen.children = list(widgets)
    renpy.display.behavior.is_sensitive = lambda action: True
    _arm_stable_interaction(running_bridge, generation=9)
    renpy.game.context = lambda: types.SimpleNamespace(interacting=True,
        scene_lists=types.SimpleNamespace(layers={"screens": [types.SimpleNamespace(displayable=screen)]}))
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    renpy.display.render = types.SimpleNamespace(screen_render=_completed_render(800, 600, [screen],
        children=[(_completed_render(60, 40, [widget]), 100 * index, 100, True, True)
                  for index, widget in enumerate(widgets)]))


def _acting_hotspot(running_bridge, monkeypatch):
    """One game displayable whose click attribute holds an Action; returns its runs."""
    renpy = running_bridge.renpy
    runs = []

    class Action:
        def __call__(self):
            runs.append(1)

    class Hotspot:
        def __init__(self):
            self.click_action = Action()

        def event(self, ev, x, y, st):
            raise AssertionError("a semantic click runs the action, not the event")

    monkeypatch.setattr(renpy, "ui", types.SimpleNamespace(Action=Action), raising=False)
    renpy.display.behavior.run = lambda action: action()
    _custom_widget_scene(running_bridge, [Hotspot()])
    return runs


def _semantic_hotspot_under(running_bridge, monkeypatch, focus_at_point):
    """A custom semantic control at (0, 100, 60x40) and the engine hit test given."""
    _acting_hotspot(running_bridge, monkeypatch)
    running_bridge.renpy.display.render.screen_render.focus_at_point = focus_at_point
    running_bridge.renpy._moves[:] = []
    return running_bridge.client.list_ui_elements()[0]


def test_hovering_a_semantic_control_avoids_a_point_another_control_takes(running_bridge, monkeypatch):
    """Another control takes the centre: the hover goes to a probe point it does not take."""
    upper = object()
    element = _semantic_hotspot_under(running_bridge, monkeypatch,
        lambda x, y, _screen: (upper, None, None) if x < 40 else None)
    hovered = running_bridge.client.hover_element(id=element["id"])
    assert hovered.get("ok") is True, hovered
    assert hovered["x"] >= 40, hovered


def test_hovering_a_semantic_control_another_control_covers_is_refused(running_bridge, monkeypatch):
    """Another control takes every probe point: the hover is refused and the pointer stays put."""
    upper = object()
    element = _semantic_hotspot_under(running_bridge, monkeypatch, lambda x, y, _screen: (upper, None, None))
    assert element["clickable"] is True  # its action can still run
    hovered = running_bridge.client.hover_element(id=element["id"])
    assert hovered.get("ok") is False and hovered["error"] == "UI element has no pointer target", hovered
    assert running_bridge.renpy._moves == []


def test_scene_tree_reports_controls_the_collector_cap_left_out(running_bridge, monkeypatch):
    """The control cap is its own omission reason, apart from max_nodes."""
    renpy = running_bridge.renpy
    _arm_stable_interaction(running_bridge)
    renpy.display.focus.focus_list[:] = [_FakeFocus("Button %d" % index, 10, 30 * index, 100, 20)
                                        for index in range(3)]
    tree = running_bridge.client.scene_tree()
    assert "max_controls" not in tree["omitted"]["by_reason"]

    monkeypatch.setitem(running_bridge.globs, "_RENFORGE_CONTROL_MAX_CONTROLS", 2)
    tree = running_bridge.client.scene_tree()
    assert tree["truncated"] is True
    assert tree["omitted"]["by_reason"] == {"max_controls": 1}
    assert tree["limits"]["max_nodes"] > 2


@pytest.mark.parametrize("as_menu", [False, True], ids=["buttons", "menu_items"])
def test_drawn_buttons_past_the_control_cap_are_counted_once(running_bridge, monkeypatch, as_menu):
    """A focused Button the cap left out is not listed again as an unfocused Button or a menu entry."""
    renpy = running_bridge.renpy

    class Button:
        def __init__(self, clicked):
            self.clicked = clicked

    monkeypatch.setattr(renpy.display.behavior, "Button", Button, raising=False)
    buttons = [Button(lambda: None) for _index in range(3)]
    _custom_widget_scene(running_bridge, buttons)
    if as_menu:
        screen = renpy.display.render.screen_render.render_of[0]
        # The menu lists the last button first, so its entry is inside the cap.
        screen.scope = {"items": [_menu_entry("Item %d" % index, button.clicked)
                                  for index, button in enumerate(reversed(buttons))]}
    renpy.display.focus.focus_list[:] = [_FakeFocus(None, 100 * index, 100, 60, 40, widget=button)
                                        for index, button in enumerate(buttons)]
    monkeypatch.setitem(running_bridge.globs, "_RENFORGE_CONTROL_MAX_CONTROLS", 2)
    tree = running_bridge.client.scene_tree()
    assert tree["truncated"] is True
    # The menu's third entry, past the cap, is reported apart: it was not read.
    expected = {"max_controls": 1, "max_menu_entries": 1} if as_menu else {"max_controls": 1}
    assert tree["omitted"]["by_reason"] == expected


def test_scene_tree_reports_menu_entries_past_the_control_cap(running_bridge, monkeypatch):
    """401 menu entries with no focus rectangles: the 400 listed fit the cap, the rest are counted."""
    renpy = running_bridge.renpy
    _custom_widget_scene(running_bridge, [])
    screen = renpy.display.render.screen_render.render_of[0]
    screen.scope = {"items": [_menu_entry("Item %d" % index, object())
                              for index in range(401)]}
    renpy.display.focus.focus_list[:] = []
    tree = running_bridge.client.scene_tree()
    assert tree["truncated"] is True
    assert tree["omitted"]["by_reason"] == {"max_menu_entries": 1}

    screen.scope = {"items": screen.scope["items"][:400]}
    tree = running_bridge.client.scene_tree()
    assert tree["truncated"] is False and tree["omitted"]["by_reason"] == {}


def test_an_unreadable_menu_item_past_the_cap_leaves_the_count_incomplete(running_bridge, monkeypatch):
    """An item past the cap whose action raises is counted apart; the listed entries stay."""
    renpy = running_bridge.renpy

    class Unreadable(_FakeMenuEntry):
        caption = "Broken"

        @property
        def action(self):
            raise RuntimeError("store is gone")

    _custom_widget_scene(running_bridge, [])
    screen = renpy.display.render.screen_render.render_of[0]
    items = [_menu_entry("Item %d" % index, object()) for index in range(3)]
    screen.scope = {"items": items[:2] + [Unreadable(()), items[2]]}
    renpy.display.focus.focus_list[:] = []
    monkeypatch.setitem(running_bridge.globs, "_RENFORGE_CONTROL_MAX_CONTROLS", 2)
    inventory = running_bridge.globs["_renforge_scene_inventory"]()
    entries = running_bridge.globs["_renforge_menu_entries"](inventory)
    assert [caption for _screen, _index, caption, _action in entries] == ["Item 0", "Item 1"]
    assert inventory["menu_omitted"] == 1 and inventory["menu_omitted_unread"] == 1

    tree = running_bridge.client.scene_tree()
    assert tree["truncated"] is True
    assert tree["omitted"]["by_reason"] == {"max_menu_entries": 1, "max_menu_entries_unread": 1}


class IgnoreLayers(Exception):
    """Named like Ren'Py's: a modal render grabbed the point."""


def _modal_left_of_40(x, y, _screen):
    """The engine hit test with a modal grabbing every point left of x=40."""
    if x < 40:
        raise IgnoreLayers()
    return None


def _semantic_modal_hotspot(running_bridge, monkeypatch, add_modal):
    """The semantic hotspot at (0, 100, 60x40), a modal ``add_modal`` draws, and a hit test it grabs left of x=40."""
    _acting_hotspot(running_bridge, monkeypatch)
    screen_render = running_bridge.renpy.display.render.screen_render
    add_modal(screen_render)
    screen_render.focus_at_point = _modal_left_of_40
    running_bridge.renpy._moves[:] = []
    return running_bridge.client.list_ui_elements()[0]


def test_hovering_a_semantic_control_skips_a_point_a_later_modal_takes(running_bridge, monkeypatch):
    """A window modal drawn over the control's left part takes its centre: hover beside it."""
    element = _semantic_modal_hotspot(running_bridge, monkeypatch, lambda screen_render:
        screen_render.children.append((_completed_render(40, 40, modal="window"), 0, 100, True, True)))
    hovered = running_bridge.client.hover_element(id=element["id"])
    assert hovered.get("ok") is True, hovered
    assert hovered["x"] >= 40, hovered


def test_hovering_a_shared_control_skips_a_point_a_modal_takes_from_the_copy_there(running_bridge, monkeypatch):
    """A copy drawn after the modal, elsewhere, does not make the modal's point reachable."""

    def add_modal_then_copy(screen_render):
        hotspot = screen_render.children[0][0].render_of[0]
        screen_render.children.append((_completed_render(40, 40, modal="window"), 0, 100, True, True))
        screen_render.children.append((_completed_render(60, 40, [hotspot]), 300, 100, True, True))

    element = _semantic_modal_hotspot(running_bridge, monkeypatch, add_modal_then_copy)
    assert element["bounds"]["x"] == 0, element
    hovered = running_bridge.client.hover_element(id=element["id"])
    assert hovered.get("ok") is True, hovered
    assert hovered["x"] >= 40, hovered


def test_hovering_a_semantic_control_in_its_own_modal_screen_uses_its_centre(running_bridge, monkeypatch):
    """The control's own modal screen grabs the point; its displayable still gets the event."""
    element = _semantic_modal_hotspot(running_bridge, monkeypatch,
        lambda screen_render: setattr(screen_render, "modal", True))
    hovered = running_bridge.client.hover_element(id=element["id"])
    assert hovered.get("ok") is True, hovered
    assert hovered["x"] < 40, hovered


# --- buttons without an action, and clearing an input ----------------------


def test_a_drawn_button_with_no_action_is_listed_disabled(running_bridge, monkeypatch):
    """Ren'Py leaves an action-less Button out of its focus list; the collector lists it, disabled."""
    renpy = running_bridge.renpy

    class Button:
        def __init__(self, clicked):
            self.clicked = clicked

    monkeypatch.setattr(renpy.display.behavior, "Button", Button, raising=False)
    _custom_widget_scene(running_bridge, [Button(None), Button(lambda: None)])
    renpy.display.focus.focus_list[:] = []
    listed = {element["bounds"]["x"]: element["enabled"]
              for element in running_bridge.client.list_ui_elements()}
    assert listed == {0: False, 100: True}


def test_empty_text_clears_the_focused_input(running_bridge):
    """``send_input(text="")`` replaces a prefilled value with nothing."""

    class Input:
        def __init__(self):
            self.content = "Sam"
            self.caret_pos = 3
            self.length = None
            self.allow = None
            self.exclude = None

        def update_text(self, new_content, editable, check_size=False):
            self.content = new_content

    widget = Input()
    running_bridge.renpy._focused_widget = widget
    reply = running_bridge.client.request("send_input", {"text": ""})
    assert reply.get("ok") is True, reply
    assert reply["replaced"] is True and reply["characters"] == 0
    assert widget.content == ""
