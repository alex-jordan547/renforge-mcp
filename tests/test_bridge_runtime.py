"""Exercise the real bridge.rpy RPC mechanism without a Ren'Py runtime.

The Python body of ``bridge.rpy`` is executed against a fake ``renpy`` module,
then driven end to end: the listener thread accepts a real ``BridgeClient``
connection, hands the request to a queue, and a drain loop (standing in for
Ren'Py's main-thread ``periodic_callbacks``) executes it and returns the reply.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import threading
import time
import types
from pathlib import Path

import pytest
from bridge_harness import (
    _FakeFocus,
    _FakeInput,
    _FakeWidget,
    _completed_render,
    _count_inventories,
    _exec_bridge_with_env,
    _fake_renpy,
    _load_bridge_body,
    _menu_entry,
    _seed_starting_bridge,
)

from renforge.bridge.client import BridgeClient, BridgeConfig, BridgeProtocolError


def _load_editor_body():
    """The Python body of the guarded Live Editor's ``init 1100 python:`` block, dedented."""
    from renforge.bridge.guard import guard_rpy

    raw = Path(__file__).resolve().parents[1] / "src/renforge/bridge/editor.rpy"
    lines = guard_rpy(raw.read_text(encoding="utf-8"), imports=False).splitlines()
    start = lines.index("init 1100 python:")
    body = []
    for line in lines[start + 1 :]:
        if line and not line.startswith("    ") and not line.startswith("#"):
            break
        body.append(line[4:] if line.startswith("    ") else line)
    return "\n".join(body)


class _FakeTextDisplayable:
    """Minimal Text stand-in: natural size plus style maximums."""

    def __init__(self, width, height, **style):
        self._natural = (width, height)
        self.style = types.SimpleNamespace(**style)

    def size(self, width, height, st, at):
        return self._natural


class _FakeWrappingTextDisplayable:
    """Text stand-in that grows taller when wrapped to a constrained width."""

    def __init__(self, width, height, wrapped_width, wrapped_height, **style):
        self._natural = (width, height)
        self._wrapped = (wrapped_width, wrapped_height)
        self.style = types.SimpleNamespace(**style)

    def size(self, width, height, st, at):
        if width < self._natural[0]:
            return self._wrapped
        return self._natural


class _FakeTextButtonDisplayable:
    """Minimal Window-style control that wraps a text child."""

    def __init__(self, child, **style):
        self.child = child
        self.style = types.SimpleNamespace(**style)


class _FakeImageDisplayable:
    """Non-text child that must not be mistaken for the label."""


class _FakeChildrenButtonDisplayable:
    """Control with several children, such as an icon plus a label."""

    def __init__(self, *children, **style):
        self.children = list(children)
        self.style = types.SimpleNamespace(**style)


def test_listener_listens_before_publishing_ready_metadata() -> None:
    """Clients must never observe a ready record before accept() can succeed."""
    body = _load_bridge_body()
    start = body.index("def _renforge_listener")
    end = body.index("def _renforge_install_callbacks", start)
    listener = body[start:end]

    assert listener.index("server.listen(5)") < listener.index(
        "if not _renforge_publish_ready"
    )


def test_bridge_publishes_ready_under_private_control_path(running_bridge):
    info_path = running_bridge.project_root / ".renforge" / "control" / "bridge.json"
    assert info_path.exists()
    assert not (running_bridge.project_root / ".renforge" / "bridge.json").exists()
    assert running_bridge.client.ping().get("pong") is True


def test_bridge_startup_emits_info_conflict_when_starting_record_missing(tmp_path, monkeypatch):
    project_root, bridge, stderr = _exec_bridge_with_env(
        tmp_path,
        monkeypatch,
        env={
            "RENFORGE_BRIDGE_TOKEN": "b" * 64,
            "RENFORGE_BRIDGE_SESSION_ID": "a" * 32,
            "RENFORGE_BRIDGE_PROJECT_ROOT": str(tmp_path.resolve(strict=True)),
        },
        seed_starting=False,
    )
    assert bridge is not None
    for _ in range(300):
        if bridge.stop.is_set():
            break
        time.sleep(0.01)
    assert bridge.stop.is_set()
    assert "RENFORGE_BRIDGE_STARTUP_ERROR=BRIDGE_INFO_CONFLICT\n" in stderr.getvalue()
    assert not (project_root / ".renforge" / "control" / "bridge.json").exists()
    assert not (project_root / ".renforge" / "bridge.json").exists()


def test_bridge_startup_emits_identity_mismatch_when_session_differs(tmp_path, monkeypatch):
    project_root = tmp_path.resolve(strict=True)
    _seed_starting_bridge(project_root, session_id="a" * 32, token="b" * 64)
    _, bridge, stderr = _exec_bridge_with_env(
        tmp_path,
        monkeypatch,
        env={
            "RENFORGE_BRIDGE_TOKEN": "b" * 64,
            "RENFORGE_BRIDGE_SESSION_ID": "c" * 32,
            "RENFORGE_BRIDGE_PROJECT_ROOT": str(project_root),
        },
        seed_starting=False,
    )
    assert bridge is not None
    for _ in range(300):
        if bridge.stop.is_set():
            break
        time.sleep(0.01)
    assert bridge.stop.is_set()
    assert stderr.getvalue() == "RENFORGE_BRIDGE_STARTUP_ERROR=BRIDGE_MANIFEST_IDENTITY_MISMATCH\n"
    # Reserved starting record remains untouched on identity failure.
    payload = (project_root / ".renforge" / "control" / "bridge.json").read_text(encoding="utf-8")
    assert '"state":"starting"' in payload or '"state": "starting"' in payload


def test_bridge_startup_emits_identity_mismatch_for_invalid_env_identity(tmp_path, monkeypatch):
    project_root = tmp_path.resolve(strict=True)
    cases = [
        {
            "RENFORGE_BRIDGE_TOKEN": "not-a-token",
            "RENFORGE_BRIDGE_SESSION_ID": "a" * 32,
            "RENFORGE_BRIDGE_PROJECT_ROOT": str(project_root),
        },
        {
            "RENFORGE_BRIDGE_TOKEN": "b" * 64,
            "RENFORGE_BRIDGE_SESSION_ID": "short",
            "RENFORGE_BRIDGE_PROJECT_ROOT": str(project_root),
        },
        {
            "RENFORGE_BRIDGE_TOKEN": "b" * 64,
            "RENFORGE_BRIDGE_SESSION_ID": "a" * 32,
            "RENFORGE_BRIDGE_PROJECT_ROOT": "",
        },
        {
            "RENFORGE_BRIDGE_TOKEN": "b" * 64,
            "RENFORGE_BRIDGE_SESSION_ID": "a" * 32,
            "RENFORGE_BRIDGE_PROJECT_ROOT": "relative/path",
        },
    ]
    for env in cases:
        _, bridge, stderr = _exec_bridge_with_env(
            tmp_path,
            monkeypatch,
            env=env,
            seed_starting=False,
        )
        assert bridge is None
        assert stderr.getvalue() == "RENFORGE_BRIDGE_STARTUP_ERROR=BRIDGE_MANIFEST_IDENTITY_MISMATCH\n"


def test_bridge_startup_rejects_non_canonical_project_root(tmp_path, monkeypatch):
    project_root = tmp_path.resolve(strict=True)
    _seed_starting_bridge(project_root, session_id="a" * 32, token="b" * 64)
    alias = tmp_path.parent / (tmp_path.name + "-alias")
    if alias.exists() or alias.is_symlink():
        alias.unlink()
    alias.symlink_to(project_root, target_is_directory=True)
    _, bridge, stderr = _exec_bridge_with_env(
        tmp_path,
        monkeypatch,
        env={
            "RENFORGE_BRIDGE_TOKEN": "b" * 64,
            "RENFORGE_BRIDGE_SESSION_ID": "a" * 32,
            "RENFORGE_BRIDGE_PROJECT_ROOT": str(alias),
        },
        seed_starting=False,
    )
    assert bridge is None
    assert stderr.getvalue() == "RENFORGE_BRIDGE_STARTUP_ERROR=BRIDGE_MANIFEST_IDENTITY_MISMATCH\n"


def test_bridge_startup_emits_info_conflict_when_bridge_info_is_symlink(tmp_path, monkeypatch):
    project_root = tmp_path.resolve(strict=True)
    control = project_root / ".renforge" / "control"
    import os

    if os.name == "nt":
        from renforge.util.files import ensure_private_directory

        ensure_private_directory(control)
    else:
        control.mkdir(parents=True)
        os.chmod(control, 0o700)
    victim = project_root / "victim.json"
    victim.write_text("{}", encoding="utf-8")
    _seed_starting_bridge(project_root, session_id="a" * 32, token="b" * 64)
    info_path = control / "bridge.json"
    info_path.unlink()
    info_path.symlink_to(victim)

    _, bridge, stderr = _exec_bridge_with_env(
        tmp_path,
        monkeypatch,
        env={
            "RENFORGE_BRIDGE_TOKEN": "b" * 64,
            "RENFORGE_BRIDGE_SESSION_ID": "a" * 32,
            "RENFORGE_BRIDGE_PROJECT_ROOT": str(project_root),
        },
        seed_starting=False,
    )
    assert bridge is not None
    for _ in range(300):
        if bridge.stop.is_set():
            break
        time.sleep(0.01)
    assert bridge.stop.is_set()
    assert stderr.getvalue() == "RENFORGE_BRIDGE_STARTUP_ERROR=BRIDGE_INFO_CONFLICT\n"
    assert victim.read_text(encoding="utf-8") == "{}"


def test_bridge_startup_emits_info_conflict_when_renforge_ancestor_is_symlink(tmp_path, monkeypatch):
    project_root = tmp_path.resolve(strict=True)
    real_control_parent = project_root / "real-renforge"
    real_control_parent.mkdir()
    import os

    os.chmod(real_control_parent, 0o700)
    (project_root / ".renforge").symlink_to(real_control_parent, target_is_directory=True)
    # Place a control dir under the linked tree so only the .renforge ancestor is the link.
    control = real_control_parent / "control"
    control.mkdir()
    os.chmod(control, 0o700)
    (control / "bridge.json").write_text("{}", encoding="utf-8")
    os.chmod(control / "bridge.json", 0o600)

    _, bridge, stderr = _exec_bridge_with_env(
        tmp_path,
        monkeypatch,
        env={
            "RENFORGE_BRIDGE_TOKEN": "b" * 64,
            "RENFORGE_BRIDGE_SESSION_ID": "a" * 32,
            "RENFORGE_BRIDGE_PROJECT_ROOT": str(project_root),
        },
        seed_starting=False,
    )
    assert bridge is not None
    for _ in range(300):
        if bridge.stop.is_set():
            break
        time.sleep(0.01)
    assert bridge.stop.is_set()
    assert stderr.getvalue() == "RENFORGE_BRIDGE_STARTUP_ERROR=BRIDGE_INFO_CONFLICT\n"


def test_ping_roundtrips_through_main_thread(running_bridge):
    assert running_bridge.client.ping().get("pong") is True


def test_get_state_reports_variables_and_showing(running_bridge):
    state = running_bridge.client.get_state()
    assert state["variables"]["score"] == 7
    assert state["variables"]["player_name"] == "Rin"
    assert "_hidden" not in state["variables"]  # private names are filtered
    assert state["showing_tags"] == ["bg", "eileen"]
    assert "metrics" not in state
    assert "audio" not in state


def test_get_state_reports_the_stored_preferences_language(running_bridge):
    running_bridge.store._preferences = types.SimpleNamespace(language="japanese")

    state = running_bridge.client.get_state()

    assert state["language"] == "japanese"


def test_get_state_falls_back_to_config_language(running_bridge):
    running_bridge.renpy.config.language = "korean"

    state = running_bridge.client.get_state()

    assert state["language"] == "korean"


def test_get_state_includes_render_metrics_and_audio_channels_on_request(running_bridge):
    renpy = running_bridge.renpy
    renpy.display.interface.frame_times = [index / 10.0 for index in range(11)]
    renpy.display.im = types.SimpleNamespace(
        cache=types.SimpleNamespace(cache_size=1234, cache_limit=5678, cache={"a": 1, "b": 2})
    )
    renpy.get_physical_size = lambda: (2560, 1440)
    renpy.audio = types.SimpleNamespace(
        audio=types.SimpleNamespace(
            all_channels=[types.SimpleNamespace(name="music"), types.SimpleNamespace(name="custom")],
            channels={"music": object(), "custom": object()},
        )
    )
    renpy.music = types.SimpleNamespace(
        get_playing=lambda channel="music": {
            "music": "audio/theme.ogg",
            "custom": "audio/blip.wav",
        }.get(channel),
        get_volume=lambda channel="music": {"music": 0.75, "custom": 0.25}.get(channel),
        get_pause=lambda channel="music": channel == "custom",
    )

    state = running_bridge.client.get_state(include=["metrics", "audio"])

    assert state["metrics"]["render_time_ms"] == pytest.approx(100.0)
    assert state["metrics"]["fps"] == pytest.approx(10.0)
    assert state["metrics"]["image_cache_size"] == 1234
    assert state["metrics"]["window"] == {
        "logical": {"width": 1920, "height": 1080},
        "physical": {"width": 2560, "height": 1440},
    }
    assert state["audio"]["channels"] == {
        "music": {"playing": "audio/theme.ogg", "volume": 0.75, "pause": False},
        "custom": {"playing": "audio/blip.wav", "volume": 0.25, "pause": True},
    }
    assert running_bridge.client.get_metrics()["metrics"]["image_cache_size"] == 1234
    assert running_bridge.client.get_audio_state()["channels"]["music"]["playing"] == "audio/theme.ogg"


def test_get_state_rejects_unknown_include_values(running_bridge):
    reply = running_bridge.client.request("get_state", {"include": ["bogus"]})

    assert reply["ok"] is False
    assert "metrics" in reply["error"]


def test_get_state_include_accepts_wire_lists_when_store_list_is_revertable(running_bridge):
    # Ren'Py exposes its RevertableList as the unqualified ``list`` name in
    # store-backed init-python code. JSON decoding still returns a built-in
    # list, so validation must use builtins.list rather than that shadow.
    class _RevertableList(list):
        pass

    running_bridge.globs["list"] = _RevertableList

    reply = running_bridge.client.request("get_state", {"include": []})

    assert reply.get("error") is None
    assert "metrics" not in reply


def test_send_input_accepts_wire_scroll_when_store_dict_is_revertable(running_bridge):
    class _RevertableDict(dict):
        pass

    running_bridge.globs["dict"] = _RevertableDict

    reply = running_bridge.client.send_input(
        scroll={"x": 640, "y": 360, "direction": "down", "amount": 1}
    )

    assert reply["ok"] is True
    assert reply["mode"] == "scroll"
    assert reply["direction"] == "down"


def test_inspect_screen_reports_active_screen_contract_and_arguments(running_bridge):
    screen = types.SimpleNamespace(
        screen_name=("custom",),
        layer="overlay",
        scope={
            "count": 7,
            "title": "Demo",
            "_args": ("branch-a",),
            "_kwargs": {"enabled": True},
        },
    )
    running_bridge.renpy.get_screen = lambda name: screen if name == "custom" else None

    reply = running_bridge.client.inspect_screen("custom")

    assert reply["ok"] is True
    assert reply["active"] is True
    assert reply["name"] == "custom"
    assert reply["layer"] == "overlay"
    assert reply["scope"] == {"count": 7, "title": "Demo"}
    assert reply["arguments"] == {
        "args": ["branch-a"],
        "kwargs": {"enabled": True},
    }


def test_inspect_screen_reports_inactive_screen_clearly(running_bridge):
    running_bridge.renpy.get_screen = lambda _name: None

    reply = running_bridge.client.inspect_screen("missing")

    assert reply == {
        "ok": True,
        "active": False,
        "name": "missing",
        "error": "screen not showing: missing",
    }


def test_eval_and_set_var_mutate_real_store(running_bridge):
    client, store = running_bridge.client, running_bridge.store
    assert client.eval_expr("score * 2") == 14
    client.set_var("score", 99)
    assert store.score == 99
    assert client.get_var("score") == 99


def test_get_var_does_not_invoke_user_repr_or_str(running_bridge):
    class Boom:
        def __repr__(self):
            raise AssertionError("repr-was-called")

        def __str__(self):
            raise AssertionError("str-was-called")

    running_bridge.store.boom = Boom()
    assert running_bridge.client.get_var("boom") == "<Boom>"


def test_screenshot_returns_decoded_png_bytes(running_bridge):
    data = running_bridge.client.screenshot(320, 180)
    assert data.startswith(b"\x89PNG")


def test_screenshot_derives_the_missing_dimension_from_the_aspect_ratio(running_bridge):
    sizes = []

    def record(size):
        sizes.append(size)
        return b"\x89PNG\r\n_fake_frame_"

    running_bridge.renpy.screenshot_to_bytes = record

    # Logical screen is 1920x1080 (16:9) in the fake renpy module.
    running_bridge.client.screenshot(width=320)
    running_bridge.client.screenshot(height=270)
    running_bridge.client.screenshot()

    assert sizes == [(320, 180), (480, 270), None]


def test_screenshot_reports_when_the_aspect_ratio_is_unavailable(running_bridge):
    sizes = []

    def record(size):
        sizes.append(size)
        return b"\x89PNG\r\n_fake_frame_"

    running_bridge.renpy.screenshot_to_bytes = record
    running_bridge.renpy.config.screen_width = 0

    reply = running_bridge.client.request(
        "screenshot", {"width": 320, "height": 0}
    )

    # The frame comes back at native resolution, and the reply says so
    # instead of silently ignoring the requested size.
    assert sizes == [None]
    assert reply["note"] == "aspect ratio unavailable; captured at native resolution"


def test_bad_token_is_rejected(running_bridge):
    port = running_bridge.client._config.port
    wrong = BridgeClient(BridgeConfig(port=port, token="WRONG"))
    assert wrong.request("ping").get("error") == "authentication_failed"


def test_advance_posts_dismiss_event(running_bridge):
    assert running_bridge.client.advance().get("ok") is True
    assert "dismiss" in running_bridge.renpy._queued_events


def test_send_input_replaces_through_the_input_value(running_bridge):
    class Input:
        def __init__(self):
            self.content = "Remy"
            self.caret_pos = 4
            self.value = self

        def set_text(self, text):
            self.content = text

    running_bridge.renpy._focused_widget = Input()
    reply = running_bridge.client.send_input(text="Alex", submit=True)

    assert reply["ok"] is True, reply
    assert reply["replaced"] is True
    assert reply["characters"] == 4
    assert running_bridge.renpy._focused_widget.content == "Alex"
    assert running_bridge.renpy._pygame_events == []
    assert "input_enter" in running_bridge.renpy._queued_events


def test_action_strings_name_setvariable_function_and_character(running_bridge):
    format_action = running_bridge.globs["_renforge_control_format_action"]

    class SetVariable:
        def __init__(self):
            self.field = "show_button"
            self.value = False

    assert format_action(SetVariable()) == 'SetVariable("show_button", False)'

    # Ren'Py mangles a common-library class named __MusicRoomPlay.
    mangled = type("_m1_00musicroom__MusicRoomPlay", (), {"filename": "audio/theme.mp3"})
    assert format_action(mangled()) == 'MusicRoomPlay("audio/theme.mp3")'

    def GoTo():
        pass

    class Function:
        def __init__(self, callable, args=(), kwargs=None):
            self.callable = callable
            self.args = args
            self.kwargs = {} if kwargs is None else kwargs

    assert format_action(Function(GoTo, kwargs={"place": "harbor"})) == (
        'Function(GoTo, place="harbor")'
    )
    assert format_action(Function(GoTo, kwargs={"hard": False})) == (
        "Function(GoTo, hard=False)"
    )

    class Person:
        def __init__(self):
            self.name = "Guide"
            self.fileName = "guide"

    def StartTalk(person):
        pass

    assert format_action(Function(StartTalk, args=(Person(),))) == (
        'Function(StartTalk, "guide")'
    )

    class IfAction:
        def __init__(self, true):
            self.true = true

    IfAction.__name__ = "If"
    assert format_action(IfAction(Function(GoTo, kwargs={"place": "harbor"}))) == (
        'Function(GoTo, place="harbor")'
    )

    class SetDict:
        def __init__(self):
            self.dict = {}
            self.key = "flag"
            self.value = True

    assert format_action(SetDict()) == 'SetDict("flag", True)'

    class ToggleDict:
        def __init__(self):
            self.dict = {}
            self.key = "flag"
            self.true_value = True
            self.false_value = False

    assert format_action(ToggleDict()) == 'ToggleDict("flag", True, False)'

    class SensitiveIf:
        def __init__(self, expression):
            self.expression = expression

    assert format_action(SensitiveIf(SetVariable())) == 'SetVariable("show_button", False)'

    long_url = "https://example.test/" + ("a" * 220)

    class OpenURL:
        def __init__(self, url):
            self.url = url

    quoted = format_action(OpenURL(long_url))
    assert quoted.startswith('OpenURL("https://example.test/')
    assert quoted.endswith('...")')
    assert len(quoted) == len('OpenURL("")') + 200


def test_send_input_text_posts_textinput_per_character_and_submits(running_bridge):
    running_bridge.renpy._focused_widget = _FakeInput()

    reply = running_bridge.client.send_input(text="Alex", submit=True)

    assert reply == {
        "ok": True,
        "mode": "text",
        "characters": 4,
        "submitted": True,
    }
    assert [event.text for event in running_bridge.renpy._pygame_events] == list("Alex")
    assert all(event.type == 1 for event in running_bridge.renpy._pygame_events)
    assert "input_enter" in running_bridge.renpy._queued_events


def test_send_input_text_reports_missing_focused_input(running_bridge):
    reply = running_bridge.client.send_input(text="Alex")

    assert reply["ok"] is False
    assert "focused Ren'Py Input" in reply["error"]
    assert running_bridge.renpy._pygame_events == []


def test_send_input_text_focuses_visible_input_when_engine_has_no_current_focus(running_bridge):
    input_focus = _FakeFocus(None, 10, 10, 200, 30)
    input_focus.widget = _FakeInput()
    running_bridge.renpy.display.focus.focus_list.append(input_focus)
    running_bridge.renpy.display.focus.change_focus = lambda focus: setattr(
        running_bridge.renpy, "_focused_widget", focus.widget
    )

    reply = running_bridge.client.send_input(text="Alex", submit=True)

    assert reply == {
        "ok": True,
        "mode": "text",
        "characters": 4,
        "submitted": True,
    }
    assert [event.text for event in running_bridge.renpy._pygame_events] == list("Alex")
    assert "input_enter" in running_bridge.renpy._queued_events


def test_send_input_text_force_focuses_active_input_screen_widget(running_bridge):
    input_widget = _FakeInput()
    running_bridge.renpy.get_screen = lambda name: (
        types.SimpleNamespace(widgets={"input": input_widget}) if name == "input" else None
    )
    running_bridge.renpy.display.focus.force_focus = lambda widget: setattr(
        running_bridge.renpy, "_focused_widget", widget
    )

    reply = running_bridge.client.send_input(text="Alex", submit=True)

    assert reply == {
        "ok": True,
        "mode": "text",
        "characters": 4,
        "submitted": True,
    }
    assert [event.text for event in running_bridge.renpy._pygame_events] == list("Alex")
    assert "input_enter" in running_bridge.renpy._queued_events


def test_send_input_named_key_uses_readable_keymap_and_direct_pair(running_bridge):
    semantic = running_bridge.client.send_input(key="pageup")
    direct = running_bridge.client.send_input(key="f1")

    assert semantic == {"ok": True, "mode": "key", "key": "pageup", "event": "rollback"}
    assert running_bridge.renpy._queued_events[-1] == ["rollback", "viewport_pageup"]
    assert direct == {"ok": True, "mode": "key", "key": "f1", "keycode": 101}
    assert [(event.type, event.key) for event in running_bridge.renpy._pygame_events] == [
        (2, 101),
        (3, 101),
    ]


def test_send_input_unknown_key_is_explicit(running_bridge):
    reply = running_bridge.client.send_input(key="not-a-real-key")

    assert reply["ok"] is False
    assert "unknown key" in reply["error"]
    assert "pageup" in reply["error"]


def test_send_input_scroll_posts_logical_wheel_event(running_bridge):
    reply = running_bridge.client.send_input(
        scroll={"x": 123, "y": 456, "direction": "down"}
    )

    assert reply == {
        "ok": True,
        "mode": "scroll",
        "x": 123,
        "y": 456,
        "direction": "down",
        "amount": 1,
    }
    event = running_bridge.renpy._pygame_events[-1]
    assert event.type == 4
    assert event.button == 5
    assert event.pos == (123, 456)


def test_send_input_drag_posts_real_mouse_event_sequence(running_bridge):
    points = [[100, 200], [150, 200], [150, 240]]
    reply = running_bridge.client.send_input(
        drag={"points": points, "button": 3, "coordinate_space": "logical"}
    )

    assert reply == {"ok": True, "mode": "drag", "points": points, "button": 3}
    events = running_bridge.renpy._pygame_events
    assert [event.type for event in events] == [4, 6, 6, 5]
    assert events[0].button == 3
    assert events[0].pos == (100, 200)
    assert events[1].pos == (150, 200)
    assert events[1].rel == (50, 0)
    assert events[1].buttons == (0, 0, 1)
    assert events[2].pos == (150, 240)
    assert events[2].rel == (0, 40)
    assert events[2].buttons == (0, 0, 1)
    assert events[3].button == 3
    assert events[3].pos == (150, 240)
    assert running_bridge.renpy.display.interface.mouse_focused is True


def test_send_input_drag_validates_exclusive_and_non_empty_points(running_bridge):
    mixed = running_bridge.client.send_input(
        text="nope",
        drag={"points": [[1, 2], [3, 4]]},
    )
    empty = running_bridge.client.send_input(drag={"points": []})

    assert mixed["ok"] is False
    assert "exactly one" in mixed["error"]
    assert empty["ok"] is False
    assert "non-empty" in empty["error"]
    assert running_bridge.renpy._pygame_events == []


def test_poll_events_captures_labels_and_say_lines(running_bridge):
    config = running_bridge.renpy.config
    # Fire Ren'Py's registered callbacks the way the engine would.
    for cb in config.label_callbacks:
        cb("chapter1", False)
    for cb in config.all_character_callbacks:
        cb("begin", what="Hello there.")
        cb("show", what="Hello there.")  # duplicate line must not double-record

    reply = running_bridge.client.poll_events()
    kinds = [(e["type"], e.get("label") or e.get("what")) for e in reply["events"]]
    assert ("label", "chapter1") in kinds
    assert ("say", "Hello there.") in kinds
    assert sum(1 for e in reply["events"] if e["type"] == "say") == 1

    # `since=cursor` returns only newer events.
    assert running_bridge.client.poll_events(since=reply["cursor"])["events"] == []


def test_list_choices_reads_renpy_85_tts_raw_signature(running_bridge):
    """Ren'Py 8.5 requires ``_tts_all(raw: bool)``; no-arg calls must not blank text."""

    class RawOnlyWidget:
        def __init__(self, text):
            self._text = text

        def _tts_all(self, raw):
            if not isinstance(raw, bool):
                raise TypeError("raw must be bool")
            return self._text

    focus_list = running_bridge.renpy.display.focus.focus_list
    # Replace the first real choice widget with an 8.5-style TTS surface.
    focus_list[1].widget = RawOnlyWidget("Lantern path")
    texts = [c["text"] for c in running_bridge.client.list_choices()]
    assert "Lantern path" in texts


def test_list_choices_enumerates_focusable_text(running_bridge):
    texts = [c["text"] for c in running_bridge.client.list_choices()]
    assert texts == ["Alpha choice", "Beta choice", "Load icon"]  # the default focus is skipped


def test_list_choices_schema_is_unchanged_when_menu_items_are_active(running_bridge):
    focus_list = running_bridge.renpy.display.focus.focus_list
    focus_list[1].screen_name = "story_menu"
    focus_list[2].screen_name = "story_menu"
    running_bridge.renpy.get_screen = lambda _name: types.SimpleNamespace(
        scope={
            "items": [
                _menu_entry("Alpha choice", object()),
                _menu_entry("Beta choice", object()),
            ]
        }
    )

    assert running_bridge.client.list_choices() == [
        {"index": 0, "text": "Alpha choice", "screen": "story_menu"},
        {"index": 1, "text": "Beta choice", "screen": "story_menu"},
        {"index": 2, "text": "Load icon", "screen": None},
    ]


def test_list_menu_choices_returns_only_items_from_their_active_screen(running_bridge):
    focus_list = running_bridge.renpy.display.focus.focus_list
    focus_list[1].screen_name = "story_menu"
    focus_list[2].screen_name = "story_menu"
    focus_list[3].screen_name = "hud"
    focus_list[3].widget._text = "Alpha choice"

    menu_items = [
        _menu_entry("Alpha choice", object()),
        _menu_entry("Beta choice", object()),
        _menu_entry("Narrator caption", None),
    ]
    screens = {
        "story_menu": types.SimpleNamespace(screen_name=("story_menu", None), scope={"items": menu_items}),
        # The HUD visibly repeats a story caption but has no menu items.
        # A single unioned caption set would falsely classify that HUD control.
        "hud": types.SimpleNamespace(scope={}),
    }
    running_bridge.renpy.get_screen = screens.get
    focus_list[1].screen = screens["story_menu"]
    focus_list[2].screen = screens["story_menu"]
    focus_list[1].widget.clicked = menu_items[0].action
    focus_list[2].widget.clicked = menu_items[1].action

    assert running_bridge.client.list_menu_choices() == [
        {"index": 0, "text": "Alpha choice", "screen": "story_menu"},
        {"index": 1, "text": "Beta choice", "screen": "story_menu"},
    ]


def _items_screen(running_bridge, screen_name, items):
    """Two focused buttons on ``screen_name`` whose actions are those of the first two ``items``."""
    focus_list = running_bridge.renpy.display.focus.focus_list
    screen = types.SimpleNamespace(screen_name=(screen_name, None), scope={"items": items})
    running_bridge.renpy.get_screen = {screen_name: screen}.get
    for focus, item in zip(focus_list[1:3], items):
        focus.screen_name = screen_name
        focus.screen = screen
        focus.widget.clicked = item.action
    return screen


def test_a_game_screen_with_its_own_items_is_not_a_menu(running_bridge):
    """``textbutton item.caption action item.action`` over a game's inventory: no engine menu is up."""
    items = [types.SimpleNamespace(caption=caption, action=object())
             for caption in ("Alpha choice", "Beta choice", "Potion")]
    _items_screen(running_bridge, "inventory", items)
    client = running_bridge.client

    assert client.list_menu_choices() == []
    elements = client.list_ui_elements()
    assert "Potion" not in [element.get("text") for element in elements]
    assert not [element for element in elements if "/item/" in str(element.get("control_id"))]
    pairs, _truncated = running_bridge.globs["_renforge_control_focus_pairs"]()
    assert [record.get("menu_index") for _focus, record in pairs if record.get("screen") == "inventory"] == [None, None]
    # The buttons stay ordinary controls that list_choices still reports.
    assert [choice["text"] for choice in client.list_choices()][:2] == ["Alpha choice", "Beta choice"]


@pytest.mark.parametrize("screen_name", ["choice", "story_menu", "nvl_choice"])
def test_an_engine_menu_is_listed_whatever_its_screen_is_called(running_bridge, screen_name):
    """renpy.display_menu's MenuEntry items count on ``choice``, a ``menu`` ``screen=`` and nvl_menu's screen."""
    items = [_menu_entry("Alpha choice", object()), _menu_entry("Beta choice", object())]
    _items_screen(running_bridge, screen_name, items)

    assert running_bridge.client.list_menu_choices() == [
        {"index": 0, "text": "Alpha choice", "screen": screen_name},
        {"index": 1, "text": "Beta choice", "screen": screen_name},
    ]


def test_an_engine_without_menu_entry_reads_captioned_items_as_before(running_bridge, monkeypatch):
    """No MenuEntry class to tell them apart: any item with a caption and an action is an entry."""
    monkeypatch.delattr(running_bridge.renpy.exports, "MenuEntry")
    items = [types.SimpleNamespace(caption=caption, action=object()) for caption in ("Alpha choice", "Beta choice")]
    _items_screen(running_bridge, "story_menu", items)

    assert [choice["text"] for choice in running_bridge.client.list_menu_choices()] == ["Alpha choice", "Beta choice"]


def test_a_menu_button_whose_action_is_nested_in_a_list_is_its_entry(running_bridge):
    """Ren'Py runs nested action lists, so ``action [[item.action]]`` selects the item."""
    focus_list = running_bridge.renpy.display.focus.focus_list
    menu_items = [
        _menu_entry("Alpha choice", object()),
        _menu_entry("Beta choice", object()),
    ]
    menu = types.SimpleNamespace(screen_name=("story_menu", None), scope={"items": menu_items})
    running_bridge.renpy.get_screen = {"story_menu": menu}.get
    for focus in focus_list[1:3]:
        focus.screen_name = "story_menu"
        focus.screen = menu
    focus_list[1].widget.clicked = menu_items[0].action
    focus_list[2].widget.clicked = [[object(), menu_items[1].action]]

    assert running_bridge.client.list_menu_choices() == [
        {"index": 0, "text": "Alpha choice", "screen": "story_menu"},
        {"index": 1, "text": "Beta choice", "screen": "story_menu"},
    ]


def test_a_menu_entry_with_no_focus_rectangle_is_listed_but_never_clicked(running_bridge):
    """A clipped entry: list_ui_elements names it; the pointer tools refuse it by name."""
    focus_list = running_bridge.renpy.display.focus.focus_list
    focus_list[1].screen_name = "story_menu"
    focus_list[2].screen_name = "story_menu"
    menu_items = [
        _menu_entry("Alpha choice", object()),
        _menu_entry("Beta choice", object()),
        # Clipped by its viewport: Ren'Py has no focus rectangle for it.
        _menu_entry("Gamma choice", object()),
    ]
    menu = types.SimpleNamespace(screen_name=("story_menu", None), scope={"items": menu_items})
    running_bridge.renpy.get_screen = {"story_menu": menu}.get
    focus_list[1].screen = menu
    focus_list[2].screen = menu
    focus_list[1].widget.clicked = menu_items[0].action
    focus_list[2].widget.clicked = menu_items[1].action
    client = running_bridge.client

    clipped = [item for item in client.list_ui_elements() if item.get("text") == "Gamma choice"]
    assert len(clipped) == 1 and clipped[0]["semantic"] is True and clipped[0]["bounds"] is None
    assert [choice["text"] for choice in client.list_menu_choices()] == ["Alpha choice", "Beta choice"]
    assert "Gamma choice" not in [choice["text"] for choice in client.list_choices()]
    assert client.request("select_choice", {"text": "Gamma choice", "index": None}) == {
        "ok": False, "error": "no choice matching 'Gamma choice'/None"}
    for command in ("click_element", "hover_element"):
        reply = client.request(command, {"id": clipped[0]["control_id"]})
        assert reply["ok"] is False and reply["error"] == "UI element has no pointer target", reply
    assert running_bridge.renpy._clicks == []


def test_select_choice_by_text_clicks_focus_center(running_bridge):
    reply = running_bridge.client.select_choice(text="Beta")
    assert reply["ok"] is True
    # Beta focus is at (10, 40) sized 100x20 -> center (60, 50).
    assert running_bridge.renpy._clicks[-1] == (1, 60, 50)
    # Unfocused Ren'Py windows zero click coords; select must re-enable mouse focus.
    assert running_bridge.renpy.display.interface.mouse_focused is True


def test_select_choice_by_index_resolves_text(running_bridge):
    reply = running_bridge.client.select_choice(index=0)
    assert reply["ok"] is True
    assert reply["text"] == "Alpha choice"


def test_select_choice_without_match_returns_error(running_bridge):
    reply = running_bridge.client.request("select_choice", {"text": "nope", "index": None})
    assert "error" in reply


def test_dispatch_mouse_click_delivers_down_and_up_to_focused_widget(running_bridge):
    globs = running_bridge.globs
    renpy = running_bridge.renpy
    pygame = globs["pygame"]
    seen = []

    class Focused:
        def event(self, event, x, y, st):
            seen.append((event, x, y, st))

    focus_module = renpy.display.focus
    original_get_focused = getattr(focus_module, "get_focused", None)
    original_mouse_handler = getattr(focus_module, "mouse_handler", None)
    focus_module.get_focused = lambda: Focused()
    focus_module.mouse_handler = lambda event, x, y, default: None
    try:
        assert globs["_renforge_dispatch_mouse_click"](60, 50) is True
    finally:
        if original_get_focused is None:
            delattr(focus_module, "get_focused")
        else:
            focus_module.get_focused = original_get_focused
        if original_mouse_handler is None:
            delattr(focus_module, "mouse_handler")
        else:
            focus_module.mouse_handler = original_mouse_handler

    down, up = seen[0][0], seen[1][0]
    assert [down.type, up.type] == [pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP]
    assert down.button == up.button == 1
    assert down.pos == up.pos == (60, 50)
    assert down.test is up.test is True
    assert [(item[1], item[2], item[3]) for item in seen] == [(60, 50, 0), (60, 50, 0)]


def test_dispatch_mouse_click_uses_focused_displayable_local_coordinates(running_bridge):
    globs = running_bridge.globs
    renpy = running_bridge.renpy
    seen = []

    class Focused:
        def event(self, event, x, y, st):
            seen.append((x, y, st))

    focused = Focused()
    focus_record = types.SimpleNamespace(widget=focused, x=40, y=30)
    focus_module = renpy.display.focus
    original_get_focused = getattr(focus_module, "get_focused", None)
    original_mouse_handler = getattr(focus_module, "mouse_handler", None)
    focus_module.focus_list.append(focus_record)
    focus_module.get_focused = lambda: focused
    focus_module.mouse_handler = lambda event, x, y, default: None
    try:
        assert globs["_renforge_dispatch_mouse_click"](70, 80) is True
    finally:
        focus_module.focus_list.remove(focus_record)
        if original_get_focused is None:
            delattr(focus_module, "get_focused")
        else:
            focus_module.get_focused = original_get_focused
        if original_mouse_handler is None:
            delattr(focus_module, "mouse_handler")
        else:
            focus_module.mouse_handler = original_mouse_handler

    assert seen == [(30, 50, 0), (30, 50, 0)]


def test_editor_reactivation_does_not_restore_a_previous_game_screen(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name, value in (
        ("RENFORGE_EDITOR_HOST", "127.0.0.1"),
        ("RENFORGE_EDITOR_PORT", "12345"),
        ("RENFORGE_EDITOR_TOKEN", "editor-token"),
        ("RENFORGE_EDITOR_PROTOCOL", "1"),
    ):
        monkeypatch.setenv(name, value)

    active_screens = {"page_a", "_renforge_editor_overlay"}
    shown_screens = []
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.session = {}
    renpy.get_screen = lambda name: object() if name in active_screens else None

    def show_screen(name, **_kwargs):
        shown_screens.append(name)
        active_screens.add(name)

    renpy.show_screen = show_screen
    renpy.hide_screen = lambda name, **_kwargs: active_screens.discard(name)

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    # The coordinator IO holds a queue and a socket; a revertable object would be pickled into saves.
    assert not issubclass(globs["_RenforgeEditorCoordinatorIO"], globs["object"])
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.screen = "page_a"
        state.editor_session_screen = "page_a"

        globs["_renforge_editor_exit"]()
        active_screens.discard("page_a")
        active_screens.add("page_b")
        assert globs["_renforge_editor_activate"]()["ok"] is True
        globs["_renforge_editor_periodic"]()

        assert "page_b" in active_screens
        assert "page_a" not in active_screens
        assert "page_a" not in shown_screens
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_periodic_restores_active_session_after_reload(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    active_screens = set()
    shown_screens = []
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.session = {}
    renpy.get_screen = lambda name: object() if name in active_screens else None

    def show_screen(name, **_kwargs):
        shown_screens.append(name)
        active_screens.add(name)

    renpy.show_screen = show_screen
    renpy.hide_screen = lambda name, **_kwargs: active_screens.discard(name)

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.screen = "page_a"
        state.editor_session_screen = "page_a"
        state.save_in_progress = True

        globs["_renforge_editor_periodic"]()

        assert shown_screens == ["page_a", "_renforge_editor_overlay"]
        assert active_screens == {"page_a", "_renforge_editor_overlay"}
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_periodic_finishes_pending_handshake_after_reload_slot_clears(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    active_screens = {"say", "_renforge_editor_overlay"}
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.session = {}
    renpy.get_screen = lambda name: object() if name in active_screens else None

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        submissions = []

        class Coordinator:
            def collect_nowait(self):
                return []

            def submit_host(self, command, payload, context=None):
                submissions.append((command, payload, context))
                return "handshake-request"

        coordinator = Coordinator()
        globs["_renforge_editor_ensure_coordinator"] = lambda: coordinator
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.editor_session_screen = "say"
        state.save_in_progress = True
        state.pending_transaction_id = "transaction-1"
        state.pending_reload_requested = True
        state.pending_reload_started = True
        state.script_generation = 0
        state.pending_handshake_generation = 1
        state.pending_reload_draw_generation = 0

        globs["_renforge_editor_periodic"]()
        globs["_renforge_editor_periodic"]()

        assert submissions == [
            (
                "reload_handshake",
                {"transaction_id": "transaction-1", "script_generation": 1},
                {"transaction_id": "transaction-1"},
            )
        ]
        assert state.script_generation == 1
        assert state.pending_handshake_sent is True
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_periodic_restores_handshake_after_saved_state(
    running_bridge, monkeypatch, tmp_path
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.config.basedir = str(tmp_path)
    renpy.session = {}
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.get_screen = lambda _name: None
    renpy.show_screen = lambda _name, **_kwargs: None
    handoff = tmp_path / ".renforge_handshake_state.json"
    handoff.write_text(
        json.dumps(
            {
                "pending_handshake_generation": 1,
                "pending_transaction_id": "transaction-1",
                "pending_operation": "commit",
                "pending_commit_is_say_style_position": True,
                "editor_session_screen": "say",
                "attestation_screen": "say",
                "attestation_screen_kwargs": {
                    "who": "Test",
                    "what": "Test dialogue",
                },
            }
        ),
        encoding="utf-8",
    )

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        assert state.pending_handshake_generation is None

        globs["_renforge_editor_after_load"]()
        assert handoff.exists()
        state.pending_reload_started = True
        globs["_renforge_editor_periodic"]()

        assert state.script_generation == 1
        assert state.pending_handshake_generation == 1
        assert state.pending_transaction_id == "transaction-1"
        assert state.pending_commit_is_say_style_position is True
        assert state.pending_attestation_screen == "say"
        assert state.pending_attestation_screen_kwargs == {
            "who": "Test",
            "what": "Test dialogue",
        }
        assert state.active is True
        assert not handoff.exists()
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_jump_removes_dialogue_screens_before_control_transfer(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    active_screens = {"say", "quick_menu", "_renforge_editor_overlay"}
    pending_hides = set()
    hide_calls = []
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.get_screen = lambda name: object() if name in active_screens else None
    renpy.show_screen = lambda name, **_kwargs: active_screens.add(name)

    def hide_screen(name, immediately=False, **_kwargs):
        hide_calls.append((name, immediately))
        if immediately:
            active_screens.discard(name)
        else:
            pending_hides.add(name)

    class JumpSignal(Exception):
        pass

    def jump(label):
        if "say" in pending_hides:
            raise TypeError("missing a required argument: 'who'")
        raise JumpSignal(label)

    renpy.hide_screen = hide_screen
    renpy.jump = jump

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        with pytest.raises(JumpSignal, match="village"):
            globs["_renforge_editor_jump_to"]("village")

        assert hide_calls == [("say", True)]
        assert "say" not in active_screens
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_exit_reverts_unsaved_previews_before_clearing_state(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    active_screens = {"page_a", "_renforge_editor_overlay"}
    shown_screens = []
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.get_screen = lambda name: object() if name in active_screens else None

    def show_screen(name, **kwargs):
        shown_screens.append((name, kwargs))
        active_screens.add(name)

    renpy.show_screen = show_screen
    renpy.hide_screen = lambda name, **_kwargs: active_screens.discard(name)

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.screen = "page_a"
        state.editor_session_screen = "page_a"
        state.targets["target"] = {
            "screen": "page_a",
            "widget_id": "choice",
            "runtime_baseline": [100, 200],
            "source_position": [100, 200],
            "position": [140, 230],
            "dirty": True,
        }

        result = globs["_renforge_editor_exit"]()

        assert result == {"ok": True, "active": False}
        assert shown_screens == [("page_a", {"_layer": "screens"})]
        assert state.targets == {}
        assert state.history_entries == []
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_exit_during_save_preserves_transaction_state(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    active_screens = {"page_a", "_renforge_editor_overlay"}
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.get_screen = lambda name: object() if name in active_screens else None
    renpy.show_screen = lambda name, **_kwargs: active_screens.add(name)
    renpy.hide_screen = lambda name, **_kwargs: active_screens.discard(name)

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.screen = "page_a"
        state.editor_session_screen = "page_a"
        state.save_in_progress = True
        state.pending_transaction_id = "transaction-1"
        state.pending_commit_request_id = 41
        state.pending_reload_requested = True
        state.pending_handshake_generation = 7

        globs["pygame"].K_ESCAPE = 27
        result = globs["_renforge_editor_h_key"]({"key": "escape"})

        assert result == {"ok": False, "error": "SAVE_IN_PROGRESS", "active": True}
        assert state.active is True
        assert state.screen == "page_a"
        assert state.editor_session_screen == "page_a"
        assert state.save_in_progress is True
        assert state.pending_transaction_id == "transaction-1"
        assert state.pending_commit_request_id == 41
        assert state.pending_reload_requested is True
        assert state.pending_handshake_generation == 7
        assert "_renforge_editor_overlay" in active_screens
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_say_dialogue_preview_keeps_screen_and_style_coordinates_distinct(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    shown = []
    renpy.get_screen = lambda _name: types.SimpleNamespace(
        scope={"who": None, "what": "Test dialogue for RenForge #81"}
    )
    renpy.show_screen = lambda name, **kwargs: shown.append((name, kwargs))

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.selected_screen = "say"
        state.selected_widget_id = "what"
        state.selected_target_key = "say.what"
        state.selected_lock_reason = None
        state.selected_rect = [268, 585, 346, 27]
        state.preview_position = [268, 585]
        state.targets["say.what"] = {
            "analysis_id": "analysis-say-what",
            "source_key": {
                "relative_path": "screens.rpy",
                "line": 110,
                "position_mode": "style_gui_dialogue",
            },
            "capabilities": {"move": True},
            "screen": "say",
            "widget_id": "what",
            "runtime_baseline": [268, 585],
            "source_position": [268, 50],
            "position": [268, 585],
            "dirty": False,
        }

        preview = globs["_renforge_editor_apply_preview"](
            288,
            615,
            shift=False,
            allow_snap=False,
            record=False,
        )
        intents = globs["_renforge_editor_collect_intents"]()

        assert preview["method"] == "style_widget_override"
        assert state.selected_rect[:2] == [288, 615]
        assert shown[-1] == (
            "say",
            {
                "_layer": "screens",
                "_widget_properties": {"what": {"xpos": 288, "ypos": 80}},
                "who": None,
                "what": "Test dialogue for RenForge #81",
            },
        )
        assert [(intent["x"], intent["y"]) for intent in intents] == [(288, 80)]
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_product_redo_reverses_the_committed_undo_transaction(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        submissions = []

        class Coordinator:
            def submit_host(self, command, payload, context=None):
                submissions.append((command, payload, context))
                return "redo-request"

        state = globs["_renforge_editor_state"]()
        state.last_undone_transaction_id = "undo-transaction"
        globs["_renforge_editor_ensure_coordinator"] = lambda: Coordinator()

        assert globs["_renforge_editor_can_redo"]() is True
        result = globs["_renforge_editor_redo"]()

        assert result == {
            "ok": True,
            "request_id": "redo-request",
            "transaction_id": "undo-transaction",
            "kind": "product_redo",
        }
        assert submissions == [
            (
                "undo_commit",
                {"transaction_id": "undo-transaction"},
                {
                    "command": "undo_commit",
                    "operation": "redo_commit",
                    "transaction_id": "undo-transaction",
                },
            )
        ]
        assert state.pending_operation == "redo_commit"
        assert state.save_in_progress is True
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_mouse_up_applies_final_drag_position_without_motion(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    pygame = globs["pygame"]
    screen_name = "drag_target_screen"
    baseline = [320, 220]

    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    ScreenDisplayable = type("ScreenDisplayable", (), {})
    Text = type("Text", (), {})
    screen = ScreenDisplayable()
    widget = Text()
    widget._location = ("game/screens.rpy", 12)
    screen.children = [widget]
    screen.widgets = {"drag_target": widget}
    focus = _FakeFocus("Drag target", baseline[0], baseline[1], 120, 60, widget=widget)
    focus.screen_name = screen_name
    renpy.display.focus.focus_list[:] = [focus]
    renpy.display.screen = types.SimpleNamespace(
        get_screen=lambda name: screen if name == screen_name else None
    )
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.show_screen = lambda *args, **kwargs: None

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        center = [baseline[0] + focus.w // 2, baseline[1] + focus.h // 2]
        selected = globs["_renforge_editor_h_select"]({"x": center[0], "y": center[1]})
        runtime_key = selected["observation"]["runtime_key"]
        target_key = globs["_renforge_editor_target_key"](runtime_key)
        state.targets[target_key] = {
            "analysis_id": "analysis-drag-target",
            "source_key": {"relative_path": "screens.rpy", "line": 12},
            "capabilities": {"move": True, "resize": False},
            "screen": screen_name,
            "widget_id": "drag_target",
            "runtime_baseline": list(baseline),
            "source_position": list(baseline),
            "position": list(baseline),
            "dirty": False,
        }
        analyzed = globs["_renforge_editor_h_select"](
            {"x": center[0], "y": center[1]}
        )
        assert analyzed["ok"] is True
        assert state.preview_position == baseline
        assert state.current_capabilities == {"move": True, "resize": False}

        down = pygame.event.Event(
            pygame.MOUSEBUTTONDOWN,
            {
                "button": 1,
                # SDL reports physical Retina pixels while Displayable.event
                # receives Ren'Py's already-normalized logical coordinates.
                "pos": (center[0] * 2, center[1] * 2),
                "mod": pygame.KMOD_NONE,
            },
        )
        up = pygame.event.Event(
            pygame.MOUSEBUTTONUP,
            {
                "button": 1,
                "pos": ((center[0] + 40) * 2, (center[1] + 30) * 2),
                "mod": pygame.KMOD_NONE,
            },
        )
        with pytest.raises(renpy.IgnoreEvent):
            globs["_renforge_editor_handle_event"](down, center[0], center[1], 0.0)
        with pytest.raises(renpy.IgnoreEvent):
            globs["_renforge_editor_handle_event"](
                up, center[0] + 40, center[1] + 30, 0.0
            )

        assert state.preview_position[0] == pytest.approx(baseline[0] + 40, abs=1)
        assert state.preview_position[1] == pytest.approx(baseline[1] + 30, abs=1)
        assert state.targets[state.selected_target_key]["dirty"] is True
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_drag_feedback_separates_distance_from_bounded_snap_guide(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.show_screen = lambda *args, **kwargs: None
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.drag_active = True
        state.drag_start_position = [100, 200]
        state.drag_offset = [10, 10]
        state.pointer = [111, 211]
        state.selected_original_position = [100, 200]
        state.preview_position = [100, 200]
        state.selected_rect = [100, 200, 40, 20]
        state.snap_candidates_x = [
            {"anchor": 120, "rect": [120, 260, 40, 40]}
        ]
        state.snap_candidates_y = []

        measurement = globs["_renforge_editor_measure_snapshot"]()
        snapped_x, snapped_y, detail = globs["_renforge_editor_apply_snap"](
            81, 200, False
        )
        guide = globs["_renforge_editor_guide_snapshot"]()
        held_x, held_y, held_detail = globs["_renforge_editor_apply_snap"](
            84, 210, False
        )
        held_guide = globs["_renforge_editor_guide_snapshot"]()
        globs["_renforge_editor_apply_snap"](84, 210, True)
        state.snap_candidates_x = []
        state.snap_candidates_y = [
            {"anchor": 230, "rect": [300, 230, 50, 40]}
        ]
        y_snapped_x, y_snapped_y, y_detail = globs[
            "_renforge_editor_apply_snap"
        ](100, 211, False)
        horizontal_guide = globs["_renforge_editor_guide_snapshot"]()

        assert measurement == {"dx": 1, "dy": 1}
        assert (snapped_x, snapped_y) == (80, 200)
        assert detail == {"snapped_x": True, "snapped_y": False}
        assert guide == {
            "line_x": [120, 200, 100],
            "line_y": None,
        }
        assert (held_x, held_y) == (80, 210)
        assert held_detail == {"snapped_x": True, "snapped_y": False}
        assert held_guide == {
            "line_x": [120, 210, 90],
            "line_y": None,
        }
        assert (y_snapped_x, y_snapped_y) == (100, 210)
        assert y_detail == {"snapped_x": False, "snapped_y": True}
        assert horizontal_guide == {
            "line_x": None,
            "line_y": [100, 230, 250],
        }
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_drag_deduplicates_target_rebuild_but_refreshes_measurement(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    show_calls = []
    renpy.show_screen = lambda *args, **kwargs: show_calls.append((args, kwargs))
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.drag_active = True
        state.selected_screen = "drag_target_screen"
        state.selected_widget_id = "drag_target"
        state.selected_target_key = "target"
        state.selected_lock_reason = None
        state.selected_original_position = [100, 200]
        state.selected_source_position = [100, 200]
        state.selected_rect = [100, 200, 40, 20]
        state.preview_position = [100, 200]
        state.targets["target"] = {
            "screen": "drag_target_screen",
            "widget_id": "drag_target",
            "runtime_baseline": [100, 200],
            "source_position": [100, 200],
            "position": [100, 200],
            "dirty": False,
        }

        first = globs["_renforge_editor_apply_preview"](
            101, 200, allow_snap=False
        )
        restart_count = len(
            [item for item in renpy._invoked if item == ("restart_interaction",)]
        )
        second = globs["_renforge_editor_apply_preview"](
            101, 200, allow_snap=False
        )

        assert first["ok"] is True
        assert second["ok"] is True
        assert len(show_calls) == 1
        assert len(
            [item for item in renpy._invoked if item == ("restart_interaction",)]
        ) == restart_count + 1
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_motion_applies_preview_immediately(running_bridge, monkeypatch):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    pygame = globs["pygame"]
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    show_calls = []
    renpy.show_screen = lambda *args, **kwargs: show_calls.append((args, kwargs))
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.drag_active = True
        state.drag_offset = [10, 10]
        state.drag_start_position = [100, 200]
        state.selected_screen = "drag_target_screen"
        state.selected_widget_id = "drag_target"
        state.selected_target_key = "target"
        state.selected_lock_reason = None
        state.selected_original_position = [100, 200]
        state.selected_source_position = [100, 200]
        state.selected_rect = [100, 200, 40, 20]
        state.preview_position = [100, 200]
        state.snap_candidates_x = []
        state.snap_candidates_y = []
        state.targets["target"] = {
            "screen": "drag_target_screen",
            "widget_id": "drag_target",
            "runtime_baseline": [100, 200],
            "source_position": [100, 200],
            "position": [100, 200],
            "dirty": False,
        }

        motion = pygame.event.Event(
            pygame.MOUSEMOTION,
            {"pos": (111, 210), "rel": (1, 0), "buttons": (1, 0, 0)},
        )
        with pytest.raises(renpy.IgnoreEvent):
            globs["_renforge_editor_handle_event"](motion, 111, 210, 0.0)

        assert state.preview_position == [101, 200]
        assert len(show_calls) == 1

        up = pygame.event.Event(
            pygame.MOUSEBUTTONUP,
            {
                "button": 1,
                "pos": (113, 213),
                "x": 113,
                "y": 213,
                "touch": False,
                "test": True,
                "mod": 0,
            },
        )
        with pytest.raises(renpy.IgnoreEvent):
            globs["_renforge_editor_handle_event"](up, 113, 213, 0.0)
        assert state.drag_active is False
        assert state.preview_position == [103, 203]
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_task0_drag_uses_displayable_event_path(running_bridge, monkeypatch):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    pygame = globs["pygame"]
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.show_screen = lambda *args, **kwargs: None
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.preview_position = [100, 200]
        event_types = []

        def handle_event(event, x, y, st):
            event_types.append(event.type)
            if event.type == pygame.MOUSEBUTTONDOWN:
                state.drag_active = True
            elif event.type == pygame.MOUSEMOTION:
                state.preview_position = [int(x), int(y)]
            elif event.type == pygame.MOUSEBUTTONUP:
                state.drag_active = False
            raise renpy.IgnoreEvent()

        globs["_renforge_editor_handle_event"] = handle_event
        globs["_renforge_editor_apply_drag_from_pointer"] = (
            lambda x, y, shift: {
                "ok": True,
                "preview_position": [int(x), int(y)],
            }
        )

        reply = globs["_renforge_editor_h_drag"](
            {"points": [[100, 200], [120, 200], [130, 210]]}
        )

        assert reply["ok"] is True
        assert event_types == [
            pygame.MOUSEBUTTONDOWN,
            pygame.MOUSEMOTION,
            pygame.MOUSEMOTION,
            pygame.MOUSEBUTTONUP,
        ]
        assert reply["preview_before_mouse_up"] == [130, 210]
        assert reply["drag_active_before_mouse_up"] is True
        assert state.drag_active is False
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_coordinator_survives_missing_global_queue(running_bridge, monkeypatch):
    renpy = running_bridge.renpy
    globs = dict(running_bridge.globs)
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.show_screen = lambda *args, **kwargs: None
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        coordinator = globs["_renforge_editor_ensure_coordinator"]()
        saved_queue = globs.get("queue")
        globs.pop("queue", None)
        try:
            # Force the Empty path that crashed after reload before any submit.
            time.sleep(0.15)
            assert coordinator.thread.is_alive()
        finally:
            if saved_queue is not None:
                globs["queue"] = saved_queue
        request_id = coordinator.submit({"probe": True})
        deadline = time.time() + 1.0
        collected = []
        while time.time() < deadline:
            collected = coordinator.collect_nowait()
            if collected:
                break
            time.sleep(0.02)
        assert coordinator.thread.is_alive()
        assert any(item.get("request_id") == request_id for item in collected)
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_coordinator_collect_returns_result_already_applied_by_periodic(
    running_bridge, monkeypatch
):
    """Collect by request_id must survive the overlay periodic drain.

    `editor_task0_coordinator_collect` and `_renforge_editor_periodic` both call
    `_renforge_editor_apply_coordinator_results()`. The live task0 suite submits
    an echo and polls collect; if periodic wins the race, a collect that only
    returns this-tick applies stays empty until the 20s timeout.
    """
    renpy = running_bridge.renpy
    globs = dict(running_bridge.globs)
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    active_screens = {"page_a", "_renforge_editor_overlay"}
    shown_screens = []
    renpy.session = {}
    renpy.get_screen = lambda name: object() if name in active_screens else None

    def show_screen(name, **_kwargs):
        shown_screens.append(name)
        active_screens.add(name)

    renpy.show_screen = show_screen
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.editor_session_screen = "page_a"
        state.main_thread_id = threading.get_ident()
        queued = globs["_renforge_editor_h_coordinator_submit"]({"observation": {"probe": True}})
        request_id = queued["request_id"]
        coordinator = globs["_renforge_editor_ensure_coordinator"]()
        deadline = time.time() + 1.0
        while time.time() < deadline:
            if coordinator.results.qsize() > 0:
                break
            time.sleep(0.01)
        else:
            raise AssertionError("echo result never reached the coordinator queue")

        globs["_renforge_editor_periodic"]()
        assert shown_screens == []
        assert state.coordinator_applied
        assert state.coordinator_applied[-1]["request_id"] == request_id

        this_tick = globs["_renforge_editor_h_coordinator_collect"]({})
        assert this_tick["applied"] == []

        collected = globs["_renforge_editor_h_coordinator_collect"]({"request_id": request_id})
        matching = [item for item in collected["applied"] if item.get("request_id") == request_id]
        assert matching
        applied = matching[-1]
        assert applied["worker_thread_id"] != applied["applied_thread_id"]
        assert applied["applied_thread_id"] == queued["main_thread_id"]
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_dispatch_mouse_click_delivers_up_after_down_is_ignored(running_bridge):
    globs = running_bridge.globs
    renpy = running_bridge.renpy
    pygame = globs["pygame"]
    seen = []

    class FakeIgnoreEvent(Exception):
        pass

    class Focused:
        def event(self, event, x, y, st):
            seen.append(event.type)
            if event.type == pygame.MOUSEBUTTONDOWN:
                raise FakeIgnoreEvent()

    focus_module = renpy.display.focus
    original_core_module = getattr(renpy.display, "core", None)
    core_module = original_core_module or types.SimpleNamespace()
    renpy.display.core = core_module
    original_get_focused = getattr(focus_module, "get_focused", None)
    original_mouse_handler = getattr(focus_module, "mouse_handler", None)
    original_ignore_event = getattr(core_module, "IgnoreEvent", None)
    focus_module.get_focused = lambda: Focused()
    focus_module.mouse_handler = lambda event, x, y, default: None
    core_module.IgnoreEvent = FakeIgnoreEvent
    try:
        assert globs["_renforge_dispatch_mouse_click"](22, 33) is True
    finally:
        if original_get_focused is None:
            delattr(focus_module, "get_focused")
        else:
            focus_module.get_focused = original_get_focused
        if original_mouse_handler is None:
            delattr(focus_module, "mouse_handler")
        else:
            focus_module.mouse_handler = original_mouse_handler
        if original_ignore_event is None:
            delattr(core_module, "IgnoreEvent")
        else:
            core_module.IgnoreEvent = original_ignore_event
        if original_core_module is None:
            delattr(renpy.display, "core")

    assert seen == [pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP]


def test_click_pointer_delivers_up_before_propagating_end_interaction(running_bridge):
    globs = running_bridge.globs
    renpy = running_bridge.renpy
    pygame = globs["pygame"]
    seen = []

    class FakeEndInteraction(Exception):
        def __init__(self, value):
            super().__init__(value)
            self.value = value

    class Focused:
        def event(self, event, x, y, st):
            seen.append(event.type)
            if event.type == pygame.MOUSEBUTTONDOWN:
                return "branch-result"
            return None

    def _end_interaction(value):
        raise FakeEndInteraction(value)

    focus_module = renpy.display.focus
    original_core_module = getattr(renpy.display, "core", None)
    core_module = original_core_module or types.SimpleNamespace()
    renpy.display.core = core_module
    original_get_focused = getattr(focus_module, "get_focused", None)
    original_mouse_handler = getattr(focus_module, "mouse_handler", None)
    original_end_interaction_class = getattr(core_module, "EndInteraction", None)
    original_end_interaction = getattr(renpy, "end_interaction", None)
    focus_module.get_focused = lambda: Focused()
    focus_module.mouse_handler = lambda event, x, y, default: None
    core_module.EndInteraction = FakeEndInteraction
    renpy.end_interaction = _end_interaction
    renpy.test.testmouse.mouse_pos = (91, 92)
    renpy.test.testmouse.mouse_buttons = [True, False, False]

    try:
        with pytest.raises(FakeEndInteraction) as raised:
            globs["_renforge_click_pointer"](44, 55)
    finally:
        if original_get_focused is None:
            delattr(focus_module, "get_focused")
        else:
            focus_module.get_focused = original_get_focused
        if original_mouse_handler is None:
            delattr(focus_module, "mouse_handler")
        else:
            focus_module.mouse_handler = original_mouse_handler
        if original_end_interaction_class is None:
            delattr(core_module, "EndInteraction")
        else:
            core_module.EndInteraction = original_end_interaction_class
        if original_end_interaction is None:
            delattr(renpy, "end_interaction")
        else:
            renpy.end_interaction = original_end_interaction
        if original_core_module is None:
            delattr(renpy.display, "core")

    assert raised.value.value == "branch-result"
    assert seen == [pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP]
    assert renpy.test.testmouse.mouse_pos is None
    assert renpy.test.testmouse.mouse_buttons == [False, False, False]


def test_click_at_preserves_reply_metadata_when_interaction_ends(running_bridge):
    globs = running_bridge.globs
    renpy = running_bridge.renpy
    pygame = globs["pygame"]

    class FakeEndInteraction(Exception):
        pass

    class Focused:
        def event(self, event, x, y, st):
            if event.type == pygame.MOUSEBUTTONUP:
                return "next-screen"
            return None

    def _end_interaction(value):
        raise FakeEndInteraction(value)

    focus_module = renpy.display.focus
    original_core_module = getattr(renpy.display, "core", None)
    core_module = original_core_module or types.SimpleNamespace()
    renpy.display.core = core_module
    original_get_focused = getattr(focus_module, "get_focused", None)
    original_mouse_handler = getattr(focus_module, "mouse_handler", None)
    original_end_interaction_class = getattr(core_module, "EndInteraction", None)
    original_end_interaction = getattr(renpy, "end_interaction", None)
    focus_module.get_focused = lambda: Focused()
    focus_module.mouse_handler = lambda event, x, y, default: None
    core_module.EndInteraction = FakeEndInteraction
    renpy.end_interaction = _end_interaction

    try:
        with pytest.raises(FakeEndInteraction) as raised:
            globs["_renforge_h_click_at"]({"x": 44, "y": 55})
    finally:
        if original_get_focused is None:
            delattr(focus_module, "get_focused")
        else:
            focus_module.get_focused = original_get_focused
        if original_mouse_handler is None:
            delattr(focus_module, "mouse_handler")
        else:
            focus_module.mouse_handler = original_mouse_handler
        if original_end_interaction_class is None:
            delattr(core_module, "EndInteraction")
        else:
            core_module.EndInteraction = original_end_interaction_class
        if original_end_interaction is None:
            delattr(renpy, "end_interaction")
        else:
            renpy.end_interaction = original_end_interaction
        if original_core_module is None:
            delattr(renpy.display, "core")

    assert getattr(raised.value, "renforge_result", None) == {
        "ok": True,
        "x": 44,
        "y": 55,
        "coordinate_space": "logical",
    }


def test_click_element_preserves_action_metadata_when_interaction_ends(running_bridge):
    globs = running_bridge.globs
    renpy = running_bridge.renpy
    pygame = globs["pygame"]
    target = running_bridge.client.list_ui_elements()[1]
    focus, element, error = globs["_renforge_resolve_ui_element"](
        {"id": target["id"]}, "click_element"
    )
    assert error is None

    class FakeEndInteraction(Exception):
        pass

    def _event(event, x, y, st):
        if event.type == pygame.MOUSEBUTTONUP:
            return "next-screen"
        return None

    def _end_interaction(value):
        raise FakeEndInteraction(value)

    focus_module = renpy.display.focus
    core_module = getattr(renpy.display, "core", None) or types.SimpleNamespace()
    original_core_module = getattr(renpy.display, "core", None)
    original_get_focused = getattr(focus_module, "get_focused", None)
    original_mouse_handler = getattr(focus_module, "mouse_handler", None)
    original_event = getattr(focus.widget, "event", None)
    original_end_interaction_class = getattr(core_module, "EndInteraction", None)
    original_end_interaction = getattr(renpy, "end_interaction", None)
    renpy.display.core = core_module
    focus_module.get_focused = lambda: focus.widget
    focus_module.mouse_handler = lambda event, x, y, default: None
    focus.widget.event = _event
    core_module.EndInteraction = FakeEndInteraction
    renpy.end_interaction = _end_interaction

    try:
        with pytest.raises(FakeEndInteraction) as raised:
            globs["_renforge_h_click_element"]({"id": target["id"]})
    finally:
        if original_get_focused is None:
            delattr(focus_module, "get_focused")
        else:
            focus_module.get_focused = original_get_focused
        if original_mouse_handler is None:
            delattr(focus_module, "mouse_handler")
        else:
            focus_module.mouse_handler = original_mouse_handler
        if original_event is None:
            delattr(focus.widget, "event")
        else:
            focus.widget.event = original_event
        if original_end_interaction_class is None:
            delattr(core_module, "EndInteraction")
        else:
            core_module.EndInteraction = original_end_interaction_class
        if original_end_interaction is None:
            delattr(renpy, "end_interaction")
        else:
            renpy.end_interaction = original_end_interaction
        if original_core_module is None:
            delattr(renpy.display, "core")

    result = getattr(raised.value, "renforge_result", None)
    assert result is not None
    assert result["ok"] is True
    assert result["action"] == element["action"]
    assert result["element"] == element
    assert result["received_by"] is not None
    assert result["x"] == target["center"]["x"]
    assert result["y"] == target["center"]["y"]


def test_list_ui_elements_reports_bounds_and_semantic_fields(running_bridge):
    elements = running_bridge.client.list_ui_elements()
    assert [element["text"] for element in elements] == [
        "Alpha choice",
        "Beta choice",
        "Load icon",
    ]
    assert elements[0]["bounds"] == {"x": 10, "y": 10, "width": 100, "height": 20}
    assert elements[0]["center"] == {"x": 60, "y": 20}
    assert elements[0]["enabled"] is True
    assert elements[0]["visible"] is True
    assert elements[0]["type"] == "_FakeWidget"
    assert elements[0]["id"]
    assert "covered" in elements[0]
    assert "clickable" in elements[0]
    assert elements[0]["coordinate_space"] == "logical"
    info = running_bridge.client.list_ui_elements_info()
    assert info["elements"] == elements
    assert len(info["frame_id"]) == 64


def test_list_ui_elements_uses_owning_screen_for_named_textbutton_widget_id(running_bridge):
    renpy = running_bridge.renpy
    named_text = _FakeWidget("Tools On")
    button = _FakeWidget("Tools On")
    button.child = named_text
    focus = _FakeFocus("Tools On", 10, 10, 100, 30, widget=button)
    focus.screen = types.SimpleNamespace(screen_name=("tools", None),
        layer="custom_layer", widgets={"rf_tools": named_text})
    renpy.display.focus.focus_list[:] = [focus]

    def default_layer_lookup(name):
        raise AssertionError("named IDs must come from the owning screen instance")

    renpy.get_screen = default_layer_lookup
    elements = running_bridge.client.list_ui_elements(screen="tools")
    # list_ui_elements keeps the bare widget name as id; control_id is observe's id.
    assert elements[0]["id"] == "rf_tools"
    assert elements[0]["control_id"] == "tools/rf_tools"
    _focus, element, error = running_bridge.globs["_renforge_resolve_ui_element"](
        {"id": "tools/rf_tools", "screen": "tools"}, "click_element")
    assert error is None
    assert element["id"] == "rf_tools"


def test_a_published_id_wins_over_another_control_named_the_same(running_bridge):
    """Two screens name a widget ``ok``: ``id="ok"`` is the first, ``ok#2`` the second."""
    renpy = running_bridge.renpy
    focuses = []
    for screen_name, y in (("first", 10), ("second", 60)):
        named = _FakeWidget("OK")
        button = _FakeWidget("OK")
        button.child = named
        focus = _FakeFocus("OK", 10, y, 100, 30, widget=button)
        focus.screen = types.SimpleNamespace(screen_name=(screen_name, None), widgets={"ok": named})
        focuses.append(focus)
    renpy.display.focus.focus_list[:] = focuses
    resolve = running_bridge.globs["_renforge_resolve_ui_element"]

    elements = running_bridge.client.list_ui_elements()
    assert [(element["id"], element["widget_id"]) for element in elements] == [("ok", "ok"), ("ok#2", "ok")]
    for wanted, screen in (("ok", "first"), ("ok#2", "second")):
        _focus, element, error = resolve({"id": wanted}, "click_element")
        assert error is None and element["screen"] == screen
    # A canonical control id still resolves when no published id matches.
    _focus, element, error = resolve({"id": "second/ok"}, "click_element")
    assert error is None and element["id"] == "ok#2"


def test_a_canonical_control_id_wins_over_a_widget_named_the_same(running_bridge):
    """Widget ``door`` has control id ``hub/door``; another widget named ``hub/door`` does not take it."""
    resolve = running_bridge.globs["_renforge_resolve_ui_element"]
    door = {"id": "door", "widget_id": "door", "control_id": "hub/door", "screen": "hub"}
    named = {"id": "hub/door", "widget_id": "hub/door", "control_id": "hub/hub/door", "screen": "hub"}
    elements = [(object(), door), (object(), named)]
    _focus, element, error = resolve({"id": "hub/door"}, "click_element", elements)
    assert error is None and element is named
    _focus, element, error = resolve({"id": "hub/hub/door"}, "click_element", elements)
    assert error is None and element is named
    # Published ids are unique; with "hub/door" published elsewhere, the control id is the alias.
    named["id"] = "hub.door"
    _focus, element, error = resolve({"id": "hub/door"}, "click_element", elements)
    assert error is None and element is door, error


def test_hit_test_reports_topmost_focusable(running_bridge):
    elements = running_bridge.client.list_ui_elements()
    target = elements[0]
    center = target["center"]
    hit = running_bridge.client.hit_test(center["x"], center["y"])
    assert hit["ok"] is True
    assert hit["topmost"]["id"] == target["id"]
    # Without a render the topmost rectangle stands in, and nothing is under it.
    assert hit["underneath"] == []
    assert hit["coordinate_space"] == "logical"


def _screen(name, modal=False, zorder=0):
    return types.SimpleNamespace(screen_name=name, modal=modal, zorder=zorder)


def test_without_a_render_coverage_trusts_the_engine_focus_list(running_bridge):
    """Overlap alone proves nothing; only the engine hit test decides coverage."""
    renpy = running_bridge.renpy
    lower = _FakeFocus("OK", 10, 10, 40, 20)
    lower.screen_name = "play"
    upper = _FakeFocus("Later", 0, 0, 100, 100)
    upper.screen_name = "play"
    original = list(renpy.display.focus.focus_list)
    renpy.display.focus.focus_list[:] = [lower, upper]
    try:
        elements = running_bridge.client.list_ui_elements()
    finally:
        renpy.display.focus.focus_list[:] = original
    assert [element["covered"] for element in elements] == [False, False]
    assert all(element["clickable"] for element in elements)
    assert not any("click_point" in element for element in elements)


def test_render_hit_marks_only_the_displayable_a_click_would_reach(running_bridge):
    renpy = running_bridge.renpy
    modal = _screen("popup_message", modal=True, zorder=100)
    board = _screen("minigame", modal=False, zorder=0)
    button = _FakeWidget("OK")
    drag = _FakeWidget("")
    button_focus = _FakeFocus("OK", 860, 540, 200, 80, widget=button)
    button_focus.screen = modal
    drag_focus = _FakeFocus("", 0, 0, 1920, 1080, widget=drag)
    drag_focus.screen = board
    modal_sentinel = object()

    def focus_at_point(x, y, screen):
        if 860 <= x < 1060 and 540 <= y < 620:
            return (button, None, modal)
        return modal_sentinel

    renpy.display.render = types.SimpleNamespace(
        screen_render=types.SimpleNamespace(focus_at_point=focus_at_point),
        Modal=modal_sentinel,
    )
    original = list(renpy.display.focus.focus_list)
    renpy.display.focus.focus_list[:] = [button_focus, drag_focus]
    try:
        elements = running_bridge.client.list_ui_elements()
        hit = running_bridge.client.hit_test(960, 580)
    finally:
        renpy.display.focus.focus_list[:] = original
        del renpy.display.render
    by_screen = {element["screen"]: element for element in elements}
    assert by_screen["popup_message"]["covered"] is False
    assert by_screen["minigame"]["covered"] is True
    assert hit["topmost"]["screen"] == "popup_message"


def test_pointer_click_pushes_the_focused_screen(running_bridge):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    pygame = globs["pygame"]
    screen = _screen("popup_message", modal=True, zorder=100)
    stack = [None]
    seen = []

    def push(current):
        stack.append(current)

    def pop():
        stack.pop()

    def current_screen():
        return stack[-1]

    class Button:
        def event(self, event, x, y, st):
            if event.type == pygame.MOUSEBUTTONUP:
                current = renpy.current_screen()
                seen.append(None if current is None else current.screen_name)
            return None

    button = Button()
    focus = _FakeFocus("OK", 10, 10, 40, 20, widget=button)
    focus.screen = screen
    focus_module = renpy.display.focus
    original = list(focus_module.focus_list)
    original_handler = getattr(focus_module, "mouse_handler", None)
    original_focused = getattr(focus_module, "get_focused", None)
    focus_module.focus_list[:] = [focus]
    focus_module.mouse_handler = lambda event, x, y, default: None
    focus_module.get_focused = lambda: button
    renpy.display.screen = types.SimpleNamespace(
        push_current_screen=push,
        pop_current_screen=pop,
    )
    renpy.current_screen = current_screen
    try:
        assert globs["_renforge_dispatch_mouse_click"](20, 20) is True
    finally:
        focus_module.focus_list[:] = original
        if original_handler is None:
            delattr(focus_module, "mouse_handler")
        else:
            focus_module.mouse_handler = original_handler
        if original_focused is None:
            delattr(focus_module, "get_focused")
        else:
            focus_module.get_focused = original_focused
        del renpy.display.screen
        del renpy.current_screen
    assert seen == ["popup_message"]
    assert stack == [None]


def test_hover_element_moves_without_clicking(running_bridge):
    element = running_bridge.client.list_ui_elements()[1]
    hovered = running_bridge.client.hover_element(id=element["id"])
    assert hovered["ok"] is True, hovered
    assert hovered["hovered"] is True
    assert hovered["x"] == 60 and hovered["y"] == 50
    assert running_bridge.renpy._moves == [(60, 50)]
    assert running_bridge.renpy._clicks == []


def test_hover_element_prefers_set_mouse_pos_without_legacy_move_mouse(running_bridge):
    renpy = running_bridge.renpy
    focus_list = renpy.display.focus.focus_list
    calls = []
    previous_set_mouse_pos = getattr(renpy, "set_mouse_pos", None)
    previous_move_mouse = renpy.test.testmouse.move_mouse

    def _set_mouse_pos(x, y, *, duration):
        calls.append((x, y, duration))
        renpy._moves.append((x, y))

    def _legacy_move_mouse(x, y):
        renpy._moves.append((x, y))

    def _widget_at(x, y):
        for focus in reversed(focus_list):
            widget = getattr(focus, "widget", None)
            if widget is None:
                continue
            fx = getattr(focus, "x", None)
            fy = getattr(focus, "y", None)
            fw = getattr(focus, "w", None)
            fh = getattr(focus, "h", None)
            if fx is None or fy is None or fw is None or fh is None:
                continue
            if fx <= x < fx + fw and fy <= y < fy + fh:
                return widget
        return None

    def _focus_mouse_handler(event, x, y, _):
        renpy._focused_widget = _widget_at(int(x), int(y))

    try:
        renpy.display.focus.mouse_handler = _focus_mouse_handler
        renpy.set_mouse_pos = _set_mouse_pos
        renpy.test.testmouse.move_mouse = _legacy_move_mouse
        renpy.test.testmouse.mouse_pos = (99, 99)
        renpy.test.testmouse.mouse_buttons = [True, False, False]

        element = running_bridge.client.list_ui_elements()[1]
        hovered = running_bridge.client.hover_element(id=element["id"])
        assert hovered["ok"] is True
        assert hovered["method"] == "renpy"
        assert calls == [(60, 50, 0)]
        assert renpy._moves == [(60, 50)]
        assert renpy._focused_widget is focus_list[2].widget
        assert renpy.test.testmouse.mouse_pos is None
        assert renpy.test.testmouse.mouse_buttons == [False, False, False]

        running_bridge.renpy.display.focus.mouse_handler(types.SimpleNamespace(), 60, 20, False)
        assert renpy._focused_widget is focus_list[1].widget
    finally:
        renpy.set_mouse_pos = previous_set_mouse_pos
        renpy.test.testmouse.move_mouse = previous_move_mouse


def test_move_mouse_cleanup_when_exception_injected(running_bridge):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    focus = renpy.display.focus.focus_list[1]

    renpy.test.testmouse.mouse_pos = (42, 42)
    renpy.test.testmouse.mouse_buttons = [True, False, False]
    original_mouse_handler = getattr(renpy.display.focus, "mouse_handler", None)

    def _boom_mouse_handler(_event, _x, _y, _):
        raise RuntimeError("mouse-handler-bad")

    renpy.display.focus.mouse_handler = _boom_mouse_handler

    try:
        with pytest.raises(RuntimeError, match="mouse-handler-bad"):
            globs["_renforge_move_mouse"](focus)
    finally:
        if original_mouse_handler is not None:
            renpy.display.focus.mouse_handler = original_mouse_handler
        else:
            renpy.display.focus.__dict__.pop("mouse_handler", None)

    assert renpy.test.testmouse.mouse_pos is None
    assert renpy.test.testmouse.mouse_buttons == [False, False, False]


def test_hover_clears_testmouse_override_and_allows_physical_focus_changes(running_bridge):
    focus_list = running_bridge.renpy.display.focus.focus_list

    def _widget_at(x, y):
        for focus in reversed(focus_list):
            widget = getattr(focus, "widget", None)
            if widget is None:
                continue
            fx = getattr(focus, "x", None)
            fy = getattr(focus, "y", None)
            fw = getattr(focus, "w", None)
            fh = getattr(focus, "h", None)
            if fx is None or fy is None or fw is None or fh is None:
                continue
            if fx <= x < fx + fw and fy <= y < fy + fh:
                return widget
        return None

    def _focus_mouse_handler(event, x, y, _):
        mouse_pos = getattr(running_bridge.renpy.test.testmouse, "mouse_pos", None)
        if isinstance(mouse_pos, (tuple, list)) and len(mouse_pos) == 2:
            x, y = int(mouse_pos[0]), int(mouse_pos[1])
        running_bridge.renpy._focused_widget = _widget_at(x, y)

    running_bridge.renpy.display.focus.mouse_handler = _focus_mouse_handler
    running_bridge.renpy.test.testmouse.mouse_buttons = [True, False, False]
    element = running_bridge.client.list_ui_elements()[1]
    hovered = running_bridge.client.hover_element(id=element["id"])
    assert hovered["ok"] is True
    assert running_bridge.renpy.test.testmouse.mouse_pos is None
    assert running_bridge.renpy.test.testmouse.mouse_buttons == [False, False, False]
    assert running_bridge.renpy._focused_widget is focus_list[2].widget

    event = types.SimpleNamespace()
    running_bridge.renpy.display.focus.mouse_handler(event, 60, 20, False)
    assert running_bridge.renpy.test.testmouse.mouse_buttons == [False, False, False]
    assert running_bridge.renpy._focused_widget is focus_list[1].widget


def test_hover_element_frame_guard_blocks_motion(running_bridge):
    element = running_bridge.client.list_ui_elements()[1]
    mismatch = running_bridge.client.hover_element(id=element["id"], expected_frame_id="0" * 64)
    assert mismatch["ok"] is False
    assert "expected_frame_id" in mismatch["error"]
    assert running_bridge.renpy._moves == []


def test_get_ui_element_bounds_non_imagebutton_reports_unavailable(running_bridge):
    element = running_bridge.client.list_ui_elements()[0]
    reply = running_bridge.client.get_ui_element_bounds(id=element["id"])
    assert reply["ok"] is True
    assert reply["focus_bounds"] == element["bounds"]
    assert reply["painted_bounds"] is None
    assert reply["painted_bounds_available"] is False
    assert "ImageButton" in reply["painted_bounds_reason"]


def test_get_ui_element_bounds_imagebutton_reports_painted_bounds(running_bridge, monkeypatch):
    renpy = running_bridge.renpy
    widget = renpy.display.focus.focus_list[-1].widget
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    renpy.display.render = types.SimpleNamespace(screen_render=_completed_render(800, 600,
        children=[(_completed_render(100, 30, [widget]), 200, 100, True, True)]))
    element = running_bridge.client.list_ui_elements()[-1]
    calls = _count_inventories(running_bridge, monkeypatch)
    reply = running_bridge.client.get_ui_element_bounds(id=element["id"])
    assert reply["ok"] is True
    assert len(calls) == 1
    assert reply["focus_bounds"] == {"x": 200, "y": 100, "width": 100, "height": 30}
    assert reply["painted_bounds"] == {"x": 204, "y": 106, "width": 80, "height": 14}
    assert reply["painted_bounds_available"] is True
    assert reply["painted_bounds_source"] == "completed-render-alpha"
    assert reply["state"] == "idle"


def test_get_ui_element_bounds_frame_guard_blocks_lookup(running_bridge):
    element = running_bridge.client.list_ui_elements()[-1]
    mismatch = running_bridge.client.get_ui_element_bounds(
        id=element["id"],
        expected_frame_id="0" * 64,
    )
    assert mismatch["ok"] is False
    assert "expected_frame_id" in mismatch["error"]


def test_click_element_by_id_and_click_at_guards(running_bridge):
    element = running_bridge.client.list_ui_elements()[1]
    clicked = running_bridge.client.click_element(id=element["id"])
    assert clicked["ok"] is True
    assert clicked["x"] == 60 and clicked["y"] == 50

    assert running_bridge.renpy._clicks[-1] == (1, 60, 50)

    frame_hash = running_bridge.client.screenshot_hash()
    guarded = running_bridge.client.click_at(
        123,
        77,
        expected_screenshot=frame_hash,
        expected_state={"current_label": None, "menu": False},
    )
    assert guarded["ok"] is True
    assert running_bridge.renpy._clicks[-1] == (1, 123, 77)

    mismatch = running_bridge.client.click_at(
        123,
        77,
        expected_screenshot="0" * 64,
    )
    assert mismatch["ok"] is False
    assert "expected_screenshot" in mismatch["error"]


def test_click_at_translates_screenshot_pixels_to_logical_coordinates(running_bridge):
    image_module = pytest.importorskip("PIL.Image", reason="Pillow not installed")
    import io

    image = image_module.new("RGB", (100, 50), "black")
    encoded = io.BytesIO()
    image.save(encoded, format="PNG")
    running_bridge.renpy.screenshot_to_bytes = lambda _size: encoded.getvalue()
    running_bridge.renpy.config.screen_width = 1000
    running_bridge.renpy.config.screen_height = 500

    result = running_bridge.client.click_at(10, 20, coordinate_space="screenshot")

    assert result == {
        "ok": True,
        "x": 100,
        "y": 200,
        "coordinate_space": "screenshot",
    }
    assert running_bridge.renpy._clicks[-1] == (1, 100, 200)


def test_click_element_click_at_and_select_choice_use_shared_pointer_path(running_bridge):
    element = running_bridge.client.list_ui_elements()[1]
    calls = {"click_mouse": 0}

    original_click_mouse = running_bridge.renpy.test.testmouse.click_mouse

    def _counted_click_mouse(button, x, y):
        calls["click_mouse"] += 1
        return original_click_mouse(button, x, y)

    running_bridge.renpy.test.testmouse.click_mouse = _counted_click_mouse

    try:
        clicked = running_bridge.client.click_element(id=element["id"])
        clicked_at = running_bridge.client.click_at(80, 90)
        selected = running_bridge.client.select_choice(text="Beta")
        assert clicked["ok"] is True
        assert clicked["x"] == 60
        assert clicked["y"] == 50
        assert clicked_at["ok"] is True
        assert clicked_at["x"] == 80
        assert clicked_at["y"] == 90
        assert clicked_at["coordinate_space"] == "logical"
        assert selected["ok"] is True
        assert selected["x"] == 60
        assert selected["y"] == 50
        assert calls["click_mouse"] == 3
        assert running_bridge.renpy._clicks[-3:] == [
            (1, 60, 50),
            (1, 80, 90),
            (1, 60, 50),
        ]
    finally:
        running_bridge.renpy.test.testmouse.click_mouse = original_click_mouse


def test_fallback_pointer_path_clears_sticky_mouse_state(running_bridge):
    renpy = running_bridge.renpy
    globs = running_bridge.globs

    previous_set_mouse_pos = getattr(renpy, "set_mouse_pos", None)
    previous_mouse = globs["pygame"]
    globs["pygame"] = None
    renpy.set_mouse_pos = None

    def _legacy_move_mouse(x, y):
        renpy._moves.append((x, y))
        renpy.test.testmouse.mouse_pos = (x, y)

    def _legacy_click_mouse(button, x, y):
        renpy._clicks.append((button, x, y))
        renpy.test.testmouse.mouse_pos = (x, y)
        renpy.test.testmouse.mouse_buttons = [True, False, False]

    renpy.test.testmouse.move_mouse = _legacy_move_mouse
    renpy.test.testmouse.click_mouse = _legacy_click_mouse

    try:
        element = running_bridge.client.list_ui_elements()[1]
        hovered = running_bridge.client.hover_element(id=element["id"])
        assert hovered["ok"] is True
        assert hovered["method"] == "renpy-test"
        assert renpy.test.testmouse.mouse_pos is None
        assert renpy.test.testmouse.mouse_buttons == [False, False, False]

        clicked = running_bridge.client.click_element(id=element["id"])
        assert clicked["ok"] is True
        assert renpy.test.testmouse.mouse_pos is None
        assert renpy.test.testmouse.mouse_buttons == [False, False, False]
        selected = running_bridge.client.select_choice(text="Beta")
        assert selected["ok"] is True
        assert renpy.test.testmouse.mouse_pos is None
        assert renpy.test.testmouse.mouse_buttons == [False, False, False]
    finally:
        renpy.set_mouse_pos = previous_set_mouse_pos
        globs["pygame"] = previous_mouse


def test_drain_bridge_cleans_testmouse_state_when_stop_is_set(running_bridge):
    import sys

    renpy = running_bridge.renpy
    renpy.test.testmouse.mouse_pos = (12, 34)
    renpy.test.testmouse.mouse_buttons = [True, False, False]

    bridge = sys.modules["_renforge_runtime"].bridge
    bridge.stop.set()

    running_bridge.globs["renforge_drain_bridge"]()

    assert renpy.test.testmouse.mouse_pos is None
    assert renpy.test.testmouse.mouse_buttons == [False, False, False]


def test_get_displayable_bounds_reports_logical_rect(running_bridge):
    reply = running_bridge.client.get_displayable_bounds("eileen")
    assert reply["ok"] is True
    assert reply["showing"] is True
    assert reply["bounds"] == {"x": 400, "y": 300, "width": 200, "height": 400}
    assert reply["center"] == {"x": 500, "y": 500}
    assert reply["coordinate_space"] == "logical"
    assert reply["screen"] == {"width": 1920, "height": 1080}


def test_get_displayable_bounds_missing_tag_is_a_control_result(running_bridge):
    reply = running_bridge.client.get_displayable_bounds("ghost")
    assert reply["ok"] is False
    assert reply["showing"] is False
    assert "not showing" in reply["error"]
    assert "eileen" in reply["showing_tags"]


def test_position_element_moves_tag_and_returns_new_bounds(running_bridge):
    reply = running_bridge.client.position_element("eileen", xpos=960, ypos=100)
    assert reply["ok"] is True
    assert reply["bounds"] == {"x": 960, "y": 100, "width": 200, "height": 400}
    # Integer positions are preserved as pixels, not coerced to a float
    # fraction of the screen.
    assert reply["applied"] == {"xpos": 960, "ypos": 100}
    # The move is durable: a follow-up measurement sees the new position.
    again = running_bridge.client.get_displayable_bounds("eileen")
    assert again["bounds"]["x"] == 960


def test_position_element_requires_a_placement_field(running_bridge):
    reply = running_bridge.client.position_element("eileen")
    assert reply["ok"] is False
    assert "placement" in reply["error"]


def test_position_element_rejects_a_hidden_tag(running_bridge):
    reply = running_bridge.client.position_element("ghost", xpos=10)
    assert reply["ok"] is False
    assert "not showing" in reply["error"]


def test_control_maps_toggle_auto_to_toggle_afm(running_bridge):
    reply = running_bridge.client.control("toggle_auto")
    assert reply["ok"] is True
    assert reply["event"] == "toggle_afm"
    assert "toggle_afm" in running_bridge.renpy._queued_events


def test_control_toggle_skip_queues_keymap_event(running_bridge):
    reply = running_bridge.client.control("toggle_skip")
    assert reply["ok"] is True
    assert reply["event"] == "toggle_skip"
    assert "toggle_skip" in running_bridge.renpy._queued_events


def test_control_quick_save_runs_action(running_bridge):
    reply = running_bridge.client.control("quick_save", interaction_id="qs-1")
    assert reply["ok"] is True
    assert reply["action"] == "quick_save"
    assert reply["interaction_id"] == "qs-1"
    assert reply["effect"]["event"] == "quick_save.completed"
    assert ("QuickSave",) in running_bridge.renpy._ran_actions
    events = running_bridge.client.poll_events()["events"]
    business = [e for e in events if e.get("type") == "quick_save.completed"]
    assert business
    assert business[-1]["correlation_id"] == "qs-1"


def test_control_quick_load_runs_action(running_bridge):
    reply = running_bridge.client.control("quick_load", interaction_id="ql-1")
    assert reply["ok"] is True
    assert reply["action"] == "quick_load"
    assert reply["effect"]["event"] == "quick_load.completed"
    assert ("QuickLoad", False) in running_bridge.renpy._ran_actions


def test_control_quit_uses_native_renpy_quit(running_bridge):
    reply = running_bridge.client.control("quit")

    assert reply["ok"] is True
    assert reply["action"] == "quit"
    assert ("quit",) in running_bridge.renpy._invoked


def test_control_rollback_emits_business_event(running_bridge):
    reply = running_bridge.client.control("rollback", interaction_id="rb-9")
    assert reply["ok"] is True
    assert reply["effect"]["event"] == "rollback.completed"
    events = running_bridge.client.poll_events()["events"]
    assert any(
        e.get("type") == "rollback.completed" and e.get("correlation_id") == "rb-9"
        for e in events
    )


def test_skip_watcher_emits_stopped_reason(running_bridge):
    import sys

    runtime = sys.modules["_renforge_runtime"]
    bridge = runtime.bridge
    bridge.prev_skipping = "slow"
    running_bridge.renpy.config.skipping = None
    running_bridge.renpy.get_screen = lambda name: object() if name == "choice" else None
    running_bridge.globs["renforge_drain_bridge"]()
    events = running_bridge.client.poll_events()["events"]
    stopped = [e for e in events if e.get("type") == "skip.stopped"]
    assert stopped
    assert stopped[-1]["reason"] in {"choice", "user_click", "explicit_stop", "unseen_dialogue"}


def test_control_unknown_action_preserves_bridge_error_payload(running_bridge):
    reply = running_bridge.client.control("not_an_action")

    assert reply == {
        "ok": False,
        "error": "unknown control action: not_an_action",
    }


def test_script_reload_reregisters_callbacks_on_surviving_bridge(running_bridge):
    import sys

    renpy = running_bridge.renpy
    bridge_before = sys.modules["_renforge_runtime"].bridge
    thread_before = bridge_before.thread
    listeners_before = sum(
        1 for t in threading.enumerate() if t.name == "renforge.bridge.listener"
    )

    # renpy.reload_script() keeps the process — the listener thread, its socket
    # and the bridge entry in sys.modules all survive — but restores
    # renpy.config from its post-import backup and re-runs init blocks, wiping
    # every callback the bridge had registered.
    renpy.config.label_callbacks = []
    renpy.config.periodic_callbacks = []
    renpy.config.all_character_callbacks = []
    renpy.config.exception_handler = None
    del renpy.store.renforge_bridge_port

    exec(compile(_load_bridge_body(), "bridge.rpy", "exec"), {"__name__": "bridge_rpy", "renpy": renpy})

    # The live bridge and socket are reused: same thread object, no second bind.
    # Other fixtures may leave daemon listeners that exit mid-test (especially
    # on Windows), so only assert this bridge's thread and that we did not
    # spawn an extra listener.
    assert sys.modules["_renforge_runtime"].bridge is bridge_before
    assert bridge_before.thread is thread_before
    assert thread_before is not None and thread_before.is_alive()
    listeners_after = sum(
        1 for t in threading.enumerate() if t.name == "renforge.bridge.listener"
    )
    assert listeners_after <= listeners_before
    assert renpy.store.renforge_bridge_port == bridge_before.port

    # Every callback is back on the fresh config, exactly once.
    assert [cb.__name__ for cb in renpy.config.periodic_callbacks] == ["renforge_drain_bridge"]
    assert len(renpy.config.label_callbacks) == 1
    assert len(renpy.config.all_character_callbacks) == 1
    assert callable(renpy.config.exception_handler)

    # A second init pass over an intact config must not register duplicates.
    exec(compile(_load_bridge_body(), "bridge.rpy", "exec"), {"__name__": "bridge_rpy", "renpy": renpy})
    assert [cb.__name__ for cb in renpy.config.periodic_callbacks] == ["renforge_drain_bridge"]
    assert len(renpy.config.label_callbacks) == 1
    assert bridge_before.thread is thread_before

    assert running_bridge.client.ping().get("pong") is True


def test_listener_survives_a_client_that_hangs_up_before_the_reply(running_bridge):
    # A client that times out and closes its socket mid-request (the norm
    # while reload_script blocks the main thread) makes the reply write blow
    # up in the listener; that must not kill the accept loop.
    globs = running_bridge.globs
    original_reply = globs["_renforge_reply"]
    calls = {"failed": False}

    def hung_up_reply(conn, obj):
        if not calls["failed"]:
            calls["failed"] = True
            raise OSError("client went away")
        return original_reply(conn, obj)

    globs["_renforge_reply"] = hung_up_reply
    try:
        with pytest.raises(BridgeProtocolError):
            running_bridge.client.ping()
    finally:
        globs["_renforge_reply"] = original_reply

    assert calls["failed"] is True
    assert running_bridge.client.ping().get("pong") is True


def test_listener_survives_store_wipe_that_undefines_socket(running_bridge):
    # renpy.reload_script() keeps the listener thread alive but wipes the
    # store (the __globals__ of init-python functions). Before the local
    # imports were added to _renforge_listener, the next accept() timeout
    # raised NameError on ``except socket.timeout:`` and silently killed the
    # thread — the bridge died while the game kept running. Simulate the wipe
    # by deleting the stdlib names from the listener's globals and confirm
    # the loop keeps accepting connections.
    globs = running_bridge.globs
    bridge = __import__("sys").modules["_renforge_runtime"].bridge
    thread = bridge.thread
    assert thread is not None and thread.is_alive()

    saved = {name: globs.pop(name) for name in ("socket", "json", "os") if name in globs}
    try:
        # Force the listener to hit its accept() timeout path by sleeping
        # past the 0.5s settimeout window; if the listener depended on the
        # store-level ``socket`` it would have crashed by now.
        time.sleep(0.7)
        assert thread.is_alive(), "listener thread died after store wipe"
        assert running_bridge.client.ping().get("pong") is True
    finally:
        globs.update(saved)


def test_save_slot_saves_named_state_with_extra_info(running_bridge):
    calls = {}
    running_bridge.renpy.can_save = lambda: True

    def save(slot, extra_info=""):
        calls.update(slot=slot, extra_info=extra_info)

    running_bridge.renpy.save = save

    reply = running_bridge.client.save_slot("branch-a", extra_info="before menu")

    assert reply == {
        "ok": True,
        "slot": "branch-a",
        "extra_info": "before menu",
    }
    assert calls == {"slot": "branch-a", "extra_info": "before menu"}


def test_save_slot_rejects_when_renpy_disallows_saving(running_bridge):
    running_bridge.renpy.can_save = lambda: False

    reply = running_bridge.client.save_slot("branch-a")

    assert reply == {
        "ok": False,
        "error": "saving is unavailable in the current game state",
    }


def test_save_slot_fallback_respects_disabled_save_config(running_bridge):
    running_bridge.renpy.config.save = False

    reply = running_bridge.client.save_slot("branch-a")

    assert reply == {
        "ok": False,
        "error": "saving is unavailable in the current game state",
    }


def test_save_slot_fallback_rejects_missing_runtime_objects(running_bridge):
    running_bridge.renpy.config = None
    running_bridge.renpy.store = None

    reply = running_bridge.client.save_slot("branch-a")

    assert reply == {
        "ok": False,
        "error": "saving is unavailable in the current game state",
    }


def test_load_slot_missing_name_returns_clean_error(running_bridge):
    running_bridge.renpy.can_load = lambda slot: False

    reply = running_bridge.client.load_slot("missing")

    assert reply == {
        "ok": False,
        "error": "save slot not found: missing",
    }


_PATH_SLOTS = ["../escape", "..", ".", " .. ", "sub/slot", "sub\\slot", "/abs/slot", "C:slot", "C:\\slot",
               "nul\x00slot",
               # A colon is Windows stream syntax: "page:stream" writes a stream of "page".
               "page:stream", "1-1:$DATA"]


@pytest.mark.parametrize("command", ["save_slot", "load_slot"])
def test_save_and_load_refuse_a_slot_that_is_a_path(running_bridge, command):
    """Ren'Py joins the slot onto its save folder; the host refuses these first, and so does the bridge."""
    calls: list[str] = []
    running_bridge.renpy.can_save = lambda: True
    running_bridge.renpy.save = lambda name, extra_info="": calls.append("save")
    running_bridge.renpy.can_load = lambda name: calls.append("can_load") or True
    running_bridge.renpy.load = lambda name: calls.append("load")

    for slot in _PATH_SLOTS:
        reply = running_bridge.client.request(command, {"slot": slot})
        assert reply.get("ok") is False and reply.get("code") == "SAVE_SLOT_INVALID", (slot, reply)
    assert calls == []


def test_save_accepts_a_plain_slot_name(running_bridge):
    saved: list[str] = []
    running_bridge.renpy.can_save = lambda: True
    running_bridge.renpy.save = lambda name, extra_info="": saved.append(name)

    for slot in ("1-1", "quick-1", "branch.a", "a..b"):
        reply = running_bridge.client.request("save_slot", {"slot": slot})
        assert reply.get("ok") is True, (slot, reply)
    assert saved == ["1-1", "quick-1", "branch.a", "a..b"]


def test_load_slot_acknowledges_before_scheduling_control_flow(running_bridge):
    scheduled = []
    calls = {}

    class _LoadControl(Exception):
        pass

    running_bridge.renpy.can_load = lambda slot: True

    def load(slot):
        calls["slot"] = slot
        raise _LoadControl("load transfers control")

    running_bridge.renpy.load = load
    running_bridge.renpy.invoke_in_main_thread = lambda fn, *args, **kwargs: scheduled.append(
        (fn, args, kwargs)
    )

    reply = running_bridge.client.load_slot("branch-a")

    assert reply["ok"] is True
    assert reply["slot"] == "branch-a"
    assert "restored_label" in reply
    assert len(scheduled) == 1
    with pytest.raises(_LoadControl, match="transfers control"):
        scheduled[0][0](*scheduled[0][1], **scheduled[0][2])
    assert calls == {"slot": "branch-a"}


def test_list_and_load_rescan_saves_copied_in_since_the_last_scan(running_bridge):
    events = []
    running_bridge.renpy.loadsave = types.SimpleNamespace(
        location=types.SimpleNamespace(scan=lambda: events.append("scan"))
    )

    def list_slots(regexp=None):
        events.append("list")
        return []

    def can_load(slot):
        events.append("can_load")
        return False

    running_bridge.renpy.list_slots = list_slots
    running_bridge.renpy.can_load = can_load

    assert running_bridge.client.list_slots()["ok"] is True
    assert running_bridge.client.load_slot("imported")["ok"] is False
    assert events == ["scan", "list", "scan", "can_load"]


def test_a_failed_save_rescan_is_reported_not_hidden(running_bridge):
    def scan():
        raise OSError("savedir unreadable")

    running_bridge.renpy.loadsave = types.SimpleNamespace(
        location=types.SimpleNamespace(scan=scan)
    )
    running_bridge.renpy.list_slots = lambda regexp=None: []
    running_bridge.renpy.can_load = lambda slot: False

    listed = running_bridge.client.list_slots()
    assert listed["ok"] is True
    assert listed["rescan_error"] == "OSError: savedir unreadable"

    loaded = running_bridge.client.load_slot("imported")
    assert loaded["ok"] is False
    assert loaded["rescan_error"] == "OSError: savedir unreadable"
    assert "save rescan failed" in loaded["error"]


def test_list_slots_returns_metadata_without_loading_screenshots(running_bridge):
    calls = []
    running_bridge.renpy.list_slots = lambda regexp=None: ["branch-a", "branch-b"]
    running_bridge.renpy.slot_json = lambda slot: {
        "_save_name": "before menu" if slot == "branch-a" else "after choice",
    }
    running_bridge.renpy.slot_mtime = lambda slot: 12.5 if slot == "branch-a" else 13.5
    running_bridge.renpy.slot_screenshot = lambda slot: calls.append(slot) or pytest.fail(
        "list_slots must not load screenshots"
    )

    reply = running_bridge.client.list_slots(regexp="branch")

    assert reply == {
        "ok": True,
        "slots": [
            {"name": "branch-a", "extra_info": "before menu", "mtime": 12.5},
            {"name": "branch-b", "extra_info": "after choice", "mtime": 13.5},
        ],
    }
    assert calls == []


def test_list_slots_skips_corrupt_metadata_and_keeps_valid_slots(running_bridge):
    running_bridge.renpy.list_slots = lambda regexp=None: ["broken", "valid"]

    def slot_json(slot):
        if slot == "broken":
            raise ValueError("corrupt save metadata")
        return {"_save_name": "ok"}

    def slot_mtime(slot):
        if slot == "broken":
            raise OSError("inaccessible save")
        return 42.0

    running_bridge.renpy.slot_json = slot_json
    running_bridge.renpy.slot_mtime = slot_mtime

    reply = running_bridge.client.list_slots()

    assert reply == {
        "ok": True,
        "slots": [
            {"name": "broken", "extra_info": "", "mtime": None},
            {"name": "valid", "extra_info": "ok", "mtime": 42.0},
        ],
    }


def test_editor_allowed_ancestry_accepts_bar_and_rejects_unknown_and_side(
    running_bridge, monkeypatch
):
    """Bar is the measured runtime class for bar/vbar; Side remains unproven."""
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(width=width, height=height)
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.session = {}
    renpy.get_screen = lambda name: None
    renpy.show_screen = lambda *a, **k: None
    renpy.hide_screen = lambda *a, **k: None

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        allowed = globs["_ALLOWED_ANCESTRY_TYPES"]
        assert "Bar" in allowed
        assert "Solid" in allowed
        assert "Image" in allowed
        assert "ImageReference" in allowed
        assert "Side" not in allowed
        assert "VBox" in allowed  # layout containers stay classified, not open-ended

        validate = globs["_renforge_editor_validate_runtime_key"]
        bar_key = {
            "ancestry": [
                {"type": "ScreenDisplayable", "crop_state": "none"},
                {"type": "Fixed", "crop_state": "none"},
                {"type": "Bar", "crop_state": "none"},
            ]
        }
        assert validate(bar_key) is None

        unknown_key = {
            "ancestry": [
                {"type": "ScreenDisplayable", "crop_state": "none"},
                {"type": "UnknownWidget", "crop_state": "none"},
                {"type": "Bar", "crop_state": "none"},
            ]
        }
        assert validate(unknown_key) == "UNKNOWN_ANCESTRY_TYPE"

        side_key = {
            "ancestry": [
                {"type": "ScreenDisplayable", "crop_state": "none"},
                {"type": "Side", "crop_state": "none"},
                {"type": "Bar", "crop_state": "none"},
            ]
        }
        assert validate(side_key) == "UNKNOWN_ANCESTRY_TYPE"
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_reselect_resize_and_reset_use_the_selected_target_size(running_bridge):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(width=width, height=height)
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.show_screen = lambda *args, **kwargs: None
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    state = globs["_renforge_editor_state"]()
    state.active = True
    state.preview_size = [300, 40]  # stale size from a previously selected target
    runtime_key = {"screen": "size_screen", "widget_id": "first_bar"}
    candidate = {"rect": [10, 20, 100, 20], "runtime_key": runtime_key}
    target_key = "first-bar-target"
    globs["_renforge_editor_target_key"] = lambda _runtime_key: target_key
    state.targets[target_key] = {
        "analysis_id": "analysis-first-bar",
        "source_key": {
            "relative_path": "screens.rpy",
            "line": 12,
            "size_mode": globs["_BAR_SIZE_MODE_XSIZE_YSIZE"],
        },
        "capabilities": {"move": True, "resize": True},
        "screen": "size_screen",
        "widget_id": "first_bar",
        "runtime_baseline": [10, 20],
        "source_position": [10, 20],
        "position": [10, 20],
        "runtime_size": [100, 20],
        "source_size": [100, 20],
        "size": [100, 20],
        "dirty": False,
    }
    globs["_renforge_editor_focus_candidates"] = lambda: [candidate]
    globs["_renforge_editor_validate_runtime_key"] = lambda _key: None
    globs["_renforge_editor_observation_for_candidate"] = lambda _candidate: (
        {"runtime_key": runtime_key},
        None,
    )
    globs["_renforge_editor_show_target_overrides"] = lambda _screen: None
    globs["_renforge_editor_set_label"] = lambda _x, _y: None
    running_bridge.renpy.restart_interaction = lambda: None

    selected = globs["_renforge_editor_select"](15, 25)
    assert selected["ok"] is True
    assert state.preview_size == [100, 20]
    assert state.selected_original_size == [100, 20]
    assert state.selected_rect == [10, 20, 100, 20]

    resized = globs["_renforge_editor_resize"](10, 2)
    assert resized == {"ok": True, "w": 110, "h": 22}
    assert state.targets[target_key]["size"] == [110, 22]

    reset = globs["_renforge_editor_reset_selected"]()
    assert reset["ok"] is True
    assert state.targets[target_key]["size"] == [100, 20]
    assert state.targets[target_key]["dirty"] is False
    assert state.history_entries[-1]["kind"] == "reset"

    undone = globs["_renforge_editor_undo"]()
    assert undone["ok"] is True
    assert state.targets[target_key]["size"] == [110, 22]


def test_editor_select_widget_keeps_the_requested_identity_when_widgets_overlap(
    running_bridge, monkeypatch
):
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.show_screen = lambda *args, **kwargs: None
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        behind = {
            "rect": [10, 20, 100, 20],
            "runtime_key": {"screen": "overlap_screen", "widget_id": "behind"},
            "editor_owned": False,
        }
        top = {
            "rect": [10, 20, 100, 20],
            "runtime_key": {"screen": "overlap_screen", "widget_id": "top"},
            "editor_owned": False,
        }
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.editor_session_screen = None
        for widget_id in ("behind", "top"):
            state.targets[widget_id] = {
                "analysis_id": "analysis-" + widget_id,
                "source_key": {},
                "capabilities": {"move": True},
                "screen": "overlap_screen",
                "widget_id": widget_id,
                "runtime_baseline": [10, 20],
                "source_position": [10, 20],
                "position": [10, 20],
                "dirty": False,
            }

        globs["_renforge_editor_focus_candidates"] = lambda: [behind, top]
        globs["_renforge_editor_all_candidates"] = lambda: [behind, top]
        globs["_renforge_editor_hit_candidates"] = lambda _x, _y: [top, behind]
        globs["_renforge_editor_candidate_hit"] = lambda *_args: True
        globs["_renforge_editor_validate_runtime_key"] = lambda _key: None
        globs["_renforge_editor_observation_for_candidate"] = lambda candidate: (
            {"runtime_key": candidate["runtime_key"]},
            None,
        )
        globs["_renforge_editor_target_key"] = lambda key: key["widget_id"]
        globs["_renforge_editor_set_label"] = lambda _x, _y: None

        selected = globs["_renforge_editor_select_widget"](
            "overlap_screen", "behind"
        )

        assert selected["ok"] is True
        assert selected["selected"]["widget_id"] == "behind"
        assert state.selected_widget_id == "behind"
        assert state.editor_session_screen is None
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_status_exposes_current_host_capabilities(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.current_analysis_id = "analysis-vbar"
        state.current_capabilities = {"move": True, "resize": False}

        status = globs["_renforge_editor_h_status"]({})
        assert status["current_capabilities"] == {"move": True, "resize": False}

        state.current_analysis_id = None
        assert globs["_renforge_editor_h_status"]({})["current_capabilities"] == {}
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_status_exposes_source_position_and_dry_run(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.selected_source_position = [12, 34]
        state.preview_position = [56, 78]
        state.dry_run_result = {"dry_run": True, "state": "dry_run", "changed": True}
        state.dry_run_error = None

        status = globs["_renforge_editor_h_status"]({})

        assert status["selected_source_position"] == [12, 34]
        assert status["preview_position"] == [56, 78]
        assert status["dry_run_supported"] is True
        assert status["dry_run_result"] == {
            "dry_run": True,
            "state": "dry_run",
            "changed": True,
        }
        assert status["dry_run_error"] is None

        state.dry_run_result = None
        state.dry_run_error = "VALIDATION_FAILED"
        failed = globs["_renforge_editor_h_status"]({})
        assert failed["dry_run_result"] is None
        assert failed["dry_run_error"] == "VALIDATION_FAILED"
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_save_dry_run_submits_flag_and_applies_preview_result(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        submissions = []

        class Submitter:
            def submit_host(self, command, payload, context=None):
                submissions.append((command, payload, context))
                return "dry-run-request"

            def collect_nowait(self):
                return []

        globs["_renforge_editor_ensure_coordinator"] = lambda: Submitter()
        state = globs["_renforge_editor_state"]()
        state.save_enabled = True
        state.selected_lock_reason = None
        state.current_analysis_id = "analysis-1"
        state.targets["target"] = {
            "analysis_id": "analysis-1",
            "source_key": {
                "relative_path": "script.rpy",
                "line": 2,
                "widget_id": "start_btn",
            },
            "capabilities": {"move": True},
            "position": [40, 50],
            "runtime_baseline": [12, 10],
            "source_position": [12, 10],
            "dirty": True,
        }

        reply = globs["_renforge_editor_h_save"]({"dry_run": True})

        assert reply["ok"] is True
        assert reply["dry_run"] is True
        assert len(submissions) == 1
        command, payload, context = submissions[0]
        assert command == "commit"
        assert payload["dry_run"] is True
        assert payload["intents"][0]["x"] == 40
        assert payload["intents"][0]["y"] == 50
        assert context == {"command": "commit", "dry_run": True}
        assert state.dry_run_request_id == "dry-run-request"
        assert state.save_in_progress is True

        result = {
            "dry_run": True,
            "state": "dry_run",
            "source_relative_path": "script.rpy",
            "changed": True,
            "diff": "--- a/script.rpy\n+++ b/script.rpy\n",
        }

        class Collector:
            def collect_nowait(self):
                return [
                    {
                        "request_id": "dry-run-request",
                        "command": "commit",
                        "context": {"command": "commit", "dry_run": True},
                        "reply": {"ok": True, "result": result},
                    }
                ]

        globs["_renforge_editor_ensure_coordinator"] = lambda: Collector()
        applied = globs["_renforge_editor_apply_coordinator_results"]()

        assert len(applied) == 1
        assert state.dry_run_result == result
        assert state.dry_run_error is None
        assert state.save_in_progress is False
        assert state.save_requested is False
        assert state.save_enabled is True
        assert state.pending_transaction_id is None
        assert state.pending_handshake_generation is None
        assert state.pending_reload_requested is False
        assert state.status_code == "dry_run_ready"
        assert globs["_renforge_editor_h_status"]({})["dry_run_result"] == result

        class FailingCollector:
            def collect_nowait(self):
                return [
                    {
                        "request_id": "dry-run-request-2",
                        "command": "commit",
                        "context": {"command": "commit", "dry_run": True},
                        "reply": {
                            "ok": False,
                            "error": {
                                "code": "VALIDATION_FAILED",
                                "message": "lint failed",
                            },
                        },
                    }
                ]

        globs["_renforge_editor_ensure_coordinator"] = lambda: FailingCollector()
        state.dry_run_request_id = "dry-run-request-2"
        globs["_renforge_editor_apply_coordinator_results"]()

        assert state.dry_run_result is None
        assert state.dry_run_error == "lint failed"
        assert state.save_in_progress is False
        assert state.save_requested is False
        assert state.save_enabled is True
        assert state.pending_transaction_id is None
        assert state.status_code == "dry_run_failed"
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_late_dry_run_result_after_select_is_ignored(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.show_screen = lambda *args, **kwargs: None
    renpy.restart_interaction = lambda: None
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.active = True
        state.dry_run_request_id = "dry-old"
        state.save_in_progress = True
        state.save_requested = True
        state.save_button_state = "saving"
        state.selected_lock_reason = None
        runtime_key = {"screen": "late_screen", "widget_id": "late_target"}
        candidate = {
            "rect": [10, 20, 100, 20],
            "runtime_key": runtime_key,
            "editor_owned": False,
        }
        globs["_renforge_editor_hit_candidates"] = lambda *_args: [candidate]
        globs["_renforge_editor_candidate_hit"] = lambda *_args: True
        globs["_renforge_editor_validate_runtime_key"] = lambda _key: None
        globs["_renforge_editor_observation_for_candidate"] = lambda _candidate: (
            {"runtime_key": runtime_key},
            None,
        )
        globs["_renforge_editor_target_key"] = lambda _key: "late-target"
        globs["_renforge_editor_set_label"] = lambda _x, _y: None
        globs["_renforge_editor_show_target_overrides"] = lambda _screen: None

        selected = globs["_renforge_editor_select"](15, 25)

        assert selected["ok"] is True
        assert state.dry_run_request_id is None
        assert state.save_in_progress is False
        assert state.save_requested is False
        assert state.save_button_state == "idle"

        class LateCollector:
            def collect_nowait(self):
                return [
                    {
                        "request_id": "dry-old",
                        "command": "commit",
                        "context": {"command": "commit", "dry_run": True},
                        "reply": {
                            "ok": True,
                            "result": {
                                "dry_run": True,
                                "state": "dry_run",
                                "diff": "-old\n+new\n",
                            },
                        },
                    }
                ]

        globs["_renforge_editor_ensure_coordinator"] = lambda: LateCollector()
        applied = globs["_renforge_editor_apply_coordinator_results"]()

        assert applied == []
        assert state.coordinator_applied[-1]["stale_dry_run"] is True
        assert state.dry_run_result is None
        assert state.dry_run_error is None
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_preview_move_invalidates_dry_run_result(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width, height=height
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.restart_interaction = lambda: None
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.selected_screen = "move_screen"
        state.selected_target_key = "move-target"
        state.selected_lock_reason = None
        state.preview_position = [10, 10]
        state.dry_run_result = {"dry_run": True, "diff": "-old\n+new\n"}
        state.targets["move-target"] = {
            "source_key": {},
            "position": [10, 10],
            "dirty": True,
        }
        globs["_renforge_editor_refuse_structural_mix"] = lambda for_zorder=False: None
        globs["_renforge_editor_apply_snap"] = lambda x, y, shift: (
            int(x),
            int(y),
            {"snapped_x": False, "snapped_y": False},
        )
        globs["_renforge_editor_set_target_position"] = lambda _key, _pos: {"ok": True}
        globs["_renforge_editor_refresh_save_enabled"] = lambda: None

        moved = globs["_renforge_editor_apply_preview"](40, 50)

        assert moved["ok"] is True
        assert state.dry_run_result is None
        assert state.dry_run_error is None
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_discovers_anonymous_text_from_screen_cache(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    ScreenDisplayable = type("ScreenDisplayable", (), {})
    Text = type("Text", (), {})
    widget = Text()
    widget._location = ("game/screens.rpy", 236)
    widget.style = types.SimpleNamespace(color="#ffffff", xpos=140, ypos=240)
    screen = ScreenDisplayable()
    screen.children = [widget]
    screen.child = widget
    screen.offsets = [(140, 240)]
    screen.widgets = {}
    screen.cache = {1786330708373445: types.SimpleNamespace(displayable=widget)}
    renpy.text = types.SimpleNamespace(text=types.SimpleNamespace(Text=Text))
    renpy.display.screen = types.SimpleNamespace(
        get_screen=lambda name: screen if name == "exploration_scene" else None
    )
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(width=width, height=height)
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        globs["_renforge_editor_active_game_screens"] = lambda: ["exploration_scene"]
        globs["_renforge_editor_measure_text_rect"] = lambda _screen, _widget: [140, 240, 402, 27]
        globs["_renforge_editor_ui_color"] = lambda _name: "#ffffff"

        candidates = globs["_renforge_editor_text_candidates"]()

        assert len(candidates) == 1
        key = candidates[0]["runtime_key"]
        assert key["widget_id"] is None
        assert key["source_location"] == ["game/screens.rpy", 236]
        assert key["locator"] == {
            "kind": "source",
            "source_location": ["game/screens.rpy", 236],
            "statement_kind": "text",
        }
        assert candidates[0]["measurement_method"] == "scene_tree_text"
        rows = globs["_renforge_editor_tree_rows"]()["rows"]
        text_row = next(row for row in rows if row.get("label") == "text")
        assert text_row["id"] == ""
        assert text_row["selectable"] is True
        assert text_row["runtime_key"] == key
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_text_candidates_skip_labels_inside_focusable_targets(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    Text = type("Text", (), {})

    class Button:
        def __init__(self, child):
            self.children = [child]
            self.child = child

    label = Text()
    button = Button(label)
    renpy.text = types.SimpleNamespace(text=types.SimpleNamespace(Text=Text))
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        globs["_renforge_editor_active_game_screens"] = lambda: ["test_screen"]
        globs["_renforge_editor_widget_map"] = lambda _screen: (object(), {})
        globs["_renforge_editor_screen_instances"] = lambda *_args: {
            "entries": {1: {"displayable": label}}
        }
        globs["_renforge_editor_focus_candidates"] = lambda: [
            {"focused_widget": button}
        ]
        globs["_renforge_editor_measure_text_rect"] = lambda *_args: [10, 20, 80, 24]
        globs["_renforge_editor_runtime_key_from_text_widget"] = lambda *_args: (
            {"screen": "test_screen", "widget_id": None, "source_location": None, "ancestry": []},
            "MISSING_SOURCE_LOCATION",
            label,
        )
        globs["_renforge_editor_style_color_from_widget"] = lambda _widget: "#fff"

        assert globs["_renforge_editor_text_candidates"]() == []
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_tree_marks_only_exact_runtime_representation_selected(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        class Node:
            def __init__(self, label: str, children=()):
                self.label = label
                self.children = list(children)

        child = Node("text")
        parent = Node("button", [child])
        focus_key = {
            "screen": "test_screen",
            "widget_id": "task0_target",
            "source_location": ["game/screens.rpy", 12],
            "instance_discriminator": {"kind": "static", "instance_count": 1},
            "ancestry": [{"type": "Button"}],
        }
        text_key = {
            **focus_key,
            "ancestry": [{"type": "Button"}, {"type": "Text"}],
        }
        globs["_renforge_editor_children"] = lambda node: node.children
        globs["_renforge_editor_tree_kind"] = lambda node: (
            ("B", "button", "interactive")
            if node is parent
            else ("T", "text", "content")
        )
        globs["_renforge_editor_tree_snippet"] = lambda *_args: ""
        globs["_renforge_editor_tree_badge_color"] = lambda _badge: "#fff"

        def selected_rows(selected_id, selected_runtime_key, runtime_by_object):
            rows = []
            globs["_renforge_editor_tree_walk"](
                parent,
                0,
                (),
                {id(child): "task0_target"},
                runtime_by_object,
                rows,
                selected_id,
                selected_runtime_key,
                "test_screen",
                "test_screen",
                set(),
                {"total": 0, "count_truncated": False, "depth_truncated": False},
            )
            return [row for row in rows if row.get("selected")]

        selected = selected_rows(
            "task0_target",
            focus_key,
            {id(parent): focus_key, id(child): text_key},
        )
        assert len(selected) == 1
        assert selected[0]["runtime_key"] == focus_key

        legacy_id_selected = selected_rows("task0_target", None, {})
        assert len(legacy_id_selected) == 1
        assert legacy_id_selected[0]["label"] == "text"

        anonymous_selected = selected_rows(
            None,
            text_key,
            {id(parent): focus_key, id(child): text_key},
        )
        assert len(anonymous_selected) == 1
        assert anonymous_selected[0]["runtime_key"] == text_key
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_displayable_candidate_dedup_drops_child_regardless_of_order(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        class Node:
            def __init__(self, children=()):
                self.children = list(children)

        child = Node()
        parent = Node([child])
        parent_first = [
            {"focused_widget": parent, "id": "parent"},
            {"focused_widget": child, "id": "child"},
        ]
        child_first = list(reversed(parent_first))
        drop = globs["_renforge_editor_drop_descendant_candidates"]
        assert [item["id"] for item in drop(parent_first)] == ["parent"]
        assert [item["id"] for item in drop(child_first)] == ["parent"]
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_anonymous_text_preview_moves_the_resolved_runtime_widget(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(width=width, height=height)
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    renpy.show_screen = lambda *_args, **_kwargs: None
    renpy.redraw = lambda *_args, **_kwargs: None

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        key = {
            "screen": "exploration_scene",
            "invocation_path": "exploration_scene",
            "widget_id": None,
            "source_location": ["game/screens.rpy", 236],
            "locator": {
                "kind": "source",
                "source_location": ["game/screens.rpy", 236],
                "statement_kind": "text",
            },
            "instance_discriminator": {"kind": "static", "instance_count": 1, "ordinal": 100000},
            "ancestry": [],
        }
        widget = types.SimpleNamespace(
            _location=("game/screens.rpy", 236),
            style=types.SimpleNamespace(xpos=140, ypos=240),
        )
        runtime_cache = types.SimpleNamespace(displayable=widget, constant=True)
        screen = types.SimpleNamespace(widgets={}, cache={1: runtime_cache})
        renpy.display.screen = types.SimpleNamespace(
            get_screen=lambda name: screen if name == "exploration_scene" else None
        )
        ast_node = types.SimpleNamespace(keyword_values={"xpos": 140, "ypos": 240})
        candidate = {
            "runtime_key": key,
            "focused_widget": widget,
            "editor_owned": False,
            "rect": [140, 240, 402, 27],
        }
        globs["_renforge_editor_all_candidates"] = lambda: [candidate]
        globs["_renforge_editor_text_candidates"] = lambda: [candidate]
        globs["_renforge_editor_ast_node_for_runtime_key"] = lambda _screen, _key: ast_node
        state = globs["_renforge_editor_state"]()
        state.selected_screen = "exploration_scene"
        state.selected_widget_id = None
        state.selected_runtime_key = key
        target_key = globs["_renforge_editor_target_key"](key)
        state.selected_target_key = target_key
        state.selected_lock_reason = None
        state.current_capabilities = {"move": True}
        state.targets[target_key] = {
            "analysis_id": "analysis-anonymous-text",
            "source_key": {"position_mode": "xy"},
            "capabilities": {"move": True},
            "runtime_key": key,
            "screen": "exploration_scene",
            "widget_id": None,
            "runtime_baseline": [140, 240],
            "source_position": [140, 240],
            "position": [140, 240],
            "dirty": False,
        }

        moved = globs["_renforge_editor_apply_preview"](
            196,
            284,
            shift=False,
            allow_snap=False,
            record=False,
        )

        assert moved["ok"] is True
        assert ast_node.keyword_values["xpos"] == 196
        assert ast_node.keyword_values["ypos"] == 284
        assert runtime_cache.constant is None
        assert state.targets[target_key]["dirty"] is True
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_focus_candidate_identity_does_not_require_an_authored_id(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)
    ScreenDisplayable = type("ScreenDisplayable", (), {})
    Button = type("Button", (), {})
    widget = Button()
    widget._location = ("game/screens.rpy", 250)
    widget.style = types.SimpleNamespace()
    screen = ScreenDisplayable()
    screen.children = [widget]
    screen.widgets = {}
    screen.cache = {99: types.SimpleNamespace(displayable=widget)}
    focus = _FakeFocus("Anonymous action", 100, 300, 180, 40, widget=widget)
    focus.screen_name = "exploration_scene"
    renpy.display.focus.focus_list[:] = [focus]
    renpy.display.screen = types.SimpleNamespace(
        get_screen=lambda name: screen if name == "exploration_scene" else None
    )
    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(width=width, height=height)
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})

    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        candidate = globs["_renforge_editor_focus_candidates"]()[0]
        key = candidate["runtime_key"]
        assert candidate["resolve_error"] is None
        assert key["widget_id"] is None
        assert key["source_location"] == ["game/screens.rpy", 250]
        assert key["locator"]["kind"] == "source"
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_locked_selection_clears_current_host_capabilities(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        state = globs["_renforge_editor_state"]()
        state.current_analysis_id = "analysis-editable"
        state.current_source_key = {"relative_path": "screens.rpy", "line": 12}
        state.current_capabilities = {"move": True, "resize": False}
        globs["_renforge_editor_focus_candidates"] = lambda: [
            {
                "rect": [0, 0, 20, 20],
                "runtime_key": {"screen": "test_screen", "widget_id": "locked"},
                "resolve_error": "SYNTHETIC_WIDGET_ID",
            }
        ]

        selected = globs["_renforge_editor_select"](5, 5)
        assert selected["lock_reason"] == "SYNTHETIC_WIDGET_ID"
        assert state.current_analysis_id is None
        assert state.current_source_key is None
        assert state.current_capabilities == {}
        assert globs["_renforge_editor_h_status"]({})["current_capabilities"] == {}
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_lock_ui_never_exposes_internal_codes_or_expands_canvas_label(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    renpy.Render = lambda width, height: types.SimpleNamespace(
        width=width,
        height=height,
    )
    renpy.IgnoreEvent = type("IgnoreEvent", (Exception,), {})
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        strings = {
            "lock.locked": "Locked",
            "lock.reason.xpos_literal_required": "Position must use a literal xpos value.",
        }
        globs["_renforge_editor_t"] = lambda key: strings.get(key, "[[%s]]" % key)
        state = globs["_renforge_editor_state"]()
        state.selected_widget_id = "demo_locked_expr"
        state.selected_runtime_key = {
            "screen": "village_gate_choices",
            "widget_id": "demo_locked_expr",
            "source_location": ["game/screens.rpy", 239],
        }
        state.selected_screen = "village_gate_choices"
        state.selected_rect = [22, 440, 329, 35]
        state.selected_original_position = [22, 440]
        state.preview_position = None
        state.selected_lock_reason = "XPOS_LITERAL_REQUIRED"
        state.opacity = 1.0

        globs["_renforge_editor_set_label"](22, 440)

        far_label = globs["_renforge_editor_label_snapshot"]()
        assert far_label["text"] == (
            "id=demo_locked_expr x=22 y=440"
        )
        assert far_label["alpha"] == 1.0
        globs["_renforge_editor_set_label"](
            int(far_label["x"]) + int(far_label["w"]) // 2,
            int(far_label["y"]) + int(far_label["h"]) // 2,
        )
        assert globs["_renforge_editor_label_snapshot"]()["alpha"] == 0.2
        assert globs["_renforge_editor_lock_detail"]() == (
            "Locked — Position must use a literal xpos value."
        )
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_editor_tree_summary_reports_cross_screen_duplicate_ids(
    running_bridge,
    monkeypatch,
) -> None:
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    for name in (
        "RENFORGE_EDITOR_HOST",
        "RENFORGE_EDITOR_PORT",
        "RENFORGE_EDITOR_TOKEN",
        "RENFORGE_EDITOR_PROTOCOL",
    ):
        monkeypatch.delenv(name, raising=False)

    renpy.config.after_load_callbacks = []
    renpy.Displayable = object
    exec(compile(_load_editor_body(), "editor.rpy", "exec"), globs)
    try:
        globs["_renforge_editor_active_game_screens"] = lambda: [
            "screen_a",
            "screen_b",
        ]
        widget_maps = {
            "screen_a": {"shared": object(), "unique": object()},
            "screen_b": {"shared": object()},
        }
        globs["_renforge_editor_widget_map"] = lambda screen_name: (
            object(),
            widget_maps[screen_name],
        )
        globs["_renforge_editor_tree_rows"] = lambda: {
            "rows": [
                {"truncated": True},
            ],
            "total": 1200,
            "count_truncated": True,
            "depth_truncated": True,
        }

        assert globs["_renforge_editor_tree_summary"]() == {
            "total": 1200,
            "count_truncated": True,
            "depth_truncated": True,
            "terminal_row_count": 1,
            "duplicate_widget_screens": {"shared": ["screen_a", "screen_b"]},
        }
    finally:
        globs["_renforge_editor_stop_coordinator"]()


def test_bridge_rpy_windows_read_write_adapter_and_version_enforcement(tmp_path: Path, monkeypatch) -> None:
    import json
    import os

    store = types.SimpleNamespace()
    renpy = _fake_renpy(store)
    renpy.config.basedir = str(tmp_path)
    globs = {"__name__": "bridge_rpy", "renpy": renpy}
    globs["builtins"] = __builtins__ if isinstance(__builtins__, dict) else __builtins__.__dict__
    exec(compile(_load_bridge_body(), "bridge.rpy", "exec"), globs)

    project_root = str(tmp_path)
    control_dir = tmp_path / ".renforge" / "control"
    if os.name == "nt":
        from renforge.util.files import ensure_private_directory

        # Real Windows path: private control must carry the protected DACL.
        ensure_private_directory(control_dir)
    else:
        control_dir.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "chmod"):
            os.chmod(control_dir, 0o700)

    bridge_info_file = control_dir / "bridge.json"

    # Test reading starting info with invalid version types (bool, float, str, None)
    for bad_ver in [True, 1.0, "1", None]:
        payload = {
            "schema_version": bad_ver,
            "protocol_version": 1,
            "state": "starting",
            "session_id": "0" * 32,
            "project_root": project_root,
            "host": "127.0.0.1",
            "port": 0,
            "token": "0" * 64,
        }
        if os.name == "nt":
            from renforge.util.files import atomic_write_private_json

            atomic_write_private_json(bridge_info_file, payload, max_bytes=16 * 1024)
        else:
            bridge_info_file.write_text(json.dumps(payload), encoding="utf-8")
            if hasattr(os, "chmod"):
                os.chmod(bridge_info_file, 0o600)

        with pytest.raises(OSError, match="bridge info version is invalid"):
            globs["_renforge_bridge_read_starting_info"](project_root)

    # Test Windows adapter execution path via seam mocking of Win32 wrappers
    calls = {
        "create_file": [],
        "close_handle": [],
        "get_file_type": [],
        "get_handle_attrs": [],
        "read_handle": [],
        "write_handle": [],
        "flush_handle": [],
        "replace_file": [],
        "set_dacl": [],
        "val_dacl": [],
    }

    dummy_handle = 1001
    file_contents = {}

    def fake_create_file(path, access, share_mode, creation_disposition, flags_and_attrs):
        calls["create_file"].append({
            "path": str(path),
            "access": access,
            "share_mode": share_mode,
            "creation_disposition": creation_disposition,
            "flags_and_attrs": flags_and_attrs,
        })
        return dummy_handle

    def fake_close_handle(handle):
        calls["close_handle"].append(handle)

    def fake_get_file_type(handle):
        calls["get_file_type"].append(handle)
        return 1  # FILE_TYPE_DISK

    def fake_get_handle_attrs(handle):
        calls["get_handle_attrs"].append(handle)
        return 0o20  # FILE_ATTRIBUTE_ARCHIVE (not a reparse point)

    def fake_read_handle(handle, max_bytes):
        calls["read_handle"].append((handle, max_bytes))
        path = calls["create_file"][-1]["path"]
        with open(path, "rb") as f:
            return f.read()

    def fake_write_handle(handle, data):
        calls["write_handle"].append((handle, data))
        path = calls["create_file"][-1]["path"]
        file_contents[path] = data
        # In-place ready rewrite writes through the open handle path.
        with open(path, "wb") as f:
            f.write(data)

    def fake_flush_handle(handle):
        calls["flush_handle"].append(handle)

    def fake_replace_file(replaced_path, replacement_path, flags=1):
        calls["replace_file"].append({
            "replaced": str(replaced_path),
            "replacement": str(replacement_path),
            "flags": flags,
        })
        if str(replacement_path) in file_contents:
            content = file_contents[str(replacement_path)]
        elif os.path.exists(replacement_path):
            with open(replacement_path, "rb") as f:
                content = f.read()
        else:
            content = b""
        with open(replaced_path, "wb") as f:
            f.write(content)
        if os.path.exists(replacement_path):
            os.unlink(replacement_path)

    def fake_win_set_dacl(p):
        calls["set_dacl"].append(str(p))

    def fake_win_val_dacl(p):
        calls["val_dacl"].append(str(p))

    def fake_truncate_handle(handle):
        calls.setdefault("truncate_handle", []).append(handle)

    @contextlib.contextmanager
    def simulate_nt():
        old_name = os.name
        os.name = "nt"
        try:
            yield
        finally:
            os.name = old_name

    globs["_renforge_bridge_win_create_file"] = fake_create_file
    globs["_renforge_bridge_win_close_handle"] = fake_close_handle
    globs["_renforge_bridge_win_get_file_type"] = fake_get_file_type
    globs["_renforge_bridge_win_get_handle_attributes"] = fake_get_handle_attrs
    globs["_renforge_bridge_win_read_handle"] = fake_read_handle
    globs["_renforge_bridge_win_write_handle"] = fake_write_handle
    globs["_renforge_bridge_win_flush_handle"] = fake_flush_handle
    globs["_renforge_bridge_win_replace_file"] = fake_replace_file
    globs["_renforge_bridge_win_truncate_handle"] = fake_truncate_handle
    globs["_renforge_bridge_win_set_protected_dacl"] = fake_win_set_dacl
    globs["_renforge_bridge_win_validate_protected_dacl"] = fake_win_val_dacl
    globs["_renforge_bridge_win_is_reparse"] = lambda p: False

    # Write valid starting info
    starting_payload = {
        "schema_version": 1,
        "protocol_version": 1,
        "state": "starting",
        "session_id": "a" * 32,
        "project_root": project_root,
        "host": "127.0.0.1",
        "port": 0,
        "token": "b" * 64,
    }
    bridge_info_file.write_text(json.dumps(starting_payload), encoding="utf-8")
    if hasattr(os, "chmod") and os.name != "nt":
        os.chmod(bridge_info_file, 0o600)

    # Validate read_starting_info under simulated Windows
    with simulate_nt():
        read_data = globs["_renforge_bridge_read_starting_info"](project_root)
    assert read_data["state"] == "starting"
    assert len(calls["create_file"]) == 1
    assert calls["create_file"][0]["access"] == 0x80000000
    assert calls["create_file"][0]["share_mode"] == 1
    assert calls["create_file"][0]["creation_disposition"] == 3
    assert calls["create_file"][0]["flags_and_attrs"] == 0x00200000
    assert dummy_handle in calls["close_handle"]

    # Write ready info under simulated Windows
    ready_payload = dict(starting_payload)
    ready_payload["state"] = "ready"
    ready_payload["port"] = 65000

    with simulate_nt():
        globs["_renforge_bridge_write_ready_info"](project_root, ready_payload)
    assert len(calls["create_file"]) == 2
    # Ready publish overwrites the reserved starting file in place.
    assert calls["create_file"][1]["access"] == 0xC0000000
    assert calls["create_file"][1]["share_mode"] == 0x00000007
    assert calls["create_file"][1]["creation_disposition"] == 3  # OPEN_EXISTING
    assert calls["create_file"][1]["flags_and_attrs"] == 0x00000080
    assert len(calls["flush_handle"]) == 1
    assert len(calls.get("truncate_handle", [])) == 1
    assert len(calls["replace_file"]) == 0
    assert len(calls["write_handle"]) >= 1
    assert json.loads(bridge_info_file.read_text(encoding="utf-8"))["port"] == 65000

    # Additional Win32 edge cases testing: reparse point rejection and cleanup on BaseException
    # 1. Reparse point rejection on starting handle
    def fake_reparse_handle_attrs(handle):
        return 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
    globs["_renforge_bridge_win_get_handle_attributes"] = fake_reparse_handle_attrs
    calls["close_handle"].clear()
    with pytest.raises(OSError, match="reparse point"):
        with simulate_nt():
            globs["_renforge_bridge_read_starting_info"](project_root)
    assert len(calls["close_handle"]) == 1

    # 2. Cleanup on BaseException during handle read
    globs["_renforge_bridge_win_get_handle_attributes"] = fake_get_handle_attrs
    def failing_read(handle, max_bytes):
        raise KeyboardInterrupt("Simulated interrupt during read")
    globs["_renforge_bridge_win_read_handle"] = failing_read
    calls["close_handle"].clear()
    with pytest.raises(KeyboardInterrupt):
        with simulate_nt():
            globs["_renforge_bridge_read_starting_info"](project_root)
    assert len(calls["close_handle"]) == 1


def test_unfocused_pointer_waits_for_hover_frame_and_reply_cleanup(running_bridge):
    import sys

    # These tests tick the pointer by hand; the main-thread pump would tick it too.
    running_bridge.stop_pump()
    globs = running_bridge.globs
    bridge = sys.modules['_renforge_runtime'].bridge
    renpy = running_bridge.renpy
    clock = [100.0]
    globs['_rfb_time'] = types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time, sleep=time.sleep)
    request = types.SimpleNamespace(event=threading.Event(), error=None)
    bridge.current_request = request
    renpy.display.focus.focus_list = []
    renpy.display.focus.get_focused = lambda: None
    clicks = []
    renpy.test.testmouse.move_mouse = lambda x, y: setattr(renpy.test.testmouse, 'mouse_pos', (x, y))
    renpy.test.testmouse.click_mouse = lambda button, x, y: clicks.append((button, x, y))
    assert globs['_renforge_click_pointer'](44, 55) == 'renpy-test'
    bridge.current_request = None
    assert renpy.test.testmouse.mouse_pos == (44, 55)
    assert clicks == []
    assert not request.event.is_set()
    clock[0] = 100.11
    globs['_renforge_pointer_tick']()
    assert clicks == [(1, 44, 55)]
    assert not request.event.is_set()
    clock[0] = 100.22
    globs['_renforge_pointer_tick']()
    assert request.event.is_set()
    assert request.error is None
    assert renpy.test.testmouse.mouse_pos is None
    assert bridge.pointer_click is None


@pytest.mark.parametrize('reason', ['cancel', 'expiry', 'interaction'])
def test_unfocused_pointer_cancels_before_delivering_into_another_interaction(running_bridge, reason):
    import sys

    # These tests tick the pointer by hand; the main-thread pump would tick it too.
    running_bridge.stop_pump()
    globs = running_bridge.globs
    bridge = sys.modules['_renforge_runtime'].bridge
    renpy = running_bridge.renpy
    clock = [100.0]
    globs['_rfb_time'] = types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time, sleep=time.sleep)
    request = types.SimpleNamespace(event=threading.Event(), error=None)
    bridge.current_request = request
    renpy.display.focus.focus_list = []
    renpy.display.focus.get_focused = lambda: None
    clicks = []
    renpy.test.testmouse.move_mouse = lambda x, y: setattr(renpy.test.testmouse, 'mouse_pos', (x, y))
    renpy.test.testmouse.click_mouse = lambda *args: clicks.append(args)
    globs['_renforge_click_pointer'](44, 55)
    bridge.current_request = None
    if reason == 'expiry':
        clock[0] = 101.0
    elif reason == 'interaction':
        bridge.observe_generation += 1
        clock[0] = 100.11
    globs['_renforge_pointer_tick'](cancel=reason == 'cancel')
    assert clicks == []
    assert request.event.is_set()
    assert request.error
    assert renpy.test.testmouse.mouse_pos is None
    assert bridge.pointer_click is None


def test_completed_render_geometry_composes_clipping_rotation_and_repeated_placements(running_bridge):
    renpy = running_bridge.renpy
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    shared = object()
    widget = _completed_render(80, 40, [shared])
    zoom = types.SimpleNamespace(transform=lambda x, y: (x*.5, y*.5))
    scaled = _completed_render(200, 100, children=[(widget, 40, 60, True, True)], reverse=zoom)
    viewport = _completed_render(100, 50, children=[(widget, 70, -10, True, True)], xclipping=True, yclipping=True)
    rotated_widget = object()
    rotated = _completed_render(100, 100, children=[(_completed_render(40, 20, [rotated_widget]), 0, 0, True, True)],
        reverse=types.SimpleNamespace(transform=lambda x, y: (-y, x)))
    root = _completed_render(800, 600, children=[(scaled, 100, 80, True, True),
        (viewport, 300, 200, True, True), (rotated, 500, 300, True, True)])
    renpy.display.render = types.SimpleNamespace(screen_render=root)
    geometry = running_bridge.globs['_renforge_render_geometry']()
    occurrences = geometry['occurrences'][id(shared)]
    assert [item['bounds'] for item in occurrences] == [
        {'x': 140, 'y': 140, 'width': 40, 'height': 20},
        {'x': 370, 'y': 200, 'width': 30, 'height': 30}]
    assert occurrences[0]['render_path'] != occurrences[1]['render_path']
    assert geometry['occurrences'][id(rotated_widget)][0]['bounds'] == {'x': 480, 'y': 300, 'width': 20, 'height': 40}
    assert not geometry['truncated']
    assert running_bridge.globs['_renforge_render_geometry'](max_nodes=1)['truncated']


@pytest.mark.parametrize('path,modal,blocked', [
    ((0, 1), 'full', True),      # drawn before a full modal screen
    ((2, 0), 'full', False),     # drawn after it, on a higher layer
    ((1, 0, 3), 'full', False),  # inside the modal screen itself
    ((0, 1), 'window', True),    # under a window modal, inside its rectangle
])
def test_modal_blocking_follows_the_engines_draw_order(running_bridge, path, modal, blocked):
    """As Render.take_focuses: a modal render hides what was drawn before it."""
    class CustomRegion:
        def event(self, ev, x, y, st):
            raise AssertionError('inspection must not invoke custom input')

    node = CustomRegion()
    screen = types.SimpleNamespace(layer='screens', zorder=0)
    bounds = {'x': 10, 'y': 20, 'width': 40, 'height': 50}
    inventory = {'nodes': [(node, 'screens', 'region', screen, ())],
        'geometry': {'available': True,
                     'modals': [((1,), modal, {'x': 0, 'y': 0, 'width': 100, 'height': 100})],
                     'occurrences': {id(node): [{'bounds': bounds, 'visible': True,
                                                 'bounds_reason': None, 'render_path': list(path)}]}}}
    candidate_focus = types.SimpleNamespace(widget=node, screen=screen)
    record = {'layer': 'screens', 'semantic': True, 'enabled': True}
    running_bridge.globs['_renforge_mark_coverage']([(candidate_focus, record)], inventory)
    assert record['covered'] is blocked
    assert record['clickable'] is not blocked
    candidates, unclassified = running_bridge.globs['_renforge_input_candidates'](inventory, [])
    assert candidates[0]['modal_blocked'] is blocked
    assert unclassified is not blocked


def test_a_canvas_that_blits_nothing_is_not_visible(running_bridge):
    renpy = running_bridge.renpy
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    empty, drawn = object(), object()
    root = _completed_render(800, 600, children=[
        (_completed_render(800, 600, [empty], mesh=False), 0, 0, True, True),
        (_completed_render(800, 600, [drawn], children=[(_completed_render(40, 40), 100, 100, True, True)]),
         0, 0, True, True)])
    renpy.display.render = types.SimpleNamespace(screen_render=root)
    geometry = running_bridge.globs['_renforge_render_geometry']()
    [hidden] = geometry['occurrences'][id(empty)]
    assert hidden['visible'] is False and hidden['bounds_reason'] == 'renders nothing'
    [shown] = geometry['occurrences'][id(drawn)]
    assert shown['visible'] is True


def test_scene_overflow_compares_text_size_to_int_maximum(running_bridge):
    overflow = running_bridge.globs["_renforge_scene_overflow"](
        _FakeTextDisplayable(300, 40, xmaximum=200)
    )

    assert overflow["available"] is True
    assert overflow["overflow"] is None
    assert overflow["overflow_axes"] == {"x": 100, "y": None}
    assert overflow["overflow_px"] is None
    assert overflow["wrapped"] == {"x": True, "y": False}
    assert overflow["natural"] == {"width": 300, "height": 40}
    assert overflow["rendered"] == {"width": 300, "height": 40}
    assert overflow["constraints"] == {
        "host_xmaximum": 200,
        "subject_xmaximum": 200,
        "host_ymaximum": None,
        "subject_ymaximum": None,
        "effective_xmaximum": 200,
        "effective_ymaximum": None,
        "maximum_source": {"x": "host", "y": None},
    }
    assert overflow["basis"] == (
        "unwrapped text width and rendered wrapped height vs effective pixel maximum"
    )


def test_scene_overflow_reports_unset_maximum(running_bridge):
    overflow = running_bridge.globs["_renforge_scene_overflow"](
        _FakeTextDisplayable(300, 40)
    )

    assert overflow == {
        "available": False,
        "reason": "no absolute maximum declared",
        "overflow": None,
        "overflow_px": None,
        "natural": {"width": 300, "height": 40},
        "constraints": {
            "host_xmaximum": None,
            "subject_xmaximum": None,
            "host_ymaximum": None,
            "subject_ymaximum": None,
            "effective_xmaximum": None,
            "effective_ymaximum": None,
            "maximum_source": {"x": None, "y": None},
        },
    }


def test_scene_overflow_does_not_treat_float_maximum_as_pixels(running_bridge):
    overflow_fn = running_bridge.globs["_renforge_scene_overflow"]

    partial = overflow_fn(_FakeTextDisplayable(300, 40, xmaximum=0.5, ymaximum=40))
    assert partial["available"] is False
    assert partial["reason"] == "no absolute x maximum; wrapped height unknown"
    assert partial["natural"] == {"width": 300, "height": 40}
    assert partial["constraints"] == {
        "host_xmaximum": 0.5,
        "subject_xmaximum": 0.5,
        "host_ymaximum": 40,
        "subject_ymaximum": 40,
        "effective_xmaximum": None,
        "effective_ymaximum": 40,
        "maximum_source": {"x": None, "y": "host"},
    }

    float_only = overflow_fn(_FakeTextDisplayable(300, 40, xmaximum=0.5, ymaximum=0.5))
    assert float_only["available"] is False
    assert float_only["reason"] == "no absolute maximum declared"
    assert float_only["overflow"] is None
    assert float_only["overflow_px"] is None
    assert float_only["natural"] == {"width": 300, "height": 40}
    assert float_only["constraints"]["host_xmaximum"] == 0.5
    assert float_only["constraints"]["host_ymaximum"] == 0.5
    assert float_only["constraints"]["effective_xmaximum"] is None
    assert float_only["constraints"]["effective_ymaximum"] is None

    # A relative widget maximum does not shadow the child text's pixel maximum.
    relative_host = overflow_fn(
        _FakeTextButtonDisplayable(
            _FakeTextDisplayable(300, 40, xmaximum=200), xmaximum=0.5
        )
    )
    assert relative_host["constraints"]["host_xmaximum"] == 0.5
    assert relative_host["constraints"]["effective_xmaximum"] == 200
    assert relative_host["constraints"]["maximum_source"] == {"x": "subject", "y": None}


def test_scene_overflow_x_only_marks_y_unmeasured(running_bridge):
    overflow = running_bridge.globs["_renforge_scene_overflow"](
        _FakeTextDisplayable(300, 40, xmaximum=200)
    )

    assert overflow["available"] is True
    assert overflow["complete"] is False
    assert overflow["unmeasured_axes"] == ["y"]
    assert overflow["overflow_axes"] == {"x": 100, "y": None}
    assert overflow["overflow"] is None


def test_scene_overflow_y_only_is_not_a_verdict(running_bridge):
    overflow = running_bridge.globs["_renforge_scene_overflow"](
        _FakeTextDisplayable(300, 40, ymaximum=20)
    )

    assert overflow["available"] is False
    assert overflow["reason"] == "no absolute x maximum; wrapped height unknown"
    assert overflow["overflow"] is None
    assert overflow["overflow_px"] is None


def test_scene_overflow_reads_button_child_text(running_bridge):
    text = _FakeTextDisplayable(280, 20)
    button = _FakeTextButtonDisplayable(text, xmaximum=200, ymaximum=100)
    overflow = running_bridge.globs["_renforge_scene_overflow"](button)

    assert overflow["available"] is True
    assert overflow["overflow"] is False
    assert overflow["overflow_axes"] == {"x": 80, "y": 0}
    assert overflow["overflow_px"] == 0
    assert overflow["wrapped"] == {"x": True, "y": False}
    assert overflow["natural"] == {"width": 280, "height": 20}
    assert overflow["constraints"] == {
        "host_xmaximum": 200,
        "subject_xmaximum": None,
        "host_ymaximum": 100,
        "subject_ymaximum": None,
        "effective_xmaximum": 200,
        "effective_ymaximum": 100,
        "maximum_source": {"x": "host", "y": "host"},
        "padding": {},
        "margin": {},
    }


def test_scene_overflow_does_not_call_horizontal_wrapping_an_overflow(running_bridge):
    # The paragraph wraps but still fits vertically, so it is not clipped.
    text = _FakeWrappingTextDisplayable(320, 20, 200, 60)
    button = _FakeTextButtonDisplayable(text, xmaximum=200, ymaximum=100)

    overflow = running_bridge.globs["_renforge_scene_overflow"](button)

    assert overflow["available"] is True
    assert overflow["overflow_axes"] == {"x": 120, "y": 0}
    assert overflow["overflow"] is False
    assert overflow["overflow_px"] == 0
    assert overflow["wrapped"] == {"x": True, "y": False}


def test_scene_overflow_measures_the_label_after_an_icon(running_bridge):
    button = _FakeChildrenButtonDisplayable(
        _FakeImageDisplayable(),
        _FakeTextDisplayable(280, 20),
        xmaximum=200,
        ymaximum=100,
    )

    overflow = running_bridge.globs["_renforge_scene_overflow"](button)

    assert overflow["available"] is True
    assert overflow["natural"] == {"width": 280, "height": 20}
    assert overflow["overflow_axes"] == {"x": 80, "y": 0}
    assert overflow["overflow"] is False
    assert overflow["overflow_px"] == 0


def test_scene_overflow_measures_wrapped_height_against_inner_box(running_bridge):
    # A caption wider than the button wraps; the wrapped height must be
    # compared with the button maximum instead of the unwrapped height.
    text = _FakeWrappingTextDisplayable(320, 20, 200, 160)
    button = _FakeTextButtonDisplayable(text, xmaximum=200, ymaximum=100)
    overflow = running_bridge.globs["_renforge_scene_overflow"](button)

    assert overflow["available"] is True
    assert overflow["natural"] == {"width": 320, "height": 20}
    assert overflow["rendered"] == {"width": 200, "height": 160}
    assert overflow["overflow_axes"] == {"x": 120, "y": 60}
    assert overflow["overflow_px"] == 60
    assert overflow["overflow"] is True
    assert overflow["wrapped"] == {"x": True, "y": True}


def test_scene_overflow_subtracts_integer_button_padding(running_bridge):
    text = _FakeTextDisplayable(280, 20)
    button = _FakeTextButtonDisplayable(
        text, xmaximum=300, left_padding=20, right_padding=20, left_margin=0.5
    )
    overflow = running_bridge.globs["_renforge_scene_overflow"](button)

    assert overflow["overflow_axes"] == {"x": 20, "y": None}
    assert overflow["overflow_px"] is None
    assert overflow["constraints"]["effective_xmaximum"] == 260
    assert overflow["constraints"]["padding"] == {"left": 20, "right": 20}
    # A non-integer margin is recorded nowhere and never subtracted.
    assert overflow["constraints"]["margin"] == {}


def test_scene_overflow_subtracts_integer_button_margins(running_bridge):
    text = _FakeTextDisplayable(280, 20)
    button = _FakeTextButtonDisplayable(
        text, xmaximum=300, left_margin=15, right_margin=15
    )
    overflow = running_bridge.globs["_renforge_scene_overflow"](button)

    assert overflow["overflow_axes"] == {"x": 10, "y": None}
    assert overflow["constraints"]["effective_xmaximum"] == 270
    assert overflow["constraints"]["margin"] == {"left": 15, "right": 15}
    assert overflow["constraints"]["padding"] == {}


def test_scene_overflow_uses_child_text_maximum_when_host_has_none(running_bridge):
    text = _FakeTextDisplayable(300, 40, xmaximum=200)
    button = _FakeTextButtonDisplayable(text)
    overflow = running_bridge.globs["_renforge_scene_overflow"](button)

    assert overflow["available"] is True
    assert overflow["overflow_axes"] == {"x": 100, "y": None}
    assert overflow["constraints"]["host_xmaximum"] is None
    assert overflow["constraints"]["subject_xmaximum"] == 200
    assert overflow["constraints"]["effective_xmaximum"] == 200
    assert overflow["constraints"]["maximum_source"] == {"x": "subject", "y": None}


def test_scene_overflow_takes_tighter_of_host_and_subject_maximums(running_bridge):
    # Ren'Py applies the host box maximum and the child Text maximum together,
    # so the effective ceiling is the tighter of the two, not the host one.
    text = _FakeTextDisplayable(280, 20, xmaximum=120)
    button = _FakeTextButtonDisplayable(text, xmaximum=300)
    overflow = running_bridge.globs["_renforge_scene_overflow"](button)

    assert overflow["available"] is True
    assert overflow["overflow"] is None
    assert overflow["overflow_axes"] == {"x": 160, "y": None}
    assert overflow["overflow_px"] is None
    assert overflow["constraints"]["host_xmaximum"] == 300
    assert overflow["constraints"]["subject_xmaximum"] == 120
    assert overflow["constraints"]["effective_xmaximum"] == 120
    assert overflow["constraints"]["maximum_source"] == {"x": "both", "y": None}


def test_scene_overflow_keeps_host_maximum_when_it_is_tighter(running_bridge):
    text = _FakeTextDisplayable(280, 20, xmaximum=460)
    button = _FakeTextButtonDisplayable(text, xmaximum=300)
    overflow = running_bridge.globs["_renforge_scene_overflow"](button)

    assert overflow["overflow_axes"] == {"x": 0, "y": None}
    assert overflow["constraints"]["effective_xmaximum"] == 300
    assert overflow["constraints"]["maximum_source"] == {"x": "both", "y": None}


def test_scene_overflow_host_is_subject_uses_its_own_maximum_once(running_bridge):
    # A Text node hosts itself: its maximum applies once and its own padding
    # must never narrow it a second time.
    text = _FakeTextDisplayable(280, 40, xmaximum=200, left_padding=20, right_padding=20)
    overflow = running_bridge.globs["_renforge_scene_overflow"](text)

    assert overflow["available"] is True
    assert overflow["overflow_axes"] == {"x": 80, "y": None}
    assert overflow["constraints"]["host_xmaximum"] == 200
    assert overflow["constraints"]["subject_xmaximum"] == 200
    assert overflow["constraints"]["effective_xmaximum"] == 200
    assert overflow["constraints"]["maximum_source"] == {"x": "host", "y": None}
    assert "padding" not in overflow["constraints"]


def test_scene_overflow_unavailable_keeps_null_legacy_keys(running_bridge):
    overflow = running_bridge.globs["_renforge_scene_overflow"](object())

    assert overflow == {
        "available": False,
        "reason": "no text subject",
        "overflow": None,
        "overflow_px": None,
    }


def test_scene_overflow_does_not_measure_vertical_text(running_bridge):
    overflow = running_bridge.globs["_renforge_scene_overflow"](
        _FakeTextDisplayable(300, 40, xmaximum=200, vertical=True)
    )

    assert overflow == {
        "available": False,
        "reason": "vertical text is not measured",
        "overflow": None,
        "overflow_px": None,
    }


def test_scene_finalize_attaches_overflow_to_text_button_and_input(running_bridge):
    text = _FakeTextDisplayable(280, 20)
    button = _FakeTextButtonDisplayable(text, xmaximum=200)
    nodes = [
        {"type": "text", "_d": _FakeTextDisplayable(300, 40, xmaximum=250)},
        {"type": "button", "_d": button},
        {"type": "input", "_d": object()},
        {"type": "image", "_d": object()},
    ]

    running_bridge.globs["_renforge_scene_finalize"](nodes, {"overflow"})

    assert nodes[0]["overflow"]["overflow_axes"] == {"x": 50, "y": None}
    assert nodes[1]["overflow"]["available"] is True
    assert nodes[1]["overflow"]["overflow_axes"] == {"x": 80, "y": None}
    assert nodes[2]["overflow"] == {
        "available": False,
        "reason": "no text subject",
        "overflow": None,
        "overflow_px": None,
    }
    assert "overflow" not in nodes[3]
    assert all("_d" not in node for node in nodes)


def test_scene_overflow_has_no_clipped_alias(running_bridge):
    overflow = running_bridge.globs["_renforge_scene_overflow"](
        _FakeTextDisplayable(300, 40, xmaximum=200)
    )

    assert "clipped" not in overflow


def test_scene_style_reports_integer_maximums_only(running_bridge):
    style = running_bridge.globs["_renforge_scene_style"](
        _FakeTextDisplayable(300, 40, xmaximum=200, ymaximum=0.5)
    )

    assert style["xmaximum"] == 200
    assert "ymaximum" not in style


def test_session_info_reports_where_the_game_saves_and_its_home(running_bridge, monkeypatch, tmp_path):
    home_var = "USERPROFILE" if os.name == "nt" else "HOME"
    monkeypatch.setenv(home_var, str(tmp_path / "home"))
    running_bridge.renpy.config.savedir = str(tmp_path / "saves")
    running_bridge.renpy.loadsave = types.SimpleNamespace(
        location=types.SimpleNamespace(
            locations=[
                types.SimpleNamespace(directory=str(tmp_path / "saves")),
                types.SimpleNamespace(directory=str(tmp_path / "game" / "saves")),
            ]
        )
    )

    assert running_bridge.client.session_info() == {
        "savedir": str(tmp_path / "saves"),
        "home": str(tmp_path / "home"),
        "save_locations": [str(tmp_path / "saves"), str(tmp_path / "game" / "saves")],
    }

    # Without a readable location list the bridge says so instead of guessing.
    running_bridge.renpy.config.savedir = None
    running_bridge.renpy.loadsave = types.SimpleNamespace()
    info = running_bridge.client.session_info()
    assert info["savedir"] is None
    assert info["save_locations"] is None


def test_a_successful_load_still_reports_a_failed_rescan(running_bridge):
    def scan():
        raise OSError("savedir unreadable")

    running_bridge.renpy.loadsave = types.SimpleNamespace(
        location=types.SimpleNamespace(scan=scan)
    )
    running_bridge.renpy.can_load = lambda slot: True
    running_bridge.renpy.load = lambda slot: None

    reply = running_bridge.client.load_slot("branch-a")

    assert reply["ok"] is True
    assert reply["rescan_error"] == "OSError: savedir unreadable"


# --- load_slot and engine control flow -----------------------------------------


def _record_business(running_bridge, monkeypatch):
    """Record business events as emitted (an inline restart stops the drain)."""
    globs = running_bridge.globs
    original = globs["_renforge_emit_business"]
    emitted = []

    def record(event_name, **data):
        emitted.append((event_name, data))
        return original(event_name, **data)

    monkeypatch.setitem(globs, "_renforge_emit_business", record)
    return emitted


class _CaughtSignals(list):
    """Signals the stand-in main loop took; ``wait`` blocks until one is recorded."""

    def __init__(self):
        super().__init__()
        self.recorded = threading.Event()

    def wait(self, timeout: float = 10.0) -> bool:
        return self.recorded.wait(timeout)


def _catch_engine_signal(running_bridge, monkeypatch, signal):
    """Let the stand-in main loop take ``signal`` the way Ren'Py's context loop would.

    The drain answers the request before it re-raises, so a test waits on the
    returned list before counting what was caught.
    """
    globs = running_bridge.globs
    drain = globs["renforge_drain_bridge"]
    caught = _CaughtSignals()

    def drain_until_signal():
        try:
            drain()
        except signal as exc:
            caught.append(exc)
            caught.recorded.set()

    monkeypatch.setitem(globs, "renforge_drain_bridge", drain_until_signal)
    return caught


def _restart_on_load(renpy):
    """Make the stand-in ``renpy.load`` raise RestartTopContext, as Ren'Py 8.0/8.1 do inside the drain."""
    RestartTopContext = type("RestartTopContext", (Exception,), {})
    renpy.game = types.SimpleNamespace(RestartTopContext=RestartTopContext)
    renpy.can_load = lambda slot: True

    def load(slot):
        raise RestartTopContext()

    renpy.load = load
    return RestartTopContext


def test_load_without_invoke_in_main_thread_lets_the_engine_restart(running_bridge, monkeypatch):
    """Ren'Py 8.0/8.1 load by raising RestartTopContext inside the drain."""
    renpy = running_bridge.renpy
    restart = _restart_on_load(renpy)
    caught = _catch_engine_signal(running_bridge, monkeypatch, restart)
    emitted = _record_business(running_bridge, monkeypatch)
    monkeypatch.delattr(renpy, "invoke_in_main_thread", raising=False)

    reply = running_bridge.client.load_slot("teams")

    assert reply["ok"] is True
    assert reply["slot"] == "teams" and reply["restarting"] is True
    assert emitted == [("load.completed", {"slot": "teams", "restored_label": None})]
    # The restart reached the engine instead of being reported as an error.
    deadline = time.monotonic() + 10.0
    while not caught and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(caught) == 1


# --- control discovery: roles, readout and focus masks -------------------------


def test_a_dynamic_image_reads_as_the_image_it_resolved_to(running_bridge):
    """An imagebutton idle of "[player_skin]_avatar_idle"."""
    filename = running_bridge.globs["_renforge_displayable_filename"]

    class ImageReference:
        def __init__(self, name):
            self.name = name

    class DynamicImage:
        def __init__(self, name, raw_target=None):
            self.name, self.raw_target, self.target = name, raw_target, None

    assert filename(DynamicImage("[player_skin]_avatar_idle", ImageReference(("mc_dark", "avatar_idle")))) == "mc_dark avatar_idle"
    # Not resolved yet: the template is all there is.
    assert filename(DynamicImage("[player_skin]_avatar_idle")) == "[player_skin]_avatar_idle"


def test_roles_come_from_the_engine_classes_before_names(running_bridge):
    renpy = running_bridge.renpy

    class Viewport:
        pass

    class Scroller(Viewport):
        """A game's own subclass: its name says nothing about its role."""

    renpy.display.viewport = types.SimpleNamespace(Viewport=Viewport)
    role = running_bridge.globs["_renforge_control_role"]
    assert role(None, Scroller()) == "viewport"
    assert role(None, type("SoundBar", (), {})()) == "bar"  # not the engine's: named fallback


def test_readout_follows_image_references_to_shown_text(running_bridge):
    """'show text "..."' is an ImageReference whose target is the Text."""
    renpy = running_bridge.renpy

    class Text:
        def __init__(self, text):
            self.text = text

        def render(self, *args):
            return None

    class ImageReference:
        def __init__(self, target):
            self.target = target

    shown = Text("Do you want to name your character Kai?")
    reference = ImageReference(shown)
    renpy.game = types.SimpleNamespace(context=lambda: types.SimpleNamespace(
        interacting=True,
        scene_lists=types.SimpleNamespace(layers={"master": [types.SimpleNamespace(displayable=reference)]})))
    nodes = running_bridge.globs["_renforge_scene_inventory"]()["nodes"]
    assert any(node is shown for node, *_rest in nodes)


def test_control_facts_carry_the_buttons_tooltip(running_bridge):
    """Image-only buttons are often described only by Ren'Py's ``tooltip`` property."""
    facts = running_bridge.globs["_renforge_control_facts"]

    class Button:
        def __init__(self, tip):
            self._tooltip = tip

        def _get_tooltip(self):
            return self._tooltip

    assert facts(Button("{b}Attack{/b} a single enemy."))["tooltip"] == "Attack a single enemy."
    assert facts(Button(("not", "text")))["tooltip"] is None
    assert facts(object())["tooltip"] is None


def test_a_bar_that_is_not_adjustable_only_shows_a_value(running_bridge):
    """``bar value hp range max_hp`` leaves the adjustment unadjustable, as Ren'Py's focus does."""
    apply_facts = running_bridge.globs["_renforge_control_apply_facts"]

    def bar(adjustable, changed=None):
        adjustment = types.SimpleNamespace(value=40, range=100, step=1, page=10, adjustable=adjustable,
                                           changed=changed, change=lambda value: None)
        return types.SimpleNamespace(adjustment=adjustment, value=None)

    health = apply_facts({"role": "bar"}, bar(None))
    assert health["operations"] == [] and "scroll" not in health
    scrollbar = apply_facts({"role": "bar"}, bar(True))
    assert scrollbar["operations"] == ["value"] and scrollbar["scroll"] is True
    slider = apply_facts({"role": "bar"}, bar(True, changed=lambda value: None))
    assert slider["operations"] == ["value"] and "scroll" not in slider


def test_input_prompt_is_the_text_as_drawn(running_bridge):
    """A prompt asks "(Leave blank for [hero_nick])"; the player sees the name."""
    renpy = running_bridge.renpy
    renpy.substitute = lambda value: value.replace("[hero_nick]", "Sam")
    prompt = running_bridge.globs["_renforge_input_prompt"]
    node = types.SimpleNamespace(scope={"prompt": "{i}Nickname?{/i} (Leave blank for [hero_nick])"})
    assert prompt(node, None) == "Nickname? (Leave blank for Sam)"


def test_focus_masked_buttons_report_the_region_a_click_reaches(running_bridge, monkeypatch):
    """A suspect board: full-screen buttons whose focus_mask is one photo."""
    globs = running_bridge.globs
    photo = types.SimpleNamespace(style=types.SimpleNamespace(focus_mask="portrait mask.webp"))
    plain = types.SimpleNamespace(style=types.SimpleNamespace(focus_mask=None))

    calls = []

    def hit(x, y):
        calls.append((x, y))
        if 1200 <= x < 1500 and 100 <= y < 500:
            return ("displayable", photo)
        return "none"

    monkeypatch.setitem(globs, "_renforge_render_hit", hit)
    monkeypatch.setitem(globs, "_renforge_engine_focus_ids", lambda: set())
    screen = {"x": 0, "y": 0, "width": 1920, "height": 1080}
    masked = {"enabled": True, "bounds": dict(screen)}
    unmasked = {"enabled": True, "bounds": dict(screen)}
    globs["_renforge_mark_coverage"]([(types.SimpleNamespace(widget=photo), masked),
                                      (types.SimpleNamespace(widget=plain), unmasked)])
    assert masked["clickable"] is True and masked["covered"] is False
    point = masked["click_point"]
    assert 1200 <= point["x"] < 1500 and 100 <= point["y"] < 500
    bounds = masked["bounds"]
    # Encloses the photo, within one grid step.
    assert 1170 <= bounds["x"] <= 1200 and 70 <= bounds["y"] <= 100
    assert 1500 <= bounds["x"] + bounds["width"] <= 1530 and 500 <= bounds["y"] + bounds["height"] <= 530
    # Without a mask, the probes' verdict stands.
    assert unmasked["clickable"] is False and unmasked["bounds"] == screen
    # Observing the same interaction again reuses the scan.
    scanned = len(calls)
    again = {"enabled": True, "bounds": dict(screen)}
    globs["_renforge_mark_coverage"]([(types.SimpleNamespace(widget=photo), again)])
    assert again["click_point"] == point and len(calls) - scanned == 9


def test_a_new_frame_scans_focus_masks_again(running_bridge, monkeypatch):
    """A mask that changes shape within one interaction: the old frame's point is not reused."""
    globs = running_bridge.globs
    renpy = running_bridge.renpy
    photo = types.SimpleNamespace(style=types.SimpleNamespace(focus_mask="portrait mask.webp"))
    region = {"x": (1200, 1500)}

    def hit(x, y):
        if region["x"][0] <= x < region["x"][1] and 100 <= y < 500:
            return ("displayable", photo)
        return "none"

    monkeypatch.setitem(globs, "_renforge_render_hit", hit)
    monkeypatch.setitem(globs, "_renforge_engine_focus_ids", lambda: set())
    monkeypatch.setattr(renpy.display, "render", types.SimpleNamespace(screen_render=object()), raising=False)
    screen = {"x": 0, "y": 0, "width": 1920, "height": 1080}

    def scan():
        element = {"enabled": True, "bounds": dict(screen)}
        globs["_renforge_mark_coverage"]([(types.SimpleNamespace(widget=photo), element)])
        return element

    assert 1200 <= scan()["click_point"]["x"] < 1500
    region["x"] = (600, 900)  # no fixed probe lands here
    # The same frame still reuses its scan.
    assert 1200 <= scan()["click_point"]["x"] < 1500
    renpy.display.render.screen_render = object()
    moved = scan()
    assert moved["clickable"] is True and 600 <= moved["click_point"]["x"] < 900


def test_a_masked_button_on_its_own_modal_screen_is_not_covered(running_bridge, monkeypatch):
    """`call screen` (modal) of full-screen masked imagebuttons.

    Points the mask leaves open fall to the modal screen itself, which is not
    a screen above the button.
    """
    globs = running_bridge.globs
    art = types.SimpleNamespace(style=types.SimpleNamespace(focus_mask=True))

    def hit(x, y):
        if 300 <= x < 900 and 600 <= y < 900:
            return ("displayable", art)
        return "modal"

    monkeypatch.setitem(globs, "_renforge_render_hit", hit)
    monkeypatch.setitem(globs, "_renforge_engine_focus_ids", lambda: set())
    screen = {"x": 0, "y": 0, "width": 1920, "height": 1080}
    own_modal = {"enabled": True, "bounds": dict(screen)}
    blocked = {"enabled": True, "bounds": dict(screen)}
    inventory = {"geometry": {"available": True, "occurrences": {}, "modals": ()}}
    monkeypatch.setitem(globs, "_renforge_engine_modal_blocked", lambda widget, inv: False)
    globs["_renforge_mark_coverage"]([(types.SimpleNamespace(widget=art), own_modal)], inventory)
    assert own_modal["clickable"] is True and own_modal["covered"] is False
    assert 300 <= own_modal["click_point"]["x"] < 900
    # A modal screen above the button still covers it.
    monkeypatch.setitem(globs, "_renforge_engine_modal_blocked", lambda widget, inv: True)
    globs["_renforge_mark_coverage"]([(types.SimpleNamespace(widget=object()), blocked)], inventory)
    assert blocked["covered"] is True and blocked["clickable"] is False


def test_button_label_skips_text_the_game_keeps_hidden(running_bridge, monkeypatch):
    """Menu buttons hold a hover card whose text is at alpha 0."""
    renpy = running_bridge.renpy
    globs = running_bridge.globs

    class Transform:
        def __init__(self, child, alpha=1.0, zoom=1.0):
            self.child, self.alpha, self.zoom = child, alpha, zoom

        def visit(self):
            return [self.child]

    class Text:
        def __init__(self, text):
            self.text = [text]

    class Fixed:
        def __init__(self, *children):
            self.children = list(children)

        def visit(self):
            return self.children

    monkeypatch.setattr(renpy.display, "transform", types.SimpleNamespace(Transform=Transform), raising=False)
    monkeypatch.setitem(globs, "_renforge_control_text_string", lambda node: node.text[0])
    button = Fixed(Transform(Text("Start")), Transform(Fixed(Text("New Content!"), Text("Start")), alpha=0.0))
    assert globs["_renforge_child_text"](button) == "Start"


# --- load_slot and engine control flow, continued ------------------------------


def test_a_deferred_load_reports_load_completed_once(running_bridge, monkeypatch):
    """From Ren'Py 8.2 the load runs later, from the engine's invoke queue.

    The handler already reported it; the queued load raising the engine's
    restart must not report a second, uncorrelated load.completed.
    """
    renpy = running_bridge.renpy
    restart = _restart_on_load(renpy)
    emitted = _record_business(running_bridge, monkeypatch)
    queued = []
    monkeypatch.setattr(renpy, "invoke_in_main_thread", lambda fn, *args, **kwargs: queued.append(fn), raising=False)

    reply = running_bridge.client.load_slot("branch-a")
    assert reply["ok"] is True and "restarting" not in reply
    assert len(queued) == 1
    with pytest.raises(restart) as raised:
        queued[0]()
    assert not hasattr(raised.value, "renforge_result")
    assert [name for name, _data in emitted] == ["load.completed"]


def test_an_inline_load_restart_keeps_the_rescan_warning(running_bridge, monkeypatch):
    """A failed rescan with a slot Ren'Py still lists: the restart reply says so."""
    renpy = running_bridge.renpy
    restart = _restart_on_load(renpy)
    _catch_engine_signal(running_bridge, monkeypatch, restart)

    def scan():
        raise OSError("savedir unreadable")

    monkeypatch.setattr(renpy, "loadsave", types.SimpleNamespace(location=types.SimpleNamespace(scan=scan)),
                        raising=False)
    monkeypatch.delattr(renpy, "invoke_in_main_thread", raising=False)
    reply = running_bridge.client.load_slot("teams")
    assert reply["ok"] is True and reply["restarting"] is True
    assert reply["rescan_error"] == "OSError: savedir unreadable"


@pytest.mark.parametrize("name", ["RestartContext", "RestartTopContext", "FullRestartException",
                                  "UtterRestartException", "QuitException",
                                  "JumpOutException", "EndReplay"])
def test_engine_restart_and_quit_signals_are_control_flow(running_bridge, monkeypatch, name):
    """A restart, quit, Start() or End Replay raised inside a request reaches the engine; it is not an error."""
    signal = type(name, (Exception,), {})
    monkeypatch.setattr(running_bridge.renpy, "game", types.SimpleNamespace(**{name: signal}), raising=False)
    is_control_flow = running_bridge.globs["_renforge_is_script_control_flow"]
    assert is_control_flow(signal()) is True
    assert is_control_flow(RuntimeError("boom")) is False


@pytest.mark.parametrize("module,name", [("renpy.execution", "RestartContext"),
                                         ("renpy.execution", "RestartTopContext"),
                                         ("renpy.rollback", "RollbackException"),
                                         ("renpy.rollback", "UnfreezeException")])
def test_ren_py_8_5_signals_outside_renpy_game_reach_the_engine_with_a_reply(running_bridge, monkeypatch,
                                                                             module, name):
    """8.5 raises these from renpy.execution and renpy.rollback, as BaseException; a click still gets its reply."""
    import sys

    signal = type(name, (BaseException,), {})
    monkeypatch.setattr(running_bridge.renpy, "game", types.SimpleNamespace(), raising=False)
    monkeypatch.setitem(sys.modules, module, types.SimpleNamespace(**{name: signal}))
    assert running_bridge.globs["_renforge_is_script_control_flow"](signal()) is True
    caught = _catch_engine_signal(running_bridge, monkeypatch, signal)

    def click(payload):
        raise signal()

    monkeypatch.setitem(running_bridge.globs["_RENFORGE_HANDLERS"], "click_element", click)
    reply = running_bridge.client.request("click_element", {"text": "Back"})

    assert reply == {"ok": True, "ended_interaction": True}
    assert caught.wait(2.0)
    assert len(caught) == 1


def test_a_base_exception_that_is_no_signal_is_answered_as_an_error_and_raised(running_bridge, monkeypatch):
    """SystemExit and the like are not swallowed, but the request still gets a reply."""
    class Stop(BaseException):
        pass

    caught = _catch_engine_signal(running_bridge, monkeypatch, Stop)

    def click(payload):
        raise Stop("shutting down")

    monkeypatch.setitem(running_bridge.globs["_RENFORGE_HANDLERS"], "click_element", click)
    reply = running_bridge.client.request("click_element", {"text": "Back"})

    assert reply == {"error": "Stop: shutting down"}
    assert caught.wait(2.0)
    assert len(caught) == 1


def test_an_inline_load_that_fails_reports_the_error_and_no_load(running_bridge, monkeypatch):
    renpy = running_bridge.renpy
    renpy.can_load = lambda slot: True

    def load(slot):
        raise RuntimeError("corrupt save")

    renpy.load = load
    emitted = _record_business(running_bridge, monkeypatch)
    monkeypatch.delattr(renpy, "invoke_in_main_thread", raising=False)
    reply = running_bridge.client.load_slot("teams")
    assert reply["ok"] is False and "corrupt save" in reply["error"], reply
    assert [name for name, _data in emitted if name == "load.completed"] == []


# --- Ren'Py 8.0-8.2 callback shapes ---------------------------------------------


def test_the_bridge_starts_on_ren_py_8_0_without_a_label_callback_list(tmp_path, monkeypatch):
    """8.0 has the single config.label_callback; the bridge chains the game's own."""
    import bridge_harness

    original = bridge_harness._fake_renpy
    made = {}
    game_labels = []

    def renpy_8_0(store):
        renpy = original(store)
        del renpy.config.label_callbacks
        renpy.config.label_callback = lambda name, abnormal: game_labels.append(name)
        made["renpy"] = renpy
        return renpy

    monkeypatch.setattr(bridge_harness, "_fake_renpy", renpy_8_0)
    _project_root, bridge, stderr = _exec_bridge_with_env(
        tmp_path, monkeypatch, env={"RENFORGE_BRIDGE_TOKEN": "b" * 64, "RENFORGE_BRIDGE_SESSION_ID": "a" * 32})
    try:
        assert bridge is not None, stderr.getvalue()
        made["renpy"].config.label_callback("start", False)
        assert bridge.current_label == "start"
        assert game_labels == ["start"]
    finally:
        if bridge is not None:
            bridge.stop.set()


def test_dialogue_is_recorded_when_the_say_callback_carries_no_text(running_bridge):
    """8.0-8.2 call character callbacks without ``what``; the line is on _last_say_what."""
    import sys

    bridge = sys.modules["_renforge_runtime"].bridge
    on_say = running_bridge.renpy.config.all_character_callbacks[-1]
    running_bridge.store._last_say_what = "An older engine's line."
    on_say("begin", interact=True, type="say")
    assert bridge.last_say == "An older engine's line."
    # 8.3+ pass the text itself, which wins.
    on_say("begin", interact=True, type="say", what="A newer engine's line.")
    assert bridge.last_say == "A newer engine's line."


def _say_statement(running_bridge, monkeypatch, *, who, raw, recorded):
    """Stand in for an 8.0-8.2 say statement: what the engine stores before the callbacks run."""
    renpy = running_bridge.renpy
    node = types.SimpleNamespace(who=who, what=raw)
    context = types.SimpleNamespace(current=("game/script.rpy", 1, 1))
    game = types.SimpleNamespace(**vars(getattr(renpy, "game", types.SimpleNamespace())))
    game.context = lambda: context
    game.script = types.SimpleNamespace(lookup=lambda name: node)
    monkeypatch.setattr(renpy, "game", game, raising=False)
    monkeypatch.setattr(renpy.config, "extend_interjection", "{fast}", raising=False)
    running_bridge.store._last_raw_what = raw
    running_bridge.store._last_say_what = recorded


def test_an_extend_on_an_older_engine_records_the_extended_line(running_bridge, monkeypatch):
    """8.0-8.2: extend does not record its line before the callbacks, so _last_say_what is the previous one."""
    import sys

    bridge = sys.modules["_renforge_runtime"].bridge
    on_say = running_bridge.renpy.config.all_character_callbacks[-1]
    _say_statement(running_bridge, monkeypatch, who="e", raw="Hello", recorded="Hello")
    on_say("begin", interact=True, type="say")
    assert bridge.last_say == "Hello"
    _say_statement(running_bridge, monkeypatch, who="extend", raw=" again", recorded="Hello")
    on_say("begin", interact=True, type="say")
    # The line extend shows, as 8.3+ pass it in ``what``.
    assert bridge.last_say == "Hello{fast} again"
    assert running_bridge.client.get_state().get("dialogue") == "Hello{fast} again"


def test_an_alias_of_extend_on_an_older_engine_extends_too(running_bridge, monkeypatch):
    """8.0-8.2: ``define more = extend`` extends the previous line like ``extend`` itself."""
    import sys

    bridge = sys.modules["_renforge_runtime"].bridge
    on_say = running_bridge.renpy.config.all_character_callbacks[-1]
    extend = object()
    monkeypatch.setattr(running_bridge.store, "extend", extend, raising=False)
    monkeypatch.setattr(running_bridge.store, "more", extend, raising=False)
    monkeypatch.setattr(running_bridge.store, "other", object(), raising=False)
    _say_statement(running_bridge, monkeypatch, who="more", raw=" again", recorded="Hello")
    on_say("begin", interact=True, type="say")
    assert bridge.last_say == "Hello{fast} again"
    # Any other sayer shows only its own line.
    _say_statement(running_bridge, monkeypatch, who="other", raw="New line", recorded="Hello")
    on_say("begin", interact=True, type="say")
    assert bridge.last_say == "New line"


def test_a_sayer_that_does_not_record_its_line_is_still_recorded(running_bridge, monkeypatch):
    """A character with record_say=False (like ``centered``) leaves _last_say_what at the previous line."""
    import sys

    bridge = sys.modules["_renforge_runtime"].bridge
    on_say = running_bridge.renpy.config.all_character_callbacks[-1]
    _say_statement(running_bridge, monkeypatch, who="centered", raw="Chapter Two", recorded="An earlier line.")
    on_say("begin", interact=True, type="say")
    assert bridge.last_say == "Chapter Two"


def test_an_older_engine_line_is_reported_as_written_without_running_game_code(running_bridge, monkeypatch):
    """8.0-8.2 keep only the written line; substituting it again would run its [expressions] once more."""
    import sys

    bridge = sys.modules["_renforge_runtime"].bridge
    counter = {"value": 1}  # the engine already substituted the line once, for display

    def substitute(text, scope=None, force=False, translate=True):
        counter["value"] += 1  # like [next_line_number()]: each substitution advances game state
        return text.replace("[next_line_number()]", str(counter["value"])), True

    monkeypatch.setattr(running_bridge.renpy, "substitutions", types.SimpleNamespace(substitute=substitute),
                        raising=False)
    on_say = running_bridge.renpy.config.all_character_callbacks[-1]
    _say_statement(running_bridge, monkeypatch, who="e", raw="Line [next_line_number()].",
                   recorded="Line [next_line_number()].")
    on_say("begin", interact=True, type="say")
    on_say("show", interact=True, type="say")
    assert counter["value"] == 1
    assert bridge.last_say == "Line [next_line_number()]."
    # extend still shows the previous line plus its own text, as written.
    _say_statement(running_bridge, monkeypatch, who="extend", raw=" More [next_line_number()].",
                   recorded="Line [next_line_number()].")
    on_say("begin", interact=True, type="say")
    assert counter["value"] == 1
    assert bridge.last_say == "Line [next_line_number()].{fast} More [next_line_number()]."


def test_inline_quick_load_preserves_completion_and_restart(running_bridge, monkeypatch):
    renpy = running_bridge.renpy
    restart = _restart_on_load(renpy)
    caught = _catch_engine_signal(running_bridge, monkeypatch, restart)
    emitted = _record_business(running_bridge, monkeypatch)
    monkeypatch.delattr(renpy, "invoke_in_main_thread", raising=False)
    monkeypatch.setattr(renpy, "run", lambda action: renpy.load("quick-1"))
    reply = running_bridge.client.control("quick_load", interaction_id="quick-now")
    assert caught.wait() and len(caught) == 1
    assert reply["ok"] and reply["restarting"] and reply["ended_interaction"]
    assert reply["action"] == "quick_load" and reply["interaction_id"] == "quick-now"
    assert reply["effect"]["event"] == "quick_load.completed"
    assert [name for name, _ in emitted] == ["quick_load.completed"]


def test_older_engine_unknown_python_say_clears_previous_statement(running_bridge, monkeypatch):
    on_say = running_bridge.renpy.config.all_character_callbacks[-1]
    _say_statement(running_bridge, monkeypatch, who=None, raw="Previous", recorded="Previous")
    on_say("begin")
    assert running_bridge.client.get_state()["dialogue"] == "Previous"
    _say_statement(running_bridge, monkeypatch, who=None, raw="", recorded="Previous")
    on_say("begin")
    on_say("show")
    assert running_bridge.client.get_state().get("dialogue") is None
