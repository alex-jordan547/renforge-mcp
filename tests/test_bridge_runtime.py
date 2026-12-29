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
    _arm_stable_interaction,
    _FakeFocus,
    _FakeInput,
    _FakeWidget,
    _completed_render,
    _count_inventories,
    _exec_bridge_with_env,
    _fake_renpy,
    _load_bridge_body,
    _menu_entry,
    _native_skip_setup,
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


def test_a_menu_listing_names_its_frame_and_select_choice_refuses_its_index_after_a_change(running_bridge):
    """A HUD control that goes away shifts the listed indexes: the listing's frame guard refuses the old index."""
    focus_list = running_bridge.renpy.display.focus.focus_list
    menu_items = [
        _menu_entry("Alpha choice", object()),
        _menu_entry("Beta choice", object()),
    ]
    menu = types.SimpleNamespace(screen_name=("story_menu", None), scope={"items": menu_items})
    running_bridge.renpy.get_screen = {"story_menu": menu}.get
    for focus, item in zip(focus_list[1:3], menu_items):
        focus.screen_name = "story_menu"
        focus.screen = menu
        focus.widget.clicked = item.action
    hud = _FakeFocus("Map", 300, 0, 60, 20)
    focus_list.insert(1, hud)
    controls = list(focus_list)
    _arm_stable_interaction(running_bridge, generation=5)
    focus_list[:] = controls

    listed = running_bridge.client.list_menu_choices_info()
    assert [(item["index"], item["text"]) for item in listed["choices"]] == [(1, "Alpha choice"), (2, "Beta choice")]
    assert isinstance(listed["observation_id"], str) and listed["observation_id"]

    focus_list.remove(hud)
    stale = running_bridge.client.select_choice(index=2, observation_id=listed["observation_id"])
    assert stale["ok"] is False and stale["error"] == "stale"

    fresh = running_bridge.client.list_menu_choices_info()
    beta = fresh["choices"][1]
    reply = running_bridge.client.select_choice(text=beta["text"], index=beta["index"],
                                                observation_id=fresh["observation_id"])
    assert reply.get("ok") is True and reply["text"] == "Beta choice", reply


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


def test_a_menu_entry_with_no_focus_rectangle_runs_its_action_and_is_never_pointed_at(running_bridge):
    """A clipped entry: every tool lists it, the choice tools run its action, hover refuses it."""
    import sys

    renpy = running_bridge.renpy
    focus_list = renpy.display.focus.focus_list
    focus_list[1].screen_name = "story_menu"
    focus_list[2].screen_name = "story_menu"
    ran = []

    class Choose:
        def __init__(self, name):
            self.name = name

        def __call__(self):
            ran.append(self.name)

    menu_items = [
        _menu_entry("Alpha choice", Choose("alpha")),
        _menu_entry("Beta choice", Choose("beta")),
        # Clipped by its viewport: Ren'Py has no focus rectangle for it.
        _menu_entry("Gamma choice", Choose("gamma")),
    ]
    menu = types.SimpleNamespace(screen_name=("story_menu", None), scope={"items": menu_items})
    renpy.get_screen = {"story_menu": menu}.get
    focus_list[1].screen = menu
    focus_list[2].screen = menu
    focus_list[1].widget.clicked = menu_items[0].action
    focus_list[2].widget.clicked = menu_items[1].action
    renpy.display.behavior.run = lambda action: action()
    client = running_bridge.client

    clipped = [item for item in client.list_ui_elements() if item.get("text") == "Gamma choice"]
    assert len(clipped) == 1 and clipped[0]["semantic"] is True and clipped[0]["bounds"] is None
    assert [choice["text"] for choice in client.list_menu_choices()] == [
        "Alpha choice", "Beta choice", "Gamma choice"]
    assert "Gamma choice" in [choice["text"] for choice in client.list_choices()]
    reply = client.request("hover_element", {"id": clipped[0]["control_id"]})
    assert reply["ok"] is False and reply["error"] == "UI element has no pointer target", reply

    # Running an action needs a settled frame; the refusal shows the frame.
    renpy.game = types.SimpleNamespace(context=lambda: types.SimpleNamespace(interacting=False))
    refused = client.select_choice(text="Gamma choice")
    assert refused["ok"] is False and refused["error"] == "unstable"
    assert refused["observation"]["stable"] is False
    refused = client.click_element(id=clipped[0]["control_id"])
    assert refused["ok"] is False and refused["error"] == "unstable"
    assert ran == []

    renpy.game = types.SimpleNamespace(context=lambda: types.SimpleNamespace(
        interacting=True, scene_lists=types.SimpleNamespace(layers={})))
    renpy.display.interface.ongoing_transition = {}
    sys.modules["_renforge_runtime"].bridge.observe_generation = 3
    chosen = client.select_choice(text="Gamma choice")
    assert chosen["ok"] is True and chosen["via"] == "action", chosen
    clicked = client.click_element(id=clipped[0]["control_id"])
    assert clicked["ok"] is True and clicked["via"] == "action", clicked
    assert ran == ["gamma", "gamma"]
    assert renpy._clicks == []


def test_a_menu_button_runs_its_whole_action_list(running_bridge):
    """``action [SetVariable(...), i.action]``: choosing the entry runs every action, as a click does."""
    import sys

    renpy = running_bridge.renpy
    focus_list = renpy.display.focus.focus_list
    focus_list[1].screen_name = "story_menu"
    ran = []

    class Record:
        def __init__(self, name):
            self.name = name

        def __call__(self):
            ran.append(self.name)

    item = _menu_entry("Alpha choice", Record("alpha"))
    menu = types.SimpleNamespace(screen_name=("story_menu", None), scope={"items": [item]})
    renpy.get_screen = {"story_menu": menu}.get
    focus_list[1].screen = menu
    focus_list[1].widget = type("Button", (_FakeWidget,), {})("Alpha choice")
    focus_list[1].widget.clicked = [Record("picked"), item.action]
    renpy.display.behavior.run = lambda action: [each() for each in action][-1] if isinstance(action, list) else action()
    renpy.game = types.SimpleNamespace(context=lambda: types.SimpleNamespace(
        interacting=True, scene_lists=types.SimpleNamespace(layers={})))
    renpy.display.interface.ongoing_transition = {}
    sys.modules["_renforge_runtime"].bridge.observe_generation = 3
    client = running_bridge.client

    first = client.observe(screenshot=False)
    # The screen rebuilds its action list on every redraw: an equal new list.
    focus_list[1].widget.clicked = [Record("picked"), item.action]
    assert client.observe(screenshot=False)["observation_id"] == first["observation_id"]

    chosen = client.select_choice(text="Alpha choice")
    assert chosen["ok"] is True and chosen["via"] == "action", chosen
    assert chosen["text"] == "Alpha choice"
    element = next(entry for entry in client.list_ui_elements() if entry.get("text") == "Alpha choice")
    clicked = client.click_element(id=element["control_id"])
    assert clicked.get("ok") is True and clicked.get("via") == "action", (clicked, element)
    assert ran == ["picked", "alpha", "picked", "alpha"]
    assert renpy._clicks == []


def test_a_clipped_menu_button_the_game_made_insensitive_is_listed_disabled(running_bridge, monkeypatch):
    """``sensitive False`` on the button disables it, and the actions beside the item's with it."""
    globs = running_bridge.globs
    monkeypatch.setattr(running_bridge.renpy.display.behavior, "is_sensitive", lambda action: True, raising=False)
    item_action = object()
    owner = types.SimpleNamespace(screen_name=("story_menu", None), layer="screens")

    def entry(sensitive):
        button = types.SimpleNamespace(action=[object(), item_action], sensitive=sensitive,
                                       is_sensitive=lambda: sensitive)
        pairs = []
        globs["_renforge_add_unmatched_menu_entries"](
            pairs, [(owner, 0, "Alpha choice", item_action)],
            {"nodes": [(button, "screens", "story_menu", owner, ())]})
        [(_focus, record)] = pairs
        return record

    disabled = entry(False)
    assert disabled["enabled"] is False and disabled["clickable"] is False
    enabled = entry(True)
    assert enabled["enabled"] is True and enabled["clickable"] is True


def test_a_clipped_menu_button_that_wraps_its_item_runs_the_wrapper(running_bridge, monkeypatch):
    """``action Function(on_choice, item=i)``: the clipped entry runs the callback, as a click would."""
    globs = running_bridge.globs
    monkeypatch.setattr(running_bridge.renpy.display.behavior, "is_sensitive", lambda action: True, raising=False)
    item = _menu_entry("Alpha choice", object())
    owner = types.SimpleNamespace(screen_name=("story_menu", None), layer="screens")
    wrapper = types.SimpleNamespace(args=(), kwargs={"item": item})
    button = types.SimpleNamespace(action=wrapper, sensitive=None, is_sensitive=lambda: True)
    pairs = []
    globs["_renforge_add_unmatched_menu_entries"](
        pairs, [(owner, 0, "Alpha choice", item.action)],
        {"nodes": [(button, "screens", "story_menu", owner, ())]})
    [(focus, record)] = pairs
    assert globs["_renforge_focus_action_value"](focus) is wrapper
    assert record["enabled"] is True and record["menu_index"] == 0


def test_a_clipped_choice_observation_changes_with_its_button_actions(running_bridge, monkeypatch):
    """A redraw that changes the clipped button's other actions invalidates a guarded choice.

    An equal rebuilt list (new objects, same values) keeps the observation.
    """
    import sys

    globs = running_bridge.globs
    renpy = running_bridge.renpy
    monkeypatch.setattr(renpy.display.behavior, "is_sensitive", lambda action: True, raising=False)
    ran = []

    class SetVariable:
        def __init__(self, name, value):
            self.name, self.value = name, value

        def __call__(self):
            ran.append((self.name, self.value))

    item_action = SetVariable("chose", "alpha")
    owner = types.SimpleNamespace(screen_name=("story_menu", None), layer="screens")
    state = {"picked": 1}

    def pairs_now(inventory=None):
        button = types.SimpleNamespace(action=[SetVariable("picked", state["picked"]), item_action],
                                       sensitive=None, is_sensitive=lambda: True)
        pairs = []
        globs["_renforge_add_unmatched_menu_entries"](
            pairs, [(owner, 0, "Alpha choice", item_action)],
            {"nodes": [(button, "screens", "story_menu", owner, ())]})
        assigned = sys.modules["_renforge_runtime"].interaction.assign_control_ids([pairs[0][1]])
        pairs[0][1].update(assigned[0])
        return pairs, False

    monkeypatch.setitem(globs, "_renforge_control_focus_pairs", pairs_now)
    renpy.display.behavior.run = lambda action: [each() for each in action][-1] if isinstance(action, list) else action()
    renpy.game = types.SimpleNamespace(context=lambda: types.SimpleNamespace(
        interacting=True, scene_lists=types.SimpleNamespace(layers={})))
    renpy.display.interface.ongoing_transition = {}
    sys.modules["_renforge_runtime"].bridge.observe_generation = 3
    client = running_bridge.client

    first = client.observe(screenshot=False)["observation_id"]
    assert client.observe(screenshot=False)["observation_id"] == first
    state["picked"] = 2
    refused = client.select_choice(text="Alpha choice", observation_id=first)
    assert refused["ok"] is False and refused["error"] == "stale", refused
    assert ran == []


def test_a_control_with_no_action_and_no_point_is_refused_by_the_click_tools(running_bridge, monkeypatch):
    """Neither an action the bridge runs nor a point to click: refused by name, never an internal error."""
    renpy = running_bridge.renpy
    record = {"id": "story/hidden", "control_id": "story/hidden", "text": "Hidden", "role": "button",
              "enabled": True, "semantic": False, "operations": ["click"], "bounds": None,
              "click_point": None}
    pairs = [(types.SimpleNamespace(widget=_FakeWidget("Hidden")), record)]
    monkeypatch.setitem(running_bridge.globs, "_renforge_focusable_elements", lambda *a, **k: list(pairs))
    raw = {"ok": True, "interaction": 1, "stable": True, "session_id": running_bridge.session_id}
    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw",
                        lambda *a, **k: (dict(raw), list(pairs)) if k.get("with_pairs") else dict(raw))
    client = running_bridge.client

    reply = client.request("click_element", {"id": "story/hidden"})
    assert reply["ok"] is False and reply["error"] == "UI element has no pointer target", reply
    assert client.select_choice(text="Hidden") == {"ok": False, "error": "no pointer target"}
    assert renpy._clicks == []


def test_select_choice_runs_an_action_only_for_a_control_with_a_click_operation(running_bridge, monkeypatch):
    """A semantic record without ``click`` (an input, say) is not run as an action, as click_element decides."""
    ran = []
    record = {"id": "story/name", "control_id": "story/name", "text": "Name", "role": "input",
              "enabled": True, "semantic": True, "operations": ["text"], "bounds": None,
              "click_point": None}
    focus = types.SimpleNamespace(widget=None, screen=None, menu_action=lambda: ran.append(1))
    pairs = [(focus, record)]
    raw = {"ok": True, "interaction": 1, "stable": True, "session_id": running_bridge.session_id}
    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw",
                        lambda *a, **k: (dict(raw), list(pairs)) if k.get("with_pairs") else dict(raw))
    running_bridge.renpy.display.behavior.run = lambda action: action()

    assert running_bridge.client.select_choice(text="Name") == {"ok": False, "error": "no pointer target"}
    assert ran == []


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


def test_select_choice_text_with_its_listed_index_picks_one_of_two_same_captions(running_bridge):
    """The dashboard sends a row's text and index: the index picks among same captions."""
    focus_list = running_bridge.renpy.display.focus.focus_list
    focus_list[2].widget._text = "Alpha choice"
    request = running_bridge.client.request
    alone = request("select_choice", {"text": "Alpha choice", "index": None})
    assert alone["ok"] is False and alone["error"].startswith("ambiguous choice"), alone
    second = request("select_choice", {"text": "Alpha choice", "index": 1})
    assert second["ok"] is True, second
    # Beta's focus is at (10, 40) sized 100x20, so its centre is (60, 50).
    assert running_bridge.renpy._clicks[-1] == (1, 60, 50)
    other = request("select_choice", {"text": "Alpha choice", "index": 2})
    assert other["ok"] is False and other["error"].startswith("ambiguous choice"), other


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


def test_click_at_hash_guard_dict_with_a_width_is_not_a_frame_descriptor(running_bridge):
    """Only a delivered-image descriptor (``original_width``) is validated as a frame."""
    frame_hash = running_bridge.client.screenshot_hash()
    guarded = running_bridge.client.click_at(
        123, 77, expected_screenshot={"sha256": frame_hash, "width": 10, "height": 10})
    assert guarded["ok"] is True, guarded
    assert running_bridge.renpy._clicks[-1] == (1, 123, 77)
    # An empty guard object names no frame: refused, not an unguarded click.
    count = len(running_bridge.renpy._clicks)
    refused = running_bridge.client.click_at(123, 77, expected_frame_id={})
    assert refused["ok"] is False, refused
    assert len(running_bridge.renpy._clicks) == count


def test_click_at_hash_guard_dict_reads_sha256_before_frame_id(running_bridge):
    """A guard object's ``sha256`` governs when it also has a ``frame_id``."""
    frame_hash = running_bridge.client.screenshot_hash()
    stale = "0" * 64
    allowed = running_bridge.client.click_at(
        123, 77, expected_screenshot={"sha256": frame_hash, "frame_id": stale})
    assert allowed["ok"] is True, allowed
    count = len(running_bridge.renpy._clicks)
    refused = running_bridge.client.click_at(
        123, 77, expected_screenshot={"sha256": stale, "frame_id": frame_hash})
    assert refused["ok"] is False, refused
    assert len(running_bridge.renpy._clicks) == count
    # A frame descriptor carries frame_id alone, which still guards.
    framed = running_bridge.client.click_at(123, 77, expected_screenshot={"frame_id": frame_hash})
    assert framed["ok"] is True, framed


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


def test_a_semantic_quick_save_click_reports_its_business_event(running_bridge, monkeypatch):
    """A quick-save control run as an action emits quick_save.completed, as a pointer click does."""
    ran = []
    record = {"id": "quick_menu/QuickSave", "control_id": "quick_menu/QuickSave", "text": "Q.Save",
              "role": "button", "enabled": True, "semantic": True, "operations": ["click"],
              "bounds": None, "click_point": None, "screen": "quick_menu", "action": "QuickSave"}
    focus = types.SimpleNamespace(widget=None, screen=None, menu_action=lambda: ran.append("saved"))
    globs = running_bridge.globs
    monkeypatch.setitem(globs, "_renforge_focusable_elements", lambda *a, **k: [(focus, record)])
    monkeypatch.setitem(globs, "_renforge_observe_stability", lambda: (True, None))
    running_bridge.renpy.display.behavior.run = lambda action: action()

    reply = running_bridge.client.request("click_element", {"id": "quick_menu/QuickSave", "interaction_id": "qs-2"})
    assert reply["ok"] is True and reply["via"] == "action" and reply["action"] == "QuickSave", reply
    assert ran == ["saved"]
    business = [e for e in running_bridge.client.poll_events()["events"] if e.get("type") == "quick_save.completed"]
    assert business and business[-1]["correlation_id"] == "qs-2"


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


def test_unfocused_pointer_waits_for_hover_frame_and_reply_cleanup(running_bridge, monkeypatch):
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
    monkeypatch.setitem(globs, '_renforge_hit_stack', lambda *a, **k: {'topmost': {'action': 'QuickSave'}})
    assert globs['_renforge_click_pointer'](44, 55) == 'renpy-test'
    bridge.pointer_click.update(business_action='QuickSave', correlation='qs-9')
    bridge.current_request = None
    assert renpy.test.testmouse.mouse_pos == (44, 55)
    assert clicks == []
    assert not request.event.is_set()
    clock[0] = 100.11
    globs['_renforge_pointer_tick']()
    assert clicks == [(1, 44, 55)]
    assert not request.event.is_set()
    assert not [e for e in list(bridge.events) if e['type'] == 'quick_save.completed']
    clock[0] = 100.22
    globs['_renforge_pointer_tick']()
    assert request.event.is_set()
    assert request.error is None
    # A named click's event comes once the press is delivered, under its request's id.
    business = [e for e in list(bridge.events) if e['type'] == 'quick_save.completed']
    assert len(business) == 1 and business[0]['correlation_id'] == 'qs-9'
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
    bridge.pointer_click.update(business_action='QuickSave', correlation='qs-9')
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
    # The press never happened, so neither did its effect.
    assert not [e for e in list(bridge.events) if e['type'] == 'quick_save.completed']


@pytest.mark.parametrize('ending', ['late', 'cancel', 'replaced'])
def test_a_delivered_pointer_click_reports_its_named_effect_once(running_bridge, monkeypatch, ending):
    """After the press, a late or cancelled finish still emits the event; a replaced target emits none."""
    import sys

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
    # A redraw in the same interaction can put another control under the point.
    under = 'Rollback' if ending == 'replaced' else 'QuickSave'
    monkeypatch.setitem(globs, '_renforge_hit_stack', lambda *a, **k: {'topmost': {'action': under}})
    globs['_renforge_click_pointer'](44, 55)
    bridge.pointer_click.update(business_action='QuickSave', correlation='qs-9')
    bridge.current_request = None
    clock[0] = 100.11
    globs['_renforge_pointer_tick']()
    assert clicks == [(1, 44, 55)]
    # Past the deadline; before the post-press frame is due; on time.
    clock[0] = {'late': 100.80, 'cancel': 100.15, 'replaced': 100.22}[ending]
    globs['_renforge_pointer_tick'](cancel=ending == 'cancel')
    globs['_renforge_pointer_tick']()  # nothing left to finish
    assert request.event.is_set() and request.error is None
    assert bridge.pointer_click is None
    business = [e for e in list(bridge.events) if e['type'] in ('quick_save.completed', 'rollback.completed')]
    if ending == 'replaced':
        assert business == []
    else:
        assert [(e['type'], e['correlation_id']) for e in business] == [('quick_save.completed', 'qs-9')]


def test_a_queued_pointer_click_leaves_its_business_event_to_delivery(running_bridge, monkeypatch):
    """click_element on a quick-save control that the pointer only queued emits nothing yet."""
    import sys

    running_bridge.stop_pump()
    globs = running_bridge.globs
    bridge = sys.modules['_renforge_runtime'].bridge
    record = {"id": "quick_menu/QuickSave", "text": "Q.Save", "role": "button", "enabled": True,
              "operations": ["click"], "bounds": {"x": 0, "y": 0, "width": 10, "height": 10},
              "screen": "quick_menu", "action": "QuickSave"}
    focus = types.SimpleNamespace(widget=None, screen=None)
    request = types.SimpleNamespace(event=threading.Event(), error=None)

    def queue(focus, element):
        bridge.pointer_click = {"request": request, "position": (5, 5), "phase": "hover",
                                "due": 0, "deadline": 1e12, "generation": bridge.observe_generation}
        return 5, 5

    monkeypatch.setitem(globs, "_renforge_focusable_elements", lambda *a, **k: [(focus, record)])
    monkeypatch.setitem(globs, "_renforge_has_pointer_target", lambda *a: True)
    monkeypatch.setitem(globs, "_renforge_click_focus", queue)
    monkeypatch.setitem(globs, "_renforge_hit_stack", lambda *a, **k: {})
    bridge.current_request, bridge.current_correlation_id = request, "qs-3"
    try:
        reply = globs["_renforge_h_click_element"]({"id": "quick_menu/QuickSave"})
    finally:
        bridge.current_request, bridge.current_correlation_id = None, None
        pending, bridge.pointer_click = bridge.pointer_click, None
    assert reply["ok"] is True
    assert not [e for e in list(bridge.events) if e['type'] == 'quick_save.completed']
    assert pending["business_action"] == "QuickSave" and pending["correlation"] == "qs-3"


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
    renpy.store.hero_nick = "Sam"
    renpy.substitute = lambda value, **_kw: value.replace("[hero_nick]", "Sam")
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


@pytest.mark.parametrize("case,covered", [
    ("overlay", True),          # a non-modal control drawn over it takes every point
    ("itself", False),          # the engine hit test reaches it
    ("child", False),           # a control inside it (a viewport's button) answers
    ("child_listed_first", False),  # the same, with the child met first in the scene
    ("nothing", False),         # no control at its points proves nothing
    ("partly", False),          # the overlay takes some points, not all
    ("clipped", False),         # clipped out of view: no drawn region to probe
    ("no_render", False),       # without a completed render nothing is proven
    ("masked_overlay", True),   # focus-masked, and the overlay takes every grid point
    ("masked_reached", False),  # focus-masked: one grid point reaches its opaque part
    ("masked_gaps", False),     # focus-masked: its gaps hit nothing
    ("masked_mixed", False),    # focus-masked: the overlay takes some grid points, the rest hit nothing
])
def test_a_semantic_control_under_a_control_that_takes_the_pointer_is_covered(
        running_bridge, monkeypatch, case, covered):
    """A semantic action is refused where a pointer click could not reach the control."""
    globs = running_bridge.globs
    masked = case.startswith("masked")
    button, overlay, inner = (types.SimpleNamespace(style=types.SimpleNamespace(focus_mask=None))
                              for _ in range(3))
    if masked:
        button.style.focus_mask = True
    button.child = inner
    hits = {
        "overlay": lambda x, y: ("displayable", overlay),
        "itself": lambda x, y: ("displayable", button),
        "child": lambda x, y: ("displayable", inner),
        "child_listed_first": lambda x, y: ("displayable", inner),
        "nothing": lambda x, y: "none",
        "partly": lambda x, y: ("displayable", overlay) if x < 30 else "none",
        "clipped": lambda x, y: ("displayable", overlay),
        "no_render": lambda x, y: "unavailable",
        "masked_overlay": lambda x, y: ("displayable", overlay),
        # A small opaque patch between the fixed probe points.
        "masked_reached": lambda x, y: ("displayable", button) if (22 <= x < 26 and 28 <= y < 32)
                                       else ("displayable", overlay),
        "masked_gaps": lambda x, y: "none",
        "masked_mixed": lambda x, y: ("displayable", overlay) if x < 20 else "none",
    }[case]
    monkeypatch.setitem(globs, "_renforge_render_hit", hits)
    monkeypatch.setitem(globs, "_renforge_engine_modal_blocked", lambda widget, inv: False)
    nodes = [(button, "screens", "choice", None, ()), (inner, "screens", "choice", None, (id(button),)),
             (overlay, "overlay", "hud", None, ())]
    if case == "child_listed_first":
        # A displayable shared with the screen's top level, met before its parent.
        nodes = [(inner, "screens", "choice", None, ()), (button, "screens", "choice", None, ()),
                 (overlay, "overlay", "hud", None, ())]
    inventory = {"nodes": nodes, "geometry": {"available": True, "occurrences": {}, "modals": ()}}
    record = {"semantic": True, "enabled": True, "operations": ["click"]}
    if case != "clipped":
        record.update(visible=True, bounds={"x": 10, "y": 20, "width": 40, "height": 30})
    else:
        record.update(visible=False, bounds=None)
    globs["_renforge_mark_coverage"]([(types.SimpleNamespace(widget=button), record)], inventory)
    assert record["covered"] is covered
    assert record["clickable"] is (not covered)


def test_coverage_walks_each_subtree_once_per_pass(running_bridge, monkeypatch):
    """An overlay that takes every probe of many controls is walked once a pass."""
    globs = running_bridge.globs
    overlay = types.SimpleNamespace(children=[types.SimpleNamespace() for _ in range(50)])
    buttons = [types.SimpleNamespace(style=types.SimpleNamespace(focus_mask=None)) for _ in range(20)]
    walks = []
    subtree = globs["_renforge_subtree_ids"]
    monkeypatch.setitem(globs, "_renforge_subtree_ids",
                        lambda outer, limit=2000: walks.append(id(outer)) or subtree(outer, limit))
    monkeypatch.setitem(globs, "_renforge_render_hit", lambda x, y: ("displayable", overlay))
    monkeypatch.setitem(globs, "_renforge_engine_modal_blocked", lambda widget, inv: False)
    inventory = {"nodes": [], "geometry": {"available": True, "occurrences": {}, "modals": ()}}

    def records():
        return [(types.SimpleNamespace(widget=button),
                 {"semantic": True, "enabled": True, "operations": ["click"], "visible": True,
                  "bounds": {"x": 10, "y": 20, "width": 40, "height": 30}}) for button in buttons]

    marked = records()
    globs["_renforge_mark_coverage"](marked, inventory)
    assert all(record["covered"] is True for _focus, record in marked)
    assert walks.count(id(overlay)) == 1
    assert len(walks) == 1 + len(buttons)
    # A later pass walks again, so a redraw can change the answer.
    globs["_renforge_mark_coverage"](records(), inventory)
    assert walks.count(id(overlay)) == 2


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


@pytest.mark.parametrize("command", ["select_choice", "click_element"])
def test_a_ren_py_8_5_rollback_from_a_run_action_keeps_the_selection_reply(running_bridge, monkeypatch, command):
    """8.5's rollback signal is a BaseException: the reply still names what was chosen."""
    import sys

    signal = type("RollbackException", (BaseException,), {})
    monkeypatch.setattr(running_bridge.renpy, "game", types.SimpleNamespace(), raising=False)
    monkeypatch.setitem(sys.modules, "renpy.rollback", types.SimpleNamespace(RollbackException=signal))
    caught = _catch_engine_signal(running_bridge, monkeypatch, signal)

    def roll_back():
        raise signal()

    record = {"id": "story/back", "control_id": "story/back", "text": "Back", "role": "button",
              "enabled": True, "semantic": True, "operations": ["click"], "bounds": None,
              "click_point": None, "screen": "story"}
    focus = types.SimpleNamespace(widget=None, screen=None, menu_action=roll_back)
    raw = {"ok": True, "interaction": 1, "stable": True, "session_id": running_bridge.session_id}
    globs = running_bridge.globs
    monkeypatch.setitem(globs, "_renforge_observe_raw",
                        lambda *a, **k: (dict(raw), [(focus, record)]) if k.get("with_pairs") else dict(raw))
    monkeypatch.setitem(globs, "_renforge_focusable_elements", lambda *a, **k: [(focus, record)])
    monkeypatch.setitem(globs, "_renforge_observe_stability", lambda: (True, None))
    running_bridge.renpy.display.behavior.run = lambda action: action()

    reply = running_bridge.client.request(command, {"text": "Back", "index": None})

    assert reply["ok"] is True and reply["ended_interaction"] is True, reply
    assert reply["text"] == "Back" and reply["id"] == "story/back" and reply["via"] == "action"
    assert caught.wait(2.0)


def test_a_semantic_rollback_that_ends_the_interaction_reports_its_event(running_bridge, monkeypatch):
    """A Rollback run as an action raises before returning; its rollback event is still emitted."""
    import sys

    signal = type("RollbackException", (BaseException,), {})
    monkeypatch.setattr(running_bridge.renpy, "game", types.SimpleNamespace(), raising=False)
    monkeypatch.setitem(sys.modules, "renpy.rollback", types.SimpleNamespace(RollbackException=signal))
    caught = _catch_engine_signal(running_bridge, monkeypatch, signal)

    def roll_back():
        raise signal()

    record = {"id": "quick_menu/back", "control_id": "quick_menu/back", "text": "Back", "role": "button",
              "enabled": True, "semantic": True, "operations": ["click"], "bounds": None,
              "click_point": None, "screen": "quick_menu", "action": "Rollback"}
    focus = types.SimpleNamespace(widget=None, screen=None, menu_action=roll_back)
    globs = running_bridge.globs
    monkeypatch.setitem(globs, "_renforge_focusable_elements", lambda *a, **k: [(focus, record)])
    monkeypatch.setitem(globs, "_renforge_observe_stability", lambda: (True, None))
    running_bridge.renpy.display.behavior.run = lambda action: action()
    running_bridge.client.poll_events()

    reply = running_bridge.client.request("click_element", {"id": "quick_menu/back"})

    assert reply["ok"] is True and reply["ended_interaction"] is True and reply["action"] == "Rollback", reply
    assert caught.wait(2.0)
    events = [event["type"] for event in running_bridge.client.poll_events()["events"]]
    assert "rollback.completed" in events, events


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


def test_observe_does_not_fall_back_to_the_previous_line_after_an_unknown_say(running_bridge, monkeypatch):
    """_last_say_what still holds the previous statement after a Python-driven say."""
    on_say = running_bridge.renpy.config.all_character_callbacks[-1]
    observe_dialogue = running_bridge.globs["_renforge_observe_dialogue"]
    _say_statement(running_bridge, monkeypatch, who=None, raw="Previous", recorded="Previous")
    on_say("begin")
    assert observe_dialogue([], "dismiss") == {"who": None, "what": "Previous"}
    _say_statement(running_bridge, monkeypatch, who=None, raw="", recorded="Previous")
    on_say("begin")
    on_say("show")
    assert observe_dialogue([], "dismiss") is None
    # Nor does it name the previous statement's speaker with no line.
    running_bridge.store.e = types.SimpleNamespace(name="Eve")
    running_bridge.store._last_say_who = "e"
    assert observe_dialogue([], "dismiss") is None
    del running_bridge.store._last_say_who
    # The next line that can be read is reported again.
    _say_statement(running_bridge, monkeypatch, who=None, raw="Next", recorded="Next")
    on_say("begin")
    assert observe_dialogue([], "dismiss") == {"who": None, "what": "Next"}


def test_finished_layer_transition_does_not_lock_the_interaction(running_bridge):
    """A dict ``with`` leaves the layer transition registered until the say ends."""
    renpy = running_bridge.renpy

    class _Dissolve:
        delay = 0.5

    _showing(renpy)
    renpy.display.interface.ongoing_transition = {"master": lambda **_kwargs: None}
    renpy.display.interface.instantiated_transition = {"master": _Dissolve()}
    renpy.display.interface.transition_time = {"master": 10.0}
    renpy.display.interface.frame_time = 10.6
    renpy.get_filename_line = lambda: ("game/script.rpy", 1)
    renpy.config.overlay_screens = []
    renpy.get_screen = lambda name: None

    finished = running_bridge.client.observe(screenshot=False)
    assert finished.get("stable") is True
    assert finished.get("unstable_reason") is None

    renpy.display.interface.frame_time = 10.2
    playing = running_bridge.client.observe(screenshot=False)
    assert playing.get("stable") is False
    assert playing.get("unstable_reason") == "transition"


def test_short_timed_pause_is_not_settled_until_it_ends(running_bridge):
    """`show black` + `pause 0.5` + `jump` leaves the old hub clickable."""
    renpy = running_bridge.renpy

    class PauseBehavior:
        def __init__(self, delay):
            self.delay = delay

    _showing(renpy)
    renpy.display.interface.ongoing_transition = None
    renpy.get_filename_line = lambda: ("game/script.rpy", 1)
    renpy.config.overlay_screens = []
    renpy.get_screen = lambda name: None
    renpy.display.behavior.PauseBehavior = PauseBehavior
    clock = {"now": 10.2}
    renpy.display.core = types.SimpleNamespace(get_time=lambda: clock["now"])
    renpy.display.interface.interact_time = 10.0

    def frame(delay):
        pause = _completed_render(0, 0, [PauseBehavior(delay)])
        root = _completed_render(800, 600, children=[(_completed_render(800, 600), 0, 0, True, True),
                                                     (pause, 0, 0, True, True)])
        renpy.display.render = types.SimpleNamespace(screen_render=root)

    frame(0.5)
    waiting = running_bridge.client.observe(screenshot=False)
    assert waiting.get("stable") is False
    assert waiting.get("unstable_reason") == "pause"

    # It returns on the first frame drawn after its delay, so allow a grace.
    clock["now"] = 10.6
    assert running_bridge.client.observe(screenshot=False).get("unstable_reason") == "pause"
    clock["now"] = 11.6
    assert running_bridge.client.observe(screenshot=False).get("stable") is True

    # A long pause is somewhere the player waits; it stays actionable.
    clock["now"] = 10.2
    frame(30)
    assert running_bridge.client.observe(screenshot=False).get("stable") is True


def test_soft_pause_dismiss_unfocused_is_dismissable(running_bridge):
    """A pause SayBehavior keeps ``dismiss`` on dismiss_unfocused."""
    import sys

    from renforge.interaction import classify

    renpy = running_bridge.renpy
    renpy.display.focus.focus_list[:] = []

    class SayBehavior:
        def __init__(self):
            self.dismiss = []
            self.dismiss_unfocused = ["dismiss"]

    class ScreenDisplayable:
        def __init__(self, child):
            self.screen_name = ("say", None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.child = child
            self.children = [child]

    _showing(renpy, layers={"transient": [SayBehavior()], "screens": [ScreenDisplayable(None)]})
    renpy.get_filename_line = lambda: ("game/script.rpy", 154)
    renpy.config.overlay_screens = ["quick_menu"]
    renpy.get_screen = lambda name: None
    bridge = sys.modules["_renforge_runtime"].bridge
    bridge.current_label = "prologue"
    bridge.last_say = None
    bridge.last_who = None
    renpy.config.start_interact_callbacks[0]()

    raw = running_bridge.client.observe(screenshot=False)
    snapshot = classify(raw)
    assert snapshot["say_dismiss"] == "dismiss", raw
    assert snapshot["forward"] == "dismiss", snapshot


def _showing(renpy, *displayables, layer="screens", layers=None, render=None):
    """Make the fake engine run a settled interaction that shows ``displayables`` on ``layer``.

    ``layers`` ({layer: [displayable, ...]}) shows more than one layer
    instead. The focus list is emptied; ``render`` becomes the drawn frame.
    """
    if layers is None:
        layers = {layer: list(displayables)} if displayables else {}
    shown = {name: [types.SimpleNamespace(displayable=item) for item in items] for name, items in layers.items()}
    renpy.game = types.SimpleNamespace(
        context=lambda: types.SimpleNamespace(interacting=True, scene_lists=types.SimpleNamespace(layers=shown))
    )
    renpy.display.interface.ongoing_transition = {}
    renpy.display.focus.focus_list[:] = []
    if render is not None:
        renpy.display.render = types.SimpleNamespace(screen_render=render)


def test_dialogue_who_is_the_say_window_name_and_hides_when_the_window_does(running_bridge):
    import sys

    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class Character:
        def __init__(self, name):
            self.name = name

    class ScreenDisplayable:
        def __init__(self, scope):
            self.screen_name = ("say", None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.scope = scope
            self.widgets = {}
            self.child = None
            self.children = []

    renpy.store.hel = Character("Tess")
    renpy.store._last_say_who = "hel"
    _showing(renpy, ScreenDisplayable({"who": "Tess", "what": "Don't slip."}))
    bridge = sys.modules["_renforge_runtime"].bridge
    bridge.current_label = "name"
    bridge.last_say = "an older line"
    bridge.last_who = None
    renpy.config.start_interact_callbacks[0]()

    shown = classify(running_bridge.client.observe(screenshot=False))
    assert shown["dialogue"] == {"who": "Tess", "what": "Don't slip."}

    _showing(renpy, ScreenDisplayable({"who": None, "what": "The kettle clicks off."}))
    narrated = classify(running_bridge.client.observe(screenshot=False))
    assert narrated["dialogue"] == {"who": None, "what": "The kettle clicks off."}

    class SayBehavior:
        def __init__(self):
            self.dismiss = []
            self.dismiss_unfocused = ["dismiss"]

    _showing(renpy, SayBehavior(), layer="transient")
    bridge.last_say = "Don't slip."
    bridge.last_who = "Tess"
    paused = classify(running_bridge.client.observe(screenshot=False))
    assert paused["forward"] == "dismiss"
    assert paused["dialogue"] == {"who": "Tess", "what": "Don't slip."}

    class MainMenu:
        def __init__(self):
            self.screen_name = ("main_menu", None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.scope = {}
            self.child = None
            self.children = []

    MainMenu.__name__ = "ScreenDisplayable"
    _showing(renpy, MainMenu())
    bridge.last_say = "Save before this point!"
    bridge.last_who = "Tess"
    menu = classify(running_bridge.client.observe(screenshot=False))
    assert menu["dialogue"] is None
    assert menu["forward"] == "none"

    # Free roam waiting on a hard pause shows no say window either.
    hard_pause = SayBehavior()
    hard_pause.dismiss, hard_pause.dismiss_unfocused = ["dismiss_hard_pause"], []
    _showing(renpy, layers={"screens": [MainMenu()], "transient": [hard_pause]})
    hub = running_bridge.client.observe(screenshot=False)
    assert hub["say_dismiss"] == "dismiss_hard_pause"
    assert hub["dialogue"] is None


def test_unlabeled_button_action_includes_its_target(running_bridge):
    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class ShowMenu:
        def __init__(self, screen):
            self.screen = screen

    class Start:
        def __init__(self, label="start"):
            self.label = label

    load = _FakeFocus("", 10, 10, 80, 24, widget=_FakeWidget(""))
    load.screen_name = "main_menu"
    load.widget.clicked = ShowMenu("load")
    start = _FakeFocus("START", 10, 40, 80, 24)
    start.screen_name = "main_menu"
    start.widget.clicked = Start()
    _showing(renpy)
    renpy.display.focus.focus_list[:] = [load, start]

    snapshot = classify(running_bridge.client.observe(screenshot=False))
    by_action = {item["action"]: item for item in snapshot["controls"]}
    assert by_action['ShowMenu("load")']["text"] is None
    assert by_action['Start("start")']["text"] == "START"


def test_readout_skips_focus_control_text(running_bridge):
    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class Text:
        def __init__(self, text, x=None, y=None, w=None, h=None):
            self.text = text
            if x is not None:
                self.x, self.y, self.w, self.h = x, y, w, h

    class Button:
        def __init__(self, label):
            self.child = Text(label)
            self.children = [self.child]
            self.action = None

    class SayBehavior:
        def __init__(self):
            self.dismiss = ["dismiss"]

    class ScreenDisplayable:
        def __init__(self, name, children):
            self.screen_name = (name, None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.scope = {}
            self.widgets = {}
            self.children = children
            self.child = children[0] if children else None

    day = Text("Day 1", 12, 8, 40, 16)
    button = Button("Skip")
    say = SayBehavior()
    screen = ScreenDisplayable("sandbox", [day, button, say])
    _showing(renpy, screen)
    focus = _FakeFocus("Skip", 10, 40, 80, 24, widget=button)
    focus.screen_name = "sandbox"
    renpy.display.focus.focus_list[:] = [focus]
    renpy.get_filename_line = lambda: ("game/script.rpy", 4)
    renpy.config.overlay_screens = []

    text_render = types.SimpleNamespace(width=40, height=16, render_of=[day], children=[], reverse=None, mesh=True)
    renpy.display.render = types.SimpleNamespace(screen_render=types.SimpleNamespace(
        width=800, height=600, render_of=[], children=[(text_render, 12, 8, True, True)], reverse=None))
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    assert snapshot["forward"] == "choose", snapshot
    assert [item["text"] for item in snapshot["readout"]] == ["Day 1"]
    assert snapshot["readout"][0]["bounds"] == {"x": 12, "y": 8, "width": 40, "height": 16}
    assert snapshot["readout"][0]["screen"] == "sandbox"
    assert snapshot["controls"]
    assert all(item["text"] != "Skip" for item in snapshot["readout"])


def test_readout_leaves_out_the_say_widgets_even_past_the_text_limit(running_bridge):
    """The say screen's who/what widgets are the dialogue, not readout; other text on it is readout.

    A line past the readout's text limit is shortened there, so the host
    cannot drop it by comparing it with the full line.
    """
    from renforge.interaction import READOUT_TEXT_LIMIT, classify

    renpy = running_bridge.renpy

    class Text:
        def __init__(self, text):
            self.text = [text]

    class ScreenDisplayable:
        def __init__(self, scope, widgets, children):
            self.screen_name = ("say", None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.scope = scope
            self.widgets = widgets
            self.children = children
            self.child = children[0]

    line = "word " * (READOUT_TEXT_LIMIT // 4)
    who, what, aside = Text("Tess"), Text(line), Text("Day 1")
    say = ScreenDisplayable({"who": "Tess", "what": line}, {"who": who, "what": what}, [who, what, aside])
    _showing(renpy, say)
    renpy.get_filename_line = lambda: ("game/script.rpy", 4)
    renpy.config.overlay_screens = []

    raw = running_bridge.client.observe(screenshot=False)
    assert raw["dialogue_screen"] == "say"
    assert [item["text"] for item in raw["readout"]] == ["Day 1"]
    assert [item["text"] for item in classify(raw)["readout"]] == ["Day 1"]


def test_readout_leaves_out_text_the_render_clips_away(running_bridge):
    """A viewport scrolled past a line clips it in the completed render; that line is not on screen."""
    class Text:
        def __init__(self, text):
            self.text = text

    shown, clipped, unknown = Text("Find the lantern"), Text("Scrolled away"), Text("No geometry")
    inventory = {"nodes": [(node, "screens", "journal", None, ()) for node in (shown, clipped, unknown)],
        "geometry": {"available": True, "modals": [], "occurrences": {
            id(shown): [{"bounds": {"x": 0, "y": 0, "width": 80, "height": 16}, "visible": True,
                         "bounds_reason": None, "render_path": [0]}],
            id(clipped): [{"bounds": None, "visible": False,
                           "bounds_reason": "clipped", "render_path": [1]}]}}}
    records, truncated = running_bridge.globs["_renforge_observe_readout"](set(), inventory)
    assert [record["text"] for record in records] == ["Find the lantern", "No geometry"]
    assert not truncated


def test_viewport_content_is_readout_not_its_label(running_bridge):
    """A scrolling list (a phone task app) is text to read, not a control label."""
    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class Text:
        def __init__(self, text, x=None, y=None, w=None, h=None):
            self.text = text
            if x is not None:
                self.x, self.y, self.w, self.h = x, y, w, h

    class Button:
        def __init__(self, label):
            self.child = Text(label)
            self.children = [self.child]
            self.action = None

    class SayBehavior:
        def __init__(self):
            self.dismiss = ["dismiss"]

    class ScreenDisplayable:
        def __init__(self, name, children):
            self.screen_name = (name, None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.scope = {}
            self.widgets = {}
            self.children = children
            self.child = children[0] if children else None

    class Viewport:
        def __init__(self, children):
            self.children = children
            self.child = children[0]
            self.xadjustment = types.SimpleNamespace(change=lambda value: None)
            self.yadjustment = types.SimpleNamespace(change=lambda value: None)

        def visit(self):
            return self.children

    day = Text("Find the lantern", 12, 8, 40, 16)
    button = Button("Done")
    page = Viewport([day, button])
    say = SayBehavior()
    screen = ScreenDisplayable("tasks", [page, say])
    _showing(renpy, screen)
    focus = _FakeFocus("Done", 10, 40, 80, 24, widget=button)
    focus.screen_name = "tasks"
    scroller = _FakeFocus("", 0, 0, 300, 200, widget=page)
    scroller.screen_name = "tasks"
    renpy.display.focus.focus_list[:] = [scroller, focus]
    renpy.get_filename_line = lambda: ("game/script.rpy", 4)
    renpy.config.overlay_screens = []

    text_render = types.SimpleNamespace(width=40, height=16, render_of=[day], children=[], reverse=None, mesh=True)
    renpy.display.render = types.SimpleNamespace(screen_render=types.SimpleNamespace(
        width=800, height=600, render_of=[], children=[(text_render, 12, 8, True, True)], reverse=None))
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    assert [item["text"] for item in snapshot["readout"]] == ["Find the lantern"]
    viewport = next(c for c in snapshot["controls"] if c["role"] == "viewport")
    assert viewport["text"] is None
    assert viewport["scroll"] is True  # scrolling is never a story decision
    # A button inside the viewport is still a control, and its text is not readout.
    assert any(c["role"] == "button" for c in snapshot["controls"])

    # A viewport outside the focus list (a tips panel) is found by its
    # adjustments; its content is still readout, not its label.
    renpy.display.focus.focus_list[:] = [focus]
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    viewport = next(c for c in snapshot["controls"] if c["role"] == "viewport")
    assert viewport["text"] is None


def test_say_tags_are_removed_before_the_snapshot(running_bridge):
    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class ScreenDisplayable:
        def __init__(self, scope):
            self.screen_name = ("say", None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.scope = scope
            self.widgets = {}
            self.child = None
            self.children = []

    _showing(renpy, ScreenDisplayable({"who": "GUIDE", "what": "{i}Hello{/i}{w=2.0}{nw}"}))
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    assert snapshot["dialogue"] == {"who": "GUIDE", "what": "Hello"}


def test_an_escaped_brace_in_a_line_survives_the_snapshot(running_bridge):
    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class ScreenDisplayable:
        def __init__(self, scope):
            self.screen_name = ("say", None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.scope = scope
            self.widgets = {}
            self.child = None
            self.children = []

    _showing(renpy, ScreenDisplayable({"who": "{b}GUIDE{/b}", "what": "Press {{b}} now"}))
    raw = running_bridge.client.observe(screenshot=False)
    assert raw["plain_text"] is True
    assert classify(raw)["dialogue"] == {"who": "GUIDE", "what": "Press {b} now"}

    # The rendered who/what widgets win over the scope; their text is stripped once too.
    say = ScreenDisplayable({"who": "x", "what": "y"})
    say.widgets = {"who": types.SimpleNamespace(text=["{b}GUIDE{/b}"]),
                   "what": types.SimpleNamespace(text=["Press {{b}} now"])}
    _showing(renpy, say)
    raw = running_bridge.client.observe(screenshot=False)
    assert raw["dialogue"] == {"who": "GUIDE", "what": "Press {b} now"}
    assert raw["dialogue_screen"] == "say"
    assert classify(raw)["dialogue"] == {"who": "GUIDE", "what": "Press {b} now"}


def test_action_runs_with_the_focus_screen_pushed(running_bridge):
    """Hide() reads the current screen. Running the action must push it first."""
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    screen = _screen("popup_message", modal=True, zorder=100)
    stack = [None]
    hidden = []

    def push(current):
        stack.append(current)

    def pop():
        stack.pop()

    def current_screen():
        return stack[-1]

    class Hide:
        def __call__(self):
            current = renpy.current_screen()
            hidden.append(None if current is None else current.screen_name)
            return None

    button = _FakeWidget("OK")
    button.clicked = Hide()
    focus = _FakeFocus("OK", 10, 10, 40, 20, widget=button)
    focus.screen = screen
    renpy.display.screen = types.SimpleNamespace(
        push_current_screen=push,
        pop_current_screen=pop,
        current_screen=current_screen,
    )
    renpy.current_screen = current_screen

    def _run(action):
        return action()

    renpy.display.behavior.run = _run
    try:
        assert globs["_renforge_invoke_focus_action"](focus) is True
    finally:
        del renpy.display.screen
        del renpy.current_screen
    assert hidden == ["popup_message"]
    assert stack == [None]


def test_say_callback_records_a_repeated_line_each_time(running_bridge):
    """The same words said twice are two lines, each recorded once."""
    callback = running_bridge.renpy.config.all_character_callbacks[0]
    for _ in range(2):
        callback("begin", what="Yes.")
        callback("show", what="Yes.")
    says = [event for event in running_bridge.client.poll_events()["events"] if event["type"] == "say"]
    assert [event["what"] for event in says] == ["Yes.", "Yes."]
    assert says[0]["say_id"] != says[1]["say_id"]


def test_the_event_buffer_is_bounded_and_a_poll_from_before_it_says_so(running_bridge):
    bridge = __import__("sys").modules["_renforge_runtime"].bridge
    for _ in range(1001):
        bridge.push_event("label", {"label": "loop"})
    polled = running_bridge.client.poll_events(0)
    assert polled["truncated"] is True
    assert polled["oldest_cursor"] > 1


def test_an_interaction_is_not_ready_before_its_first_frame(running_bridge):
    _arm_stable_interaction(running_bridge)
    interface = running_bridge.renpy.display.interface
    interface.interact_time = None
    raw = running_bridge.client.observe()
    assert raw["stable"] is False and raw["unstable_reason"] == "not_ready"
    interface.interact_time = 12.5
    assert running_bridge.client.observe()["stable"] is True


def test_dialogue_prefers_rendered_text_over_source_interpolation(running_bridge):
    screen = types.SimpleNamespace(screen_name=("say",), hiding=False,
                                   scope={"who": None, "what": "Hello [name]."},
                                   widgets={"what": _FakeWidget("Hello Jun.")})
    dialogue = running_bridge.globs["_renforge_observe_dialogue"]([screen], "dismiss")
    assert dialogue == {"who": None, "what": "Hello Jun."}


@pytest.mark.parametrize("nested,stack,menu,replay,init,failed", [
    (1, [], False, False, False, False), (0, ["caller"], False, False, False, False),
    (0, [], True, False, False, False), (0, [], False, True, False, False),
    # A return during init, and a return whose expression raised.
    (0, [], False, False, True, False), (0, [], False, False, False, True),
])
def test_nonterminal_returns_do_not_detect_endings(running_bridge, monkeypatch, nested, stack, menu, replay,
                                                   init, failed):
    renpy = running_bridge.renpy
    monkeypatch.setattr(renpy, "context", lambda: types.SimpleNamespace(_menu=menu, _main_menu=False), raising=False)
    monkeypatch.setattr(renpy, "context_nesting_level", lambda: nested, raising=False)
    monkeypatch.setattr(renpy, "get_return_stack", lambda: stack, raising=False)
    monkeypatch.setattr(renpy, "get_filename_line", lambda: ("game/story.rpy", 42), raising=False)
    monkeypatch.setattr(renpy, "is_init_phase", lambda: init, raising=False)
    renpy.store.main_menu = False
    renpy.store._in_replay = replay
    for callback in renpy.config.statement_callbacks:
        callback("return")
    if failed:
        renpy.config.exception_handler("error", "bad return expression", None)
    renpy.store.main_menu = True
    monkeypatch.setattr(renpy, "context", lambda: types.SimpleNamespace(_main_menu=True))
    # The main menu's first interaction is where an ending would be confirmed.
    renpy.config.start_interact_callbacks[0]()
    assert running_bridge.globs["_renforge_game_lifecycle"]() == {"phase": "main_menu", "ending": None}
    assert not [event for event in running_bridge.client.poll_events()["events"] if event["type"] == "ending"]


def test_terminal_return_requires_menu_confirmation_and_is_latched(running_bridge, monkeypatch):
    renpy = running_bridge.renpy
    context = types.SimpleNamespace(_main_menu=False, _menu=False)
    monkeypatch.setattr(renpy, "context", lambda: context, raising=False)
    monkeypatch.setattr(renpy, "context_nesting_level", lambda: 0, raising=False)
    monkeypatch.setattr(renpy, "get_return_stack", lambda: [], raising=False)
    monkeypatch.setattr(renpy, "get_filename_line", lambda: ("game/story.rpy", 42), raising=False)
    lifecycle = running_bridge.globs["_renforge_game_lifecycle"]
    for callback in renpy.config.statement_callbacks:
        callback("return")
    assert lifecycle() == {"phase": "playing", "ending": None}
    context._main_menu = True
    # The main menu's first interaction confirms the ending; observe only reads it.
    renpy.config.start_interact_callbacks[0]()
    ended = lifecycle()
    assert ended == {"phase": "ended", "ending": {
        "id": 1, "reason": "script_return", "statement": {"file": "game/story.rpy", "line": 42}}}
    assert lifecycle() == ended
    assert len([event for event in running_bridge.client.poll_events()["events"] if event["type"] == "ending"]) == 1
    # A second menu interaction does not confirm it again.
    renpy.config.start_interact_callbacks[0]()
    assert len([event for event in running_bridge.client.poll_events()["events"] if event["type"] == "ending"]) == 1
    # A custom Start(label) must also clear old evidence before another menu
    # restart, even if the host never observes a frame in that short new run.
    context._main_menu = False
    for callback in renpy.config.statement_callbacks:
        callback("say")
    context._main_menu = True
    assert lifecycle() == {"phase": "main_menu", "ending": None}
    for callback in renpy.config.label_callbacks:
        callback("start", False)
    assert lifecycle() == {"phase": "main_menu", "ending": None}


def test_a_bridge_fault_in_the_interaction_callback_never_reaches_the_game(running_bridge, monkeypatch):
    """The engine calls start_interact_callbacks unguarded: a bridge fault there is reported, not raised."""
    import sys
    import threading

    bridge = sys.modules["_renforge_runtime"].bridge

    def broken():
        raise RuntimeError("stamp failed " + "x" * 1000)

    monkeypatch.setitem(running_bridge.globs, "_renforge_stamp_screens", broken)
    committed = []
    monkeypatch.setitem(running_bridge.globs, "_renforge_commit_ending", lambda: committed.append(1))
    request = types.SimpleNamespace(event=threading.Event(), command="click_element", result=None, error=None)
    monkeypatch.setattr(bridge, "nested_reply_request", request)
    callback = running_bridge.renpy.config.start_interact_callbacks[0]
    before = bridge.observe_generation

    callback()
    assert bridge.observe_generation == before + 1
    # A pending nested request is still answered.
    assert request.event.is_set() and request.result["nested_interaction"] is True
    # The same fault on the next interaction is not reported again.
    callback()
    assert bridge.observe_generation == before + 2
    faults = [event for event in running_bridge.client.poll_events()["events"] if event["type"] == "bridge.error"]
    assert len(faults) == 1, faults
    assert faults[0]["where"] == "start_interact"
    assert faults[0]["error"].startswith("RuntimeError: stamp failed") and len(faults[0]["error"]) <= 300
    # renforge_get_errors reports it too, as the type the bridge emits.
    from renforge.tools import live
    monkeypatch.setattr(live, "_client", lambda _path: running_bridge.client)
    reported = live.get_errors(str(running_bridge.project_root))
    assert reported["ok"] is True
    assert [event["type"] for event in reported["events"]] == ["bridge.error"]
    assert reported["events"][0]["where"] == "start_interact"
    # Screen stamping failing does not keep an ending from being confirmed.
    assert committed == [1, 1]
    # After a clean interaction the same fault is a new run, reported again.
    monkeypatch.setitem(running_bridge.globs, "_renforge_stamp_screens", lambda: None)
    callback()
    monkeypatch.setitem(running_bridge.globs, "_renforge_stamp_screens", broken)
    callback()
    again = [event for event in running_bridge.client.poll_events()["events"] if event["type"] == "bridge.error"]
    assert len(again) == 2, again


def test_two_faults_that_persist_in_separate_steps_are_each_reported_once(running_bridge, monkeypatch):
    """Faults in the after-load hook and in stamping, on every interaction, do not flood bridge.error."""
    callback = running_bridge.renpy.config.start_interact_callbacks[0]

    def fails(message):
        """A step that always raises ``message``."""
        def step():
            raise RuntimeError(message)
        return step

    monkeypatch.setitem(running_bridge.globs, "_renforge_ensure_after_load_hook", fails("hook failed"))
    monkeypatch.setitem(running_bridge.globs, "_renforge_stamp_screens", fails("stamp failed"))
    monkeypatch.setitem(running_bridge.globs, "_renforge_commit_ending", lambda: None)
    for _interaction in range(3):
        callback()
    faults = [event["error"] for event in running_bridge.client.poll_events()["events"]
              if event["type"] == "bridge.error"]
    assert faults == ["RuntimeError: hook failed", "RuntimeError: stamp failed"]


def test_script_control_flow_in_the_interaction_callback_passes_through(running_bridge, monkeypatch):
    renpy = running_bridge.renpy
    JumpException = type("JumpException", (Exception,), {})
    monkeypatch.setattr(renpy, "game", types.SimpleNamespace(JumpException=JumpException), raising=False)

    def jump():
        raise JumpException("elsewhere")

    monkeypatch.setitem(running_bridge.globs, "_renforge_stamp_screens", jump)
    with pytest.raises(JumpException):
        renpy.config.start_interact_callbacks[0]()


def _stub_running_statement(renpy, monkeypatch, lookup):
    """Make the engine's running statement whatever ``lookup`` returns for it."""
    game = types.SimpleNamespace(**vars(getattr(renpy, "game", types.SimpleNamespace())))
    game.context = lambda: types.SimpleNamespace(current=("game/script.rpy", 1, 1))
    game.script = types.SimpleNamespace(lookup=lookup)
    monkeypatch.setattr(renpy, "game", game, raising=False)


def _running_say(renpy, monkeypatch, who):
    """Make the statement the engine is running a Say whose sayer is ``who``."""
    Say = type("Say", (), {})
    node = Say()
    node.who = who
    _stub_running_statement(renpy, monkeypatch, lambda name: node)


def test_speaker_uses_engine_substitution_and_callback_text_is_kept(running_bridge, monkeypatch):
    """The speaker's name is substituted as Ren'Py would; the line is not.

    Ren'Py 8.3+ substitutes ``what`` before it calls the character
    callbacks, so substituting again would run the game's expressions twice.
    """
    renpy = running_bridge.renpy
    renpy.store.hero = types.SimpleNamespace(name="[povname] (thinking)")
    renpy.store.povname = "Sam"
    _running_say(renpy, monkeypatch, "hero")
    renpy.substitute = lambda value, **_kw: value.replace("[povname]", "Sam")
    callback = renpy.config.all_character_callbacks[0]
    callback("begin", what="Hello [povname].")
    says = [e for e in running_bridge.client.poll_events()["events"] if e["type"] == "say"]
    assert says[-1]["who"] == "Sam (thinking)"
    assert says[-1]["what"] == "Hello [povname]."


def test_a_sayer_that_records_no_line_is_not_the_previous_speaker(running_bridge, monkeypatch):
    """record_say=False leaves _last_say_who naming the previous speaker; the running Say node does not."""
    class Say:
        def __init__(self, who):
            self.who = who

    class Python:
        pass

    renpy = running_bridge.renpy
    renpy.store.hero = types.SimpleNamespace(name="Hero")
    renpy.store.aside = types.SimpleNamespace(name="Aside", record_say=False)
    renpy.store._last_say_who = "hero"
    current = {"node": Say("aside")}
    _stub_running_statement(renpy, monkeypatch, lambda name: current["node"])
    callback = renpy.config.all_character_callbacks[0]
    callback("begin", what="An unrecorded line.")
    # With no say screen, observe reads the stored line and its own speaker.
    observe_dialogue = running_bridge.globs["_renforge_observe_dialogue"]
    assert observe_dialogue([], "dismiss") == {"who": "Aside", "what": "An unrecorded line."}
    callback("end")
    # A Python-driven say runs outside a Say node: its speaker is unknown.
    current["node"] = Python()
    callback("begin", what="A line from Python.")
    says = [e for e in running_bridge.client.poll_events()["events"] if e["type"] == "say"]
    assert [(e["who"], e["what"]) for e in says[-2:]] == [
        ("Aside", "An unrecorded line."), (None, "A line from Python.")]


@pytest.mark.parametrize("sayer", ["extend", "more"])
def test_an_extend_line_keeps_the_speaker_it_is_shown_with(running_bridge, monkeypatch, sayer):
    """`extend` has no name; Ren'Py shows its line as _last_say_who's (record_say=False keeps that)."""
    renpy = running_bridge.renpy
    renpy.store.hero = types.SimpleNamespace(name="Hero")
    renpy.store.extend = types.SimpleNamespace(record_say=False)
    renpy.store.more = renpy.store.extend  # define more = extend
    renpy.store._last_say_who = "hero"
    _running_say(renpy, monkeypatch, sayer)
    callback = renpy.config.all_character_callbacks[0]
    callback("begin", what="Hello. And more.")
    says = [e for e in running_bridge.client.poll_events()["events"] if e["type"] == "say"]
    assert (says[-1]["who"], says[-1]["what"]) == ("Hero", "Hello. And more.")
    callback("end")
    # Another nameless sayer is still no speaker.
    renpy.store.nameless = types.SimpleNamespace(record_say=False)
    _running_say(renpy, monkeypatch, "nameless")
    callback("begin", what="Who says this?")
    says = [e for e in running_bridge.client.poll_events()["events"] if e["type"] == "say"]
    assert (says[-1]["who"], says[-1]["what"]) == (None, "Who says this?")


def test_a_sayer_is_unknown_when_the_running_statement_cannot_be_looked_up(running_bridge, monkeypatch):
    """_last_say_who may name the previous speaker, so a failed lookup names none."""
    renpy = running_bridge.renpy
    renpy.store.hero = types.SimpleNamespace(name="Hero")
    renpy.store._last_say_who = "hero"

    def lookup(_name):
        raise KeyError("no such node")

    _stub_running_statement(renpy, monkeypatch, lookup)
    renpy.config.all_character_callbacks[0]("begin", what="Whose line?")
    says = [e for e in running_bridge.client.poll_events()["events"] if e["type"] == "say"]
    assert (says[-1]["who"], says[-1]["what"]) == (None, "Whose line?")


@pytest.mark.parametrize("name,expected", [
    ("[next_name()]", None),           # an expression: substituting would run it again
    ("[names[0]]", None),
    ("[speaker_name!i]", None),        # !i interpolates the value again
    ("[speaker_name!ti]", None),
    ("[pc.name:>3!i]", None),          # a conversion after the format spec still applies
    ("[pc.name:>3]", "[pc.name:>3]"),  # a format spec alone is a lookup
    ("[pc.name:[width()]]", None),     # a field nested in the format spec
    ("[pc.name!u] [[aside]", "Sam [aside]"),
])
def test_a_speaker_name_is_substituted_only_through_variables(running_bridge, monkeypatch, name, expected):
    renpy = running_bridge.renpy
    renpy.store.speaker = types.SimpleNamespace(name=name)
    renpy.store.pc = types.SimpleNamespace(name="Sam")
    _running_say(renpy, monkeypatch, "speaker")
    calls = []

    def substitute(value, translate=True):
        assert translate is False  # the bridge checked the translated text
        calls.append(value)
        return value.replace("[pc.name!u]", "Sam").replace("[[", "[")

    renpy.substitute = substitute
    renpy.config.all_character_callbacks[0]("begin", what="A line.")
    says = [e for e in running_bridge.client.poll_events()["events"] if e["type"] == "say"]
    assert says[-1]["who"] == expected
    assert calls == ([] if expected is None else [name])


@pytest.mark.parametrize("recorded,expected", [
    ("this_line", "Aside"),   # the callback recorded the line on screen with its speaker
    ("stale", None),          # the recorded line ended: its speaker is not this one's
    ("unknown", None),        # a Python-driven say: the line was not recorded
    ("none", None),           # nothing recorded yet
])
def test_a_say_screen_with_only_what_takes_the_recorded_speaker_of_its_own_line(
        running_bridge, recorded, expected):
    """_last_say_who still names Hero after Aside speaks with record_say=False."""
    renpy = running_bridge.renpy
    bridge = running_bridge.globs["_renforge_runtime"].bridge
    saved = (bridge.last_say, bridge.last_who, getattr(bridge, "say_unknown", False),
             getattr(bridge, "say_stale_from", None), getattr(bridge, "observe_generation", 0))
    bridge.last_say, bridge.last_who, bridge.say_unknown, bridge.say_stale_from = "An aside.", "Aside", False, None
    bridge.observe_generation = 5
    if recorded == "stale":
        bridge.say_stale_from = 5
    elif recorded == "unknown":
        bridge.last_say, bridge.say_unknown = None, True
    elif recorded == "none":
        bridge.last_say, bridge.last_who = None, None
    renpy.store._last_say_who = "hero"
    renpy.store.hero = "Hero"  # a plain string sayer names itself
    node = types.SimpleNamespace(screen_name=("say", None), layer="screens", hiding=False,
                                 scope={"what": "An aside."}, widgets={})
    try:
        line = running_bridge.globs["_renforge_observe_dialogue"]([node], "dismiss")
    finally:
        del renpy.store._last_say_who
        del renpy.store.hero
        (bridge.last_say, bridge.last_who, bridge.say_unknown,
         bridge.say_stale_from, bridge.observe_generation) = saved
    assert line == {"who": expected, "what": "An aside."}


def test_a_rendered_speaker_name_is_not_substituted_again(running_bridge, monkeypatch):
    """The who widget shows a literal "[hero]": that is the name, not the variable's value."""
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    who_widget, what_widget = object(), object()
    rendered = {id(who_widget): "[hero]", id(what_widget): "A line."}
    monkeypatch.setitem(globs, "_renforge_control_text_string",
                        lambda node, max_chars=None: rendered.get(id(node)))
    monkeypatch.setattr(renpy, "substitute", lambda value, **_kw: value.replace("[hero]", "Sam"), raising=False)
    renpy.store.hero = "Sam"
    node = types.SimpleNamespace(screen_name=("say", None), layer="screens", hiding=False,
                                 scope={"who": "[hero]", "what": "A line."},
                                 widgets={"who": who_widget, "what": what_widget})
    try:
        line = globs["_renforge_observe_dialogue"]([node], "dismiss")
    finally:
        del renpy.store.hero
    assert line == {"who": "[hero]", "what": "A line."}


def _speaker_through_observe(running_bridge):
    """The speaker observe reports from the store, with no say screen and no recorded line (8.0-8.2)."""
    renpy = running_bridge.renpy
    bridge = running_bridge.globs["_renforge_runtime"].bridge
    saved = (bridge.last_say, getattr(bridge, "say_unknown", False), getattr(bridge, "say_stale_from", None))
    bridge.last_say, bridge.say_unknown, bridge.say_stale_from = None, False, None
    renpy.store._last_say_who = "speaker"
    renpy.store._last_say_what = "A line."
    try:
        line = running_bridge.globs["_renforge_observe_dialogue"]([], "dismiss")
    finally:
        del renpy.store._last_say_who
        del renpy.store._last_say_what
        bridge.last_say, bridge.say_unknown, bridge.say_stale_from = saved
    return line["who"]


@pytest.mark.parametrize("through", ["callback", "observe"])
def test_a_speaker_name_never_runs_a_getter_to_read_its_variable(running_bridge, monkeypatch, through):
    """``[pc.name]`` reads data; a property, ``__getattr__`` or a non-data value runs game code."""
    renpy = running_bridge.renpy
    ran = []

    class Hero:
        @property
        def title(self):
            ran.append("title")
            return "Sir"

    class Shapeshifter:
        def __getattr__(self, name):
            ran.append(name)
            return "Who"

    class Loud:
        def __str__(self):
            ran.append("str")
            return "Loud"

    class Hidden:
        @property
        def __dict__(self):
            ran.append("__dict__")
            return {"name": "Sam"}

    hero = Hero()
    hero.name = "Sam"
    renpy.store.pc, renpy.store.shifter, renpy.store.loud = hero, Shapeshifter(), Loud()
    renpy.store.hidden = Hidden()
    renpy.substitute = lambda value, **_kw: value.replace("[pc.name]", "Sam")
    for name, expected in [("[pc.name]", "Sam"), ("[pc.title]", None), ("[shifter.name]", None),
                           ("[loud]", None), ("[nobody]", None), ("[hidden.name]", None)]:
        renpy.store.speaker = types.SimpleNamespace(name=name)
        if through == "callback":
            _running_say(renpy, monkeypatch, "speaker")
            renpy.config.all_character_callbacks[0]("begin", what="A line.")
            says = [e for e in running_bridge.client.poll_events()["events"] if e["type"] == "say"]
            got = says[-1]["who"]
        else:
            got = _speaker_through_observe(running_bridge)
        assert got == expected, name
    assert ran == []


def test_an_action_fingerprint_runs_no_game_code(running_bridge):
    """A menu entry's action list is fingerprinted from plain fields only."""
    fingerprint = running_bridge.globs["_renforge_action_fingerprint"]
    ran = []

    class SetVariable:
        def __init__(self, name, value):
            self.name, self.value = name, value

    class Hidden:
        @property
        def __dict__(self):
            ran.append("__dict__")
            return {}

    class Shapeshifter:
        def __getattr__(self, name):
            ran.append(name)
            return "x"

    class LoudDict(dict):
        def items(self):
            ran.append("items")
            return []

    class LoudList(list):
        def __iter__(self):
            ran.append("iter")
            return iter([])

        def __getitem__(self, index):
            ran.append("getitem")
            return []

    class LoudKey:
        def __str__(self):
            ran.append("str")
            return "k"

        def __hash__(self):
            return 1

    class Meta(type):
        def __getattribute__(cls, name):
            ran.append("meta." + name)
            return type.__getattribute__(cls, name)

    class Odd(metaclass=Meta):
        def __init__(self):
            self.name = "odd"

    class LoudKeyMeta(type):
        def __eq__(cls, other):
            ran.append("meta.eq")
            return False

        __hash__ = type.__hash__

    class MetaKey(metaclass=LoudKeyMeta):
        pass

    item = object()
    plain = fingerprint([SetVariable("picked", 1), item], item)
    assert plain[1][0][1][1] == [["name", "picked"], ["value", 1]]
    keyed = fingerprint({LoudKey(): 1, MetaKey(): 2, "kept": "yes"}, item)

    class Pretender:
        @property
        def __class__(self):
            ran.append("__class__")
            return dict

    class LoudFields(dict):
        def __iter__(self):
            ran.append("fields.iter")
            return iter([])

        def keys(self):
            ran.append("fields.keys")
            return []

    swapped = SetVariable("picked", 1)
    swapped.__dict__ = LoudFields(name="picked")
    # Read by real type: the pretender is an object, not a dict, and a
    # replaced __dict__ makes its action opaque (only its class).
    opaque = fingerprint([Pretender(), swapped], item)[1]
    assert opaque[0][0] == Pretender.__module__ + "." + Pretender.__qualname__
    assert opaque[1] == SetVariable.__module__ + "." + SetVariable.__qualname__
    assert keyed[1] == [["kept", "yes"]]
    assert fingerprint(Odd(), item) == "?"
    assert ran == []
    assert plain == fingerprint([SetVariable("picked", 1), item], item)
    assert plain != fingerprint([SetVariable("picked", 2), item], item)
    loud = LoudList([LoudDict(a=1), Hidden(), Shapeshifter(), item])
    shown = fingerprint(loud, item)
    assert ran == []
    assert shown[1][0][1] == [["a", 1]] and shown[1][3] == "item"


def test_a_dynamic_or_subclassed_speaker_is_read_without_running_game_code(running_bridge, monkeypatch):
    """A dynamic name's dotted path and a Character's own fields are read as plain data only."""
    renpy = running_bridge.renpy
    display_name = running_bridge.globs["_renforge_display_name"]
    monkeypatch.setattr(renpy, "substitute", lambda value, **_kw: value, raising=False)
    ran = []

    class Hidden:
        @property
        def __dict__(self):
            ran.append("__dict__")
            return {"name": "Sam"}

    class Hero:
        @property
        def title(self):
            ran.append("title")
            return "Sir"

    class Loud(dict):
        def __contains__(self, key):
            ran.append("contains")
            return True

        def __getitem__(self, key):
            ran.append("getitem")
            return "Who"

    class Speaker:
        def __init__(self):
            self.dynamic = False

        @property
        def name(self):
            ran.append("name")
            return "Sam"

    class Plain:
        def __init__(self, name):
            self.name, self.dynamic = name, True

    class Meta(type):
        def __getattribute__(cls, name):
            ran.append("meta." + name)
            return type.__getattribute__(cls, name)

    class Masked(metaclass=Meta):
        def __init__(self):
            self.name = "Max"

    class Key(str):
        pass

    def get_fields(self):
        ran.append("key.__dict__")
        return {"name": "Kit"}

    # A str-subclass key keeps the class's "__dict__" a property.
    KeyHidden = type("KeyHidden", (), {Key("__dict__"): property(get_fields)})

    class Collider:
        def __hash__(self):
            return hash("name")

        def __eq__(self, other):
            ran.append("collider.eq")
            return False

    class Pretender:
        dynamic = False

        @property
        def __class__(self):
            ran.append("__class__")
            return str

    hero = Hero()
    hero.name = "Ada"
    # Ren'Py's eval reads `loud.nick` as an attribute: Ada, not the key's Lou.
    loud = Loud(nick="Lou")
    loud.nick = "Ada"
    renpy.store.hidden, renpy.store.hero, renpy.store.loud = Hidden(), hero, loud
    renpy.store.names, renpy.store.masked = {"first": "Bea"}, Masked()
    renpy.store.keyhidden = KeyHidden()
    try:
        for expr, expected in [("hidden.name", None), ("hero.title", None), ("hero.name", "Ada"),
                               ("loud.nick", "Ada"), ("loud.other", None), ("names.first", None),
                               ("masked.name", None), ("keyhidden.name", None)]:
            assert display_name(Plain(expr)) == expected, expr
        assert display_name(Speaker()) is None
        assert display_name(Pretender()) is None
        assert ran == []
        # A key whose hash matches "name" is never compared.
        colliding = Plain("Ada")
        fields = {Collider(): "x"}  # first, so a lookup of "name" meets it first
        fields["name"], fields["dynamic"] = "Ada", False  # inserting compares keys
        colliding.__dict__ = fields
        del ran[:]
        assert display_name(colliding) == "Ada"
    finally:
        for name in ("hidden", "hero", "loud", "names", "masked", "keyhidden"):
            delattr(renpy.store, name)
    assert ran == []


@pytest.mark.parametrize("through", ["callback", "observe"])
@pytest.mark.parametrize("case", ["interpolate_scope", "translation"])
def test_a_speaker_name_is_checked_as_renpy_would_interpolate_it(running_bridge, monkeypatch, through, case):
    """The check reads ``store.interpolate`` first and the translated text, as Ren'Py does."""
    renpy = running_bridge.renpy
    ran = []

    class Hero:
        @property
        def name(self):
            ran.append("name")
            return "Sir"

    safe = types.SimpleNamespace(name="Sam")
    renpy.store.pc = safe
    store_dicts = dict(getattr(getattr(renpy, "python", None), "store_dicts", None) or {})
    if case == "interpolate_scope":
        # A store.interpolate pc shadows the store's, and its name is a property.
        store_dicts["store.interpolate"] = {"pc": Hero()}
        name = "[pc.name]"
    else:
        # The translation brings an expression the original text does not have.
        store_dicts.pop("store.interpolate", None)
        name = "[pc.name]"
        monkeypatch.setattr(renpy, "translation", types.SimpleNamespace(
            translate_string=lambda text, *_a, **_kw: "[next_name()]" if text == name else text), raising=False)
    python = getattr(renpy, "python", None) or types.SimpleNamespace()
    monkeypatch.setattr(python, "store_dicts", store_dicts, raising=False)
    monkeypatch.setattr(renpy, "python", python, raising=False)
    calls = []
    renpy.substitute = lambda value, **_kw: calls.append(value) or value
    renpy.store.speaker = types.SimpleNamespace(name=name)
    if through == "callback":
        _running_say(renpy, monkeypatch, "speaker")
        renpy.config.all_character_callbacks[0]("begin", what="A line.")
        says = [e for e in running_bridge.client.poll_events()["events"] if e["type"] == "say"]
        got = says[-1]["who"]
    else:
        got = _speaker_through_observe(running_bridge)
    assert got is None
    assert calls == [] and ran == []


def test_delivered_frame_clicks_and_guards(running_bridge):
    import io
    from PIL import Image
    from renforge.observe import apply_screenshot

    output = io.BytesIO()
    Image.new('RGB', (100, 50)).save(output, format='PNG')
    running_bridge.renpy.screenshot_to_bytes = lambda _size: output.getvalue()
    running_bridge.renpy.config.screen_width = 1000
    running_bridge.renpy.config.screen_height = 500
    raw, _png = apply_screenshot(running_bridge.client.observe(screenshot=True))
    frame = dict(raw['frame'], width=50, height=25, scaled=True)
    result = running_bridge.client.click_at(10, 10, coordinate_space='screenshot', expected_frame_id=frame)
    assert result['ok'], result
    assert (result['x'], result['y']) == (200, 200)
    count = len(running_bridge.renpy._clicks)
    for invalid in [dict(frame, session_id='wrong'), dict(frame, frame_id='0' * 64),
                    dict(frame, width=0), dict(frame, logical_width=900),
                    dict(frame, original_width=200), dict(frame, height=True),
                    # A descriptor that lost a field is still a descriptor, not a hash.
                    {key: value for key, value in frame.items() if key != 'original_width'},
                    {key: value for key, value in frame.items() if key != 'logical_height'}]:
        refused = running_bridge.client.click_at(10, 10, coordinate_space='screenshot', expected_frame_id=invalid)
        assert refused['ok'] is False, refused
    for x, y in [(50, 10), (-0.1, 10), (10, float('inf'))]:
        refused = running_bridge.client.click_at(x, y, coordinate_space='screenshot', expected_frame_id=frame)
        assert refused['ok'] is False, refused
    assert len(running_bridge.renpy._clicks) == count


def test_a_frame_descriptor_is_matched_by_its_frame_id_not_an_added_sha256(running_bridge):
    """Frame A's descriptor carrying frame B's sha256 does not pass once the game shows B."""
    import hashlib
    import io
    from PIL import Image
    from renforge.observe import apply_screenshot

    def capture(colour):
        output = io.BytesIO()
        Image.new('RGB', (100, 50), colour).save(output, format='PNG')
        return output.getvalue()

    frame_a, frame_b = capture('black'), capture('white')
    running_bridge.renpy.config.screen_width = 1000
    running_bridge.renpy.config.screen_height = 500
    running_bridge.renpy.screenshot_to_bytes = lambda _size: frame_a
    raw, _png = apply_screenshot(running_bridge.client.observe(screenshot=True))
    mixed = dict(raw['frame'], sha256=hashlib.sha256(frame_b).hexdigest())

    running_bridge.renpy.screenshot_to_bytes = lambda _size: frame_b
    count = len(running_bridge.renpy._clicks)
    refused = running_bridge.client.click_at(10, 10, coordinate_space='screenshot', expected_frame_id=mixed)
    assert refused['ok'] is False, refused
    element = running_bridge.client.list_ui_elements()[1]
    hovered = running_bridge.client.hover_element(id=element['id'], expected_frame_id=mixed)
    assert hovered['ok'] is False and hovered['error'] == 'expected_frame_id guard failed', hovered
    assert len(running_bridge.renpy._clicks) == count and running_bridge.renpy._moves == []

    # On frame A itself the same descriptor still passes.
    running_bridge.renpy.screenshot_to_bytes = lambda _size: frame_a
    allowed = running_bridge.client.click_at(10, 10, coordinate_space='screenshot', expected_frame_id=mixed)
    assert allowed['ok'] is True, allowed


def test_one_pixel_custom_handler_is_a_key_listener_not_unclassified_input(running_bridge):
    from renforge.interaction import classify
    renpy = running_bridge.renpy

    class KeyListener:
        def event(self, ev, x, y, st):
            raise AssertionError('inspection must not invoke custom input')

    class ScreenDisplayable:
        screen_name = ('say', None)
        layer = 'screens'
        modal = False
        hiding = False
        widgets = {}
        scope = {}

    listener = KeyListener()
    screen = ScreenDisplayable()
    screen.children = [listener]
    _arm_stable_interaction(running_bridge, generation=10)
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    _showing(renpy, screen, render=_completed_render(800, 600, [screen],
        children=[(_completed_render(1, 1, [listener]), 0, 0, True, True)]))
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    assert snapshot['omitted']['unclassified'] is False
    # Nothing to point at, so it is not listed either.
    assert snapshot['input_candidates'] == []


def test_custom_displayables_holding_renpy_actions_are_controls(running_bridge):
    """A game displayable with a Ren'Py Action in ``action`` is a button; interface actions are chrome."""
    from renforge.interaction import classify
    renpy = running_bridge.renpy

    class Action:
        pass

    namespace = {"Action": Action}
    exec(compile("class ShowMenu(Action):\n    def __call__(self):\n        return None\n",
                 "renpy/common/00action_menu.rpy", "exec"), namespace)
    calls = []

    class GameAction(Action):
        def __call__(self):
            calls.append("bed")

    class GameButton:
        def __init__(self, action):
            self.action = action

        def event(self, ev, x, y, st):
            raise AssertionError('inspection must not invoke custom input')

    class ScreenDisplayable:
        screen_name = ('say', None)
        layer = 'screens'
        modal = False
        hiding = False
        widgets = {}
        scope = {}

    bed, save, clock = GameButton(GameAction()), GameButton(namespace["ShowMenu"]()), GameButton(None)
    screen = ScreenDisplayable()
    screen.children = [bed, save, clock]
    renpy.ui = types.SimpleNamespace(Action=Action)
    renpy.display.behavior.is_sensitive = lambda action: True
    renpy.display.behavior.run = lambda action: action()
    _arm_stable_interaction(running_bridge, generation=9)
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    _showing(renpy, screen, render=_completed_render(800, 600, [screen],
        children=[(_completed_render(60, 40, [bed]), 600, 300, True, True),
                  (_completed_render(40, 40, [save]), 700, 500, True, True),
                  (_completed_render(90, 40, [clock]), 10, 10, True, True)]))
    try:
        snapshot = classify(running_bridge.client.observe(screenshot=False))
        assert [(control['bounds']['x'], control['enabled']) for control in snapshot['controls']] == [
            (600, True), (10, False)]
        assert snapshot['controls'][0]['semantic'] is True
        assert [control['action'] for control in snapshot['chrome']] == ['ShowMenu']
        assert snapshot['input_candidates'] == []
        assert snapshot['omitted']['unclassified'] is False
        assert running_bridge.client.click_element(id=snapshot['controls'][0]['id'])['ok']
        assert calls == ['bed']
    finally:
        del renpy.ui


def test_custom_displayables_keeping_actions_under_a_click_attribute_are_controls(running_bridge):
    """A game's Interactable keeps a list of Actions in ``click_action``."""
    from renforge.interaction import classify
    renpy = running_bridge.renpy

    class Action:
        pass

    calls = []

    class Trigger(Action):
        def __init__(self, name):
            self.name = name

        def __call__(self):
            calls.append(self.name)

    class Interactable:
        def __init__(self, click_action, alt_action=None):
            self.click_action = click_action
            self.alt_action = alt_action

        def event(self, ev, x, y, st):
            raise AssertionError('inspection must not invoke custom input')

    class Ambiguous:
        def __init__(self):
            self.click_action = Trigger("a")
            self.on_click = Trigger("b")

        def event(self, ev, x, y, st):
            raise AssertionError('inspection must not invoke custom input')

    class ScreenDisplayable:
        screen_name = ('location_campus', None)
        layer = 'screens'
        modal = False
        hiding = False
        widgets = {}
        scope = {}

    hotspot = Interactable([Trigger("wave_blue"), Trigger("plaza_wave_blue")])
    unsure = Ambiguous()
    screen = ScreenDisplayable()
    screen.children = [hotspot, unsure]
    renpy.ui = types.SimpleNamespace(Action=Action)
    renpy.display.behavior.is_sensitive = lambda action: True
    renpy.display.behavior.run = lambda action: [item() for item in (action if isinstance(action, list) else [action])] and None
    _arm_stable_interaction(running_bridge, generation=9)
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    _showing(renpy, screen, render=_completed_render(800, 600, [screen],
        children=[(_completed_render(60, 40, [hotspot]), 600, 300, True, True),
                  (_completed_render(60, 40, [unsure]), 100, 100, True, True)]))
    try:
        snapshot = classify(running_bridge.client.observe(screenshot=False))
        assert [control['bounds']['x'] for control in snapshot['controls']] == [600]
        # Two click attributes are ambiguous: still reported as unknown input.
        assert len(snapshot['input_candidates']) == 1
        assert running_bridge.client.click_element(id=snapshot['controls'][0]['id'])['ok']
        assert calls == ["wave_blue", "plaza_wave_blue"]
    finally:
        del renpy.ui


def test_unfocused_menu_actions_are_sensitive_distinct_and_guarded(running_bridge):
    from renforge.interaction import classify
    renpy = running_bridge.renpy
    calls = []

    class Action:
        def __init__(self, value, enabled=True):
            self.value, self.enabled = value, enabled
        def __call__(self):
            calls.append(self.value)

    class ScreenDisplayable:
        screen_name = ('branch_picker', None)
        layer = 'custom_layer'
        modal = False
        hiding = False
        children = []
        widgets = {}

    first, second, disabled = Action(1), Action(2), Action(3, False)
    screen = ScreenDisplayable()
    screen.scope = {'items': [_menu_entry('Repeat', first),
        _menu_entry('Repeat', second),
        _menu_entry('Disabled', disabled),
        _menu_entry('Caption', None)]}
    _arm_stable_interaction(running_bridge, generation=9)
    _showing(renpy, screen, layer='custom_layer')
    renpy.display.behavior.is_sensitive = lambda action: action.enabled
    renpy.display.behavior.run = lambda action: action()
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    assert len(snapshot['controls']) == 3
    assert all(item['bounds'] is None for item in snapshot['controls'])
    assert len(running_bridge.client.list_menu_choices()) == 3
    assert running_bridge.client.select_choice(text='Repeat')['ok'] is False
    assert running_bridge.client.select_choice(index=2)['error'] == 'disabled'
    screen.scope['items'][1].action = Action(22)
    stale = running_bridge.client.select_choice(index=1, interaction=9, observation_id=snapshot['observation_id'])
    assert stale['error'] == 'stale'
    assert calls == []
    selected = running_bridge.client.select_choice(index=1)
    assert selected['ok'] and selected['via'] == 'action'
    assert calls == [22]
    clicked = running_bridge.client.click_element(id='branch_picker/item/0')
    assert clicked['ok'] and clicked['via'] == 'action'
    assert calls == [22, 1]


def test_nested_interaction_replies_before_the_handler_returns(running_bridge):
    """ShowMenu outside the game menu runs a nested interaction inside the handler."""
    renpy = running_bridge.renpy
    globs = running_bridge.globs
    release = threading.Event()

    def handler(payload):
        for callback in list(renpy.config.start_interact_callbacks):
            callback()
        release.wait(5)
        return {"ok": True, "late": True}

    globs["_RENFORGE_HANDLERS"]["rf_nested"] = handler
    try:
        reply = running_bridge.client.request("rf_nested", {})
        release.set()
        explicit = running_bridge.client.request("rf_nested", {"interaction_id": "menu-1"})
    finally:
        release.set()
        del globs["_RENFORGE_HANDLERS"]["rf_nested"]
    assert reply["ok"] is True
    assert reply["nested_interaction"] is True
    # Only an id the caller sent is echoed.
    assert "interaction_id" not in reply
    assert explicit["nested_interaction"] is True and explicit["interaction_id"] == "menu-1"


def test_a_request_drained_inside_a_nested_interaction_restores_the_outer_context(running_bridge):
    """An observe sent while an action's nested interaction runs leaves the action's correlation id."""
    import sys

    renpy = running_bridge.renpy
    globs = running_bridge.globs
    bridge = sys.modules["_renforge_runtime"].bridge
    inner_done, after = threading.Event(), []

    def outer(payload):
        for callback in list(renpy.config.start_interact_callbacks):
            callback()  # the nested interaction starts: the outer request is answered early
        deadline = time.monotonic() + 5
        while not inner_done.is_set() and time.monotonic() < deadline:
            globs["renforge_drain_bridge"]()  # the nested interaction's periodic drain
            time.sleep(0.01)
        after.append((bridge.current_correlation_id, bridge.current_request))
        return {"ok": True}

    def inner(payload):
        inner_done.set()
        return {"ok": True}

    globs["_RENFORGE_HANDLERS"]["rf_outer"] = outer
    globs["_RENFORGE_HANDLERS"]["rf_inner"] = inner
    try:
        early = running_bridge.client.request("rf_outer", {"interaction_id": "outer-1"})
        assert early["nested_interaction"] is True
        assert running_bridge.client.request("rf_inner", {}) == {"ok": True}
        deadline = time.monotonic() + 5
        while not after and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        inner_done.set()
        del globs["_RENFORGE_HANDLERS"]["rf_outer"]
        del globs["_RENFORGE_HANDLERS"]["rf_inner"]
    correlation, request = after[0]
    assert correlation == "outer-1"
    assert request is not None and request.command == "rf_outer"


@pytest.mark.parametrize("ending", ["returns", "raises", "returns_failure"])
def test_an_early_nested_reply_is_not_overwritten_when_the_handler_ends(running_bridge, ending):
    """The listener may already be sending the nested reply; the handler's own end leaves it alone."""
    import sys

    renpy = running_bridge.renpy
    globs = running_bridge.globs
    bridge = sys.modules["_renforge_runtime"].bridge
    release = threading.Event()
    seen = []

    def handler(payload):
        seen.append(bridge.current_request)
        for callback in list(renpy.config.start_interact_callbacks):
            callback()
        release.wait(5)
        if ending == "raises":
            raise RuntimeError("the nested interaction failed later")
        if ending == "returns_failure":
            # A handler that catches its action's error and answers with it.
            return {"ok": False, "error": "RuntimeError: the action failed later", "late": True}
        return {"ok": True, "late": True}

    globs["_RENFORGE_HANDLERS"]["rf_nested"] = handler
    try:
        reply = running_bridge.client.request("rf_nested", {})
        release.set()
        deadline = time.monotonic() + 5
        while bridge.current_request is seen[0] and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        release.set()
        del globs["_RENFORGE_HANDLERS"]["rf_nested"]
    assert reply["nested_interaction"] is True
    assert bridge.current_request is not seen[0]
    assert seen[0].result["nested_interaction"] is True and "late" not in seen[0].result
    assert seen[0].error is None
    # How the action ended is an event; a failure is also a bridge error.
    ended = [event for event in list(bridge.events) if event["type"] == "nested_action.ended"]
    errors = [event for event in list(bridge.events)
              if event["type"] == "bridge.error" and event.get("where") == "nested_action"]
    assert ended[-1]["command"] == "rf_nested"
    if ending != "returns":
        assert ended[-1]["ok"] is False and "failed later" in ended[-1]["error"]
        assert "failed later" in errors[-1]["error"]
    else:
        assert ended[-1]["ok"] is True and not errors


def test_a_hiding_choice_screen_offers_no_menu_entries(running_bridge):
    """A lingering hide transform keeps the screen drawn, but it takes no input."""
    from renforge.interaction import classify
    renpy = running_bridge.renpy

    class ScreenDisplayable:
        screen_name = ('choice', None)
        layer = 'screens'
        modal = False
        hiding = False
        widgets = {}

    item = _menu_entry("Team A", object())
    screen = ScreenDisplayable()
    screen.scope = {"items": [item]}
    screen.children = []
    screen.phase = 3
    _arm_stable_interaction(running_bridge, generation=11)
    _showing(renpy, screen, render=_completed_render(800, 600, [screen]))
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    assert snapshot['controls'] == []
    screen.phase = 2
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    assert [control['text'] for control in snapshot['controls']] == ['Team A']


def test_engine_chrome_action_table(running_bridge):
    """Which engine action lists are interface chrome rather than a story decision."""
    globs = running_bridge.globs
    chrome = globs["_renforge_engine_chrome_action"]
    namespace = {}
    source = "".join("class %s(object):\n    screen = 'load'\n    def __call__(self):\n        return None\n" % name
                     for name in ("Play", "ShowMenu", "OpenURL", "Jump", "FileTakeScreenshot"))
    exec(compile(source, "renpy/common/00action_audio.rpy", "exec"), namespace)
    play, show_menu, open_url, jump, shot = (namespace[name]() for name in (
        "Play", "ShowMenu", "OpenURL", "Jump", "FileTakeScreenshot"))
    # Menu buttons that each run Play("sound", ...) before their real action.
    assert chrome([play, show_menu]) is True
    assert chrome([play, open_url]) is True
    assert chrome([play, jump]) is False
    assert chrome([play]) is False  # a sound button on its own is the game's
    # A skip button that also shows its indicator screen.
    source = "".join("class %s(object):\n    screen = 'x'\n    def __call__(self):\n        return None\n" % name
                     for name in ("Skip", "Show"))
    exec(compile(source, "renpy/common/00action_other.rpy", "exec"), namespace)
    show = namespace["Show"]()
    assert chrome([show, namespace["Skip"]()]) is True
    assert chrome([show]) is False  # showing a screen alone is gameplay
    # Ren'Py runs nested action lists: action [Play(...)], OpenURL(...)
    action_list = globs["_renforge_action_list"]
    assert chrome(action_list(([play], open_url))) is True
    # The save thumbnail is taken before a menu opens, even a game's own
    # (Show("pause_menu")); beside a story action it is not chrome.
    assert chrome([shot]) is True
    assert chrome([shot, show]) is True
    assert chrome([shot, show_menu]) is True
    assert chrome([shot, jump]) is False
    assert chrome([shot, show, jump]) is False


def test_observe_reports_whether_the_statement_was_seen(running_bridge):
    renpy = running_bridge.renpy
    seen = {"value": False}
    renpy.game = types.SimpleNamespace(context=lambda: types.SimpleNamespace(
        interacting=True, scene_lists=types.SimpleNamespace(layers={}),
        seen_current=lambda ever: seen["value"] if ever is False else None))
    renpy.display.interface.ongoing_transition = None
    renpy.get_filename_line = lambda: ("game/script.rpy", 1)
    renpy.config.overlay_screens = []
    renpy.get_screen = lambda name: None
    assert running_bridge.client.observe(screenshot=False)["seen"] is False
    seen["value"] = True
    assert running_bridge.client.observe(screenshot=False)["seen"] is True


def test_a_short_pause_is_not_pending_forever_when_the_interaction_keeps_restarting(running_bridge, monkeypatch):
    """A 1 s pause stops reading as pending once its delay passes, though each restart resets interact_time."""
    renpy = running_bridge.renpy

    class PauseBehavior:
        delay = 1.0

    clock = {"now": 100.0}
    pause = PauseBehavior()
    root = types.SimpleNamespace(render_of=[pause], children=[])
    monkeypatch.setattr(renpy.display, "render", types.SimpleNamespace(screen_render=root), raising=False)
    monkeypatch.setattr(renpy.display, "behavior", types.SimpleNamespace(PauseBehavior=PauseBehavior), raising=False)
    monkeypatch.setattr(renpy.display, "core", types.SimpleNamespace(get_time=lambda: clock["now"]), raising=False)
    interface = types.SimpleNamespace(interact_time=clock["now"])
    monkeypatch.setattr(renpy.display, "interface", interface, raising=False)
    pending = running_bridge.globs["_renforge_short_pause_pending"]
    assert pending() is True
    # Each restart moves interact_time up; the pause itself is the same.
    for _ in range(5):
        clock["now"] += 1.0
        interface.interact_time = clock["now"] - 0.1
    assert pending() is False


def test_the_bridge_keeps_the_last_exception_for_the_error_screen(running_bridge):
    import sys
    renpy = running_bridge.renpy
    bridge = sys.modules["_renforge_runtime"].bridge
    renpy.config.exception_handler("While running game code:\nNameError: name 'x' is not defined\n", "full", "/g/traceback.txt")
    assert bridge.last_exception == {"message": "NameError: name 'x' is not defined", "traceback_file": "/g/traceback.txt"}

    # Scripts that do not parse: Ren'Py keeps why in renpy.parser.parse_errors.
    renpy.parser = types.SimpleNamespace(parse_errors=["\nThe label start is defined twice, at File \"a.rpy\", line 2:\n"])
    assert running_bridge.globs["_renforge_first_parse_error"]() == 'The label start is defined twice, at File "a.rpy", line 2:'


def test_a_shown_screen_counts_as_kept_up_from_the_next_interaction(running_bridge):
    import sys

    class ScreenDisplayable:
        def __init__(self, name, transient):
            self.screen_name, self.transient, self.layer, self.modal = (name, None), transient, "screens", False

    bridge = sys.modules["_renforge_runtime"].bridge
    collect = running_bridge.globs["_renforge_collect_interaction"]
    hud, say = ScreenDisplayable("notebook_button", False), ScreenDisplayable("say", True)

    def kept_up(*nodes):
        inventory = {"nodes": [(node, "screens", None, None, ()) for node in nodes], "truncated": False}
        return {screen["name"]: screen["kept_up"] for screen in collect(inventory)[0]}

    bridge.observe_generation = 5
    assert kept_up(hud, say) == {"notebook_button": False, "say": False}  # shown with this line
    bridge.observe_generation = 6
    assert kept_up(hud, ScreenDisplayable("say", True)) == {"notebook_button": True, "say": False}


def test_screens_a_save_restores_count_as_kept_up(running_bridge, monkeypatch):
    """Loading rebuilds screen objects; the HUD in the save was shown before it."""
    import sys

    class ScreenDisplayable:
        def __init__(self, name, transient):
            self.screen_name, self.transient, self.layer, self.modal = (name, None), transient, "screens", False

    renpy = running_bridge.renpy
    bridge = sys.modules["_renforge_runtime"].bridge
    globs = running_bridge.globs
    hud, say = ScreenDisplayable("profile_button", False), ScreenDisplayable("say", True)
    entries = [types.SimpleNamespace(displayable=hud), types.SimpleNamespace(displayable=object())]
    context = types.SimpleNamespace(scene_lists=types.SimpleNamespace(layers={"screens": entries}))
    monkeypatch.setattr(renpy, "game", types.SimpleNamespace(context=lambda: context), raising=False)
    bridge.observe_generation = 40
    globs["_renforge_mark_restored_screens"]()
    inventory = {"nodes": [(node, "screens", None, None, ()) for node in (hud, say)], "truncated": False}
    screens = globs["_renforge_collect_interaction"](inventory)[0]
    assert {s["name"]: s["kept_up"] for s in screens} == {"profile_button": True, "say": False}

    # A restored screen Ren'Py rebuilds before the first interaction (a game's
    # quick menu, after changing language on load) still counts by name.
    bridge.screen_first_seen = {}
    bridge.restored_screens = (40, {("profile_button", "screens")})
    rebuilt = ScreenDisplayable("profile_button", False)
    inventory = {"nodes": [(rebuilt, "screens", None, None, ())], "truncated": False}
    assert globs["_renforge_collect_interaction"](inventory)[0][0]["kept_up"] is True

    # A game that assigns its own after_load list during init gets the
    # hook back at the next interaction.
    renpy.config.after_load_callbacks = ["game's own"]
    renpy.config.start_interact_callbacks[0]()
    assert renpy.config.after_load_callbacks[-1].__name__ == "_renforge_mark_restored_screens"


def test_a_button_that_does_nothing_on_click_is_inert(running_bridge):
    """A tutorial shows decorative image buttons with action NullAction()."""
    inert = running_bridge.globs["_renforge_inert_action"]
    namespace = {}
    source = "".join("class %s(object):\n    def __call__(self):\n        return None\n" % name
                     for name in ("NullAction", "Play", "SelectedIf", "Jump"))
    exec(compile(source, "renpy/common/00action_other.rpy", "exec"), namespace)
    null, play, selected, jump = (namespace[name]() for name in ("NullAction", "Play", "SelectedIf", "Jump"))
    assert inert([null]) is True
    assert inert([null, play, selected]) is True
    assert inert([null, jump]) is False
    assert inert([]) is False  # no action at all is reported as disabled instead
    # A game class that merely shares the name is the game's own action.
    game = {}
    exec(compile("class NullAction(object):\n    def __call__(self):\n        return 1\n", "game/x.rpy", "exec"), game)
    assert inert([game["NullAction"]()]) is False


def test_a_screens_key_binding_names_its_action(running_bridge):
    """`key "K_SPACE" action Return()` is how a screen says "Press SPACE to go on"."""
    globs = running_bridge.globs
    Keymap = getattr(running_bridge.renpy.display.behavior, "Keymap", None)
    if Keymap is None:
        Keymap = type("Keymap", (), {})
        running_bridge.renpy.display.behavior.Keymap = Keymap
    namespace = {}
    exec(compile("class Return(object):\n    def __call__(self):\n        return True\n"
                 "class Rollback(object):\n    def __call__(self):\n        return None\n",
                 "renpy/common/00action_other.rpy", "exec"), namespace)
    keymap = Keymap()
    keymap.keymap = {"K_SPACE": namespace["Return"](), "rollback": namespace["Rollback"](),
                     "shift_K_c": namespace["Return"](), "mousedown_1": namespace["Return"](),
                     "d": namespace["Return"](), "keydown_K_e": namespace["Return"](),
                     "keyup_K_f": namespace["Return"](), "K_F5": namespace["Return"]()}
    screen = types.SimpleNamespace()
    found = globs["_renforge_key_bindings"]({"nodes": [(keymap, "screens", "intro_prefs", screen, ())]})
    # Interface actions (Rollback) and mouse bindings are left out.
    assert [item["binding"] for item in found] == [
        "K_SPACE", "shift_K_c", "d", "keydown_K_e", "keyup_K_f", "K_F5"]
    assert all(isinstance(item["action"], str) for item in found)
    assert {item["binding"]: item["act"] for item in found} == {
        "K_SPACE": "key/space", "shift_K_c": None, "d": "key/d", "keydown_K_e": "key/e",
        "keyup_K_f": None, "K_F5": None}
    assert all(item["screen"] == "intro_prefs" for item in found)


def test_overlay_input_is_chrome_and_the_line_is_still_dismissed(running_bridge):
    """A text field on an overlay screen is chrome; the line is still one to click past."""
    import sys

    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class Input:
        def __init__(self):
            self.editable = True

    class SayBehavior:
        def __init__(self):
            self.dismiss = ["dismiss"]

    class ScreenDisplayable:
        def __init__(self, name, child=None, widgets=None):
            self.screen_name = (name, None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.scope = {}
            self.widgets = widgets or {}
            self.child = child
            self.children = [child] if child is not None else []

    widget = Input()
    say = ScreenDisplayable("say", child=SayBehavior())
    menu = ScreenDisplayable("quick_menu", widgets={"search": widget}, child=widget)
    _showing(renpy, say, menu)
    renpy.display.interface.text_rect = (10, 10, 80, 24)
    renpy.config.overlay_screens = ["quick_menu"]
    bridge = sys.modules["_renforge_runtime"].bridge
    bridge.last_say = "The gate is quiet."
    bridge.last_who = "Elder"
    renpy.config.start_interact_callbacks[0]()

    snapshot = classify(running_bridge.client.observe(screenshot=False))
    assert snapshot["forward"] == "dismiss", snapshot
    assert snapshot["controls"] == []
    assert len(snapshot["chrome"]) == 1
    assert snapshot["chrome"][0]["role"] == "input"
    posted = running_bridge.client.dismiss_if(interaction=snapshot["interaction"])
    assert posted.get("ok") is True, posted
    assert renpy._queued_events[-1] == "dismiss"


def test_observe_dismiss_guard_and_stale_act(running_bridge):
    """The bridge snapshot and the dismiss/act guards run against a fake interact."""
    import sys

    from renforge.interaction import classify

    renpy = running_bridge.renpy
    renpy.display.focus.focus_list[:] = []

    class SayBehavior:
        def __init__(self):
            self.dismiss = ["dismiss"]

    class ScreenDisplayable:
        def __init__(self):
            self.screen_name = ("say", None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.child = SayBehavior()
            self.children = [self.child]

    renpy.game = types.SimpleNamespace(
        context=lambda: types.SimpleNamespace(
            interacting=True,
            scene_lists=types.SimpleNamespace(
                layers={
                    "screens": [types.SimpleNamespace(displayable=ScreenDisplayable())],
                }
            ),
        )
    )
    renpy.display.interface.ongoing_transition = {}
    renpy.get_filename_line = lambda: ("game/script.rpy", 16)
    renpy.config.overlay_screens = ["quick_menu"]
    renpy.get_screen = lambda name: None

    bridge = sys.modules["_renforge_runtime"].bridge
    bridge.current_label = "start"
    bridge.last_say = "The gate is quiet."
    bridge.last_who = "Elder"
    assert renpy.config.start_interact_callbacks, "observe generation callback was not installed"
    renpy.config.start_interact_callbacks[0]()

    # Ren'Py's store binds `list` to RevertableList. SayBehavior.dismiss is a
    # builtin list, so the collector must not use the store name.
    class _RevertableList(list):
        pass

    previous_list = running_bridge.globs.get("list", list)
    running_bridge.globs["list"] = _RevertableList
    try:
        raw = running_bridge.client.observe(screenshot=False)
    finally:
        running_bridge.globs["list"] = previous_list
    assert raw.get("error") is None, raw
    snapshot = classify(raw)
    assert snapshot["interaction"] == 1
    assert snapshot["stable"] is True
    assert snapshot["forward"] == "dismiss"
    assert snapshot["say_dismiss"] == "dismiss"
    assert snapshot["label"] == "start"
    assert snapshot["dialogue"] == {"who": "Elder", "what": "The gate is quiet."}
    assert snapshot["statement"] == {"file": "game/script.rpy", "line": 16}

    # The label is the one holding the running statement. The last label
    # entered goes stale after a call returns or an after_load label runs
    # others; Ren'Py's own _call_ return points are not labels a
    # player is in.
    class Node:
        def __init__(self, line, block=()):
            self.filename, self.linenumber, self.block = "game/script.rpy", line, list(block)

        def get_children(self, f):
            f(self)
            for node in self.block:
                node.get_children(f)

    class Label(Node):
        def __init__(self, name, line, block=()):
            super().__init__(line, block)
            self.name = name

    namemap = {"start": Label("start", 1, [Node(2)]), "gate": Label("gate", 12, [Node(14), Node(16), Node(17)]),
               "_call_helper_1": Label("_call_helper_1", 15), "helper": Label("helper", 30, [Node(31)])}
    renpy.game.script = types.SimpleNamespace(namemap=namemap)
    bridge.current_label = "helper"
    assert classify(running_bridge.client.observe(screenshot=False))["label"] == "gate"
    # A line past the end of every label (a top-level define) is in none.
    explain = running_bridge.globs["_renforge_enclosing_label"]
    assert explain("game/script.rpy", 20) is None
    assert explain("game/script.rpy", 31) == "helper"
    # A story line below an empty-block label runs by falling through it
    # (`label start:` with the story unindented below).
    assert explain("game/script.rpy", 20, falls_through=True) == "gate"
    assert explain("game/script.rpy", 0, falls_through=True) is None

    queued = list(renpy._queued_events)
    stale = running_bridge.client.dismiss_if(interaction=0)
    assert stale.get("ok") is False and stale.get("error") == "stale", stale
    assert renpy._queued_events == queued

    posted = running_bridge.client.dismiss_if(interaction=1)
    assert posted.get("ok") is True, posted
    assert renpy._queued_events[-1] == "dismiss"

    refused = running_bridge.client.act(interaction=0, control_id="screen/button/0")
    assert refused.get("ok") is False and refused.get("error") == "stale", refused


def test_input_outside_focus_list_is_typed_and_submitted(running_bridge):
    """renpy.input's Input never joins focus_list. act still types and submits it."""
    import sys

    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class Input:
        def __init__(self):
            self.editable = True
            self.content = ""

    class Text:
        def __init__(self, text):
            self._text = text

        def _tts_all(self, raw=False):
            return self._text

    class ScreenDisplayable:
        def __init__(self, widget):
            self.screen_name = ("input", None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.scope = {"prompt": "Your name... (Default: Corin)"}
            self.widgets = {"input": widget}
            self.child = widget
            self.children = [Text("Your name... (Default: Corin)"), widget]

    widget = Input()
    _showing(renpy, ScreenDisplayable(widget))
    renpy.display.interface.text_rect = (100, 200, 400, 36)
    renpy.get_filename_line = lambda: ("game/script.rpy", 165)
    bridge = sys.modules["_renforge_runtime"].bridge
    bridge.current_label = "name"
    bridge.last_say = "You left your name blank."
    bridge.last_who = "Tess"
    renpy.config.start_interact_callbacks[0]()

    raw = running_bridge.client.observe(screenshot=False)
    snapshot = classify(raw)
    assert snapshot["forward"] == "choose", snapshot
    assert snapshot["dialogue"] is None
    controls = snapshot["controls"]
    assert len(controls) == 1, controls
    assert controls[0]["id"] == "input/input"
    assert controls[0]["operations"] == ["text"]
    assert controls[0]["text"] == "Your name... (Default: Corin)"
    assert controls[0]["bounds"] == {"x": 100, "y": 200, "width": 400, "height": 36}

    reply = running_bridge.client.act(
        interaction=snapshot["interaction"],
        control_id="input/input",
        text="Corin",
    )
    assert reply.get("ok") is True, reply
    assert reply["operation"] == "text"
    assert reply["submitted"] is True
    assert [event.text for event in renpy._pygame_events] == list("Corin")
    assert "input_enter" in renpy._queued_events

    empty = running_bridge.client.act(
        interaction=snapshot["interaction"],
        control_id="input/input",
        text="",
    )
    assert empty.get("ok") is True, empty
    assert empty["characters"] == 0
    assert renpy._queued_events.count("input_enter") == 2


def test_act_text_replaces_a_prefilled_input(running_bridge):
    """VariableInputValue starts with a default. text replaces it instead of appending."""
    import sys

    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class Input:
        def __init__(self):
            self.editable = True
            self.content = "Remy"
            self.caret_pos = 4
            self.length = 8
            self.allow = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
            self.exclude = None

        def update_text(self, new_content, editable, check_size=False):
            self.content = new_content
            self.editable = editable
            self.check_size = check_size

    class Text:
        def __init__(self, text):
            self._text = text

        def _tts_all(self, raw=False):
            return self._text

    class ScreenDisplayable:
        def __init__(self, widget):
            self.screen_name = ("name_entry", None)
            self.layer = "screens"
            self.modal = True
            self.hiding = False
            self.scope = {}
            self.widgets = {"input": widget}
            self.child = widget
            self.children = [Text("Name"), widget]

    widget = Input()
    _showing(renpy, ScreenDisplayable(widget))
    renpy.display.interface.text_rect = (100, 200, 400, 36)
    renpy.get_filename_line = lambda: ("game/script.rpy", 60)
    bridge = sys.modules["_renforge_runtime"].bridge
    bridge.current_label = "part1_landing"
    bridge.last_say = ""
    bridge.last_who = ""
    renpy.config.start_interact_callbacks[0]()

    raw = running_bridge.client.observe(screenshot=False)
    snapshot = classify(raw)
    reply = running_bridge.client.act(
        interaction=snapshot["interaction"],
        control_id=snapshot["controls"][0]["id"],
        text="Alex!",
    )
    assert reply.get("ok") is True, reply
    assert reply["replaced"] is True
    assert reply["characters"] == 4
    assert widget.content == "Alex"
    assert renpy._pygame_events == []
    assert renpy._queued_events == ["input_enter"]

    renpy._queued_events.clear()
    limited = running_bridge.client.act(
        interaction=snapshot["interaction"],
        control_id=snapshot["controls"][0]["id"],
        text="Alexander",
    )
    assert limited.get("ok") is True, limited
    assert widget.content == "Alexande"
    assert limited["characters"] == 8

    renpy._queued_events.clear()
    rejected = running_bridge.client.act(
        interaction=snapshot["interaction"],
        control_id=snapshot["controls"][0]["id"],
        text="!!!",
    )
    assert rejected.get("ok") is False, rejected
    assert rejected["error"] == "text_rejected"
    assert widget.content == "Alexande"
    assert renpy._queued_events == []

    cleared = running_bridge.client.act(
        interaction=snapshot["interaction"],
        control_id=snapshot["controls"][0]["id"],
        text="",
    )
    assert cleared.get("ok") is True, cleared
    assert widget.content == ""
    assert cleared["characters"] == 0


def test_act_runs_the_button_action_and_image_only_splits_siblings(running_bridge):
    """An image button is named by its action and activated by running it."""
    from renforge.interaction import classify

    renpy = running_bridge.renpy

    def NextHour():
        return None

    class Function:
        def __init__(self):
            self.callable = NextHour
            self.args = ()
            self.kwargs = {}
            self.calls = 0

        def __call__(self):
            self.calls += 1
            jump = getattr(self, "jump", None)
            if jump is not None:
                raise jump("harbor")
            return "advanced"

    class Return:
        def __init__(self):
            self.calls = 0

        def __call__(self):
            self.calls += 1
            return None

    class Idle:
        def __init__(self, filename):
            self.filename = filename

    class ImageButton:
        def __init__(self, filename, action=None):
            self.state_children = {"idle_": Idle(filename)}
            self.clicked = action
            self.action = action

    def _focus(widget, x):
        focus = _FakeFocus("", x, 0, 40, 40, widget=widget)
        focus.screen_name = "sandbox"
        return focus

    advance = Function()
    okay = Return()
    cancel = Return()
    hourglass = _focus(ImageButton("images/dial_tile.png", advance), 0)
    ok = _focus(ImageButton("images/ok.png", okay), 50)
    dismissed = _focus(ImageButton("images/cancel.png", cancel), 100)
    plain_widget = ImageButton("images/button_plain.png")
    plain = _focus(plain_widget, 150)
    _arm_stable_interaction(running_bridge, generation=5)
    renpy.display.focus.focus_list[:] = [hourglass, ok, dismissed, plain]

    ended = []

    def _run(action):
        if action is None:
            return None
        if isinstance(action, (list, tuple)):
            rv = None
            for item in action:
                new_rv = _run(item)
                if new_rv is not None:
                    rv = new_rv
            return rv
        return action()

    renpy.display.behavior.run = _run
    renpy.end_interaction = lambda value: ended.append(value)

    snapshot = classify(running_bridge.client.observe(screenshot=False))
    by_id = {item["id"]: item for item in snapshot["controls"]}
    assert set(by_id) == {
        "sandbox/Function(NextHour)",
        "sandbox/Return/ok.png",
        "sandbox/Return/cancel.png",
        "sandbox/button_plain.png",
    }
    assert by_id["sandbox/Function(NextHour)"]["image"] == "dial_tile.png"
    assert by_id["sandbox/Return/ok.png"]["image"] == "ok.png"

    # A click-only control refuses text or a value rather than clicking.
    for extra in ({"text": ""}, {"value": 1}):
        refused = running_bridge.client.act(interaction=5, control_id="sandbox/Function(NextHour)", **extra)
        assert refused.get("ok") is False and refused.get("error") == "unsupported", refused
    assert advance.calls == 0

    reply = running_bridge.client.act(
        interaction=5,
        control_id="sandbox/Function(NextHour)",
    )
    assert reply.get("ok") is True, reply
    assert reply["via"] == "action"
    assert "x" not in reply
    assert advance.calls == 1
    assert ended == ["advanced"]
    assert renpy._clicks == []
    assert renpy._pygame_events == []

    ok.widget.enabled = False
    disabled = running_bridge.client.act(interaction=5, control_id="sandbox/Return/ok.png")
    assert disabled.get("ok") is False and disabled.get("error") == "disabled", disabled
    assert okay.calls == 0
    assert renpy._clicks == []

    pointed = running_bridge.client.act(interaction=5, control_id="sandbox/button_plain.png")
    assert pointed.get("ok") is True, pointed
    assert pointed["via"] == "pointer"
    assert (pointed["x"], pointed["y"]) == (170, 20)
    assert renpy._clicks == [(1, 170, 20)]
    assert advance.calls == 1

    class JumpOut(Exception):
        pass

    renpy.game.JumpOutException = JumpOut
    advance.jump = JumpOut
    with pytest.raises(JumpOut) as raised:
        running_bridge.globs["_renforge_h_act"](
            {"interaction": 5, "id": "sandbox/Function(NextHour)"}
        )
    preserved = getattr(raised.value, "renforge_result", None)
    assert preserved["via"] == "action"
    assert preserved["ok"] is True
    assert renpy._clicks == [(1, 170, 20)]


def test_act_sets_adjustments_and_drops_a_named_drag(running_bridge):
    """Bars, viewports, and drags are driven through the objects Ren'Py already calls."""
    from renforge.interaction import classify

    renpy = running_bridge.renpy

    class Adjustment:
        def __init__(self, value, span):
            self.value = value
            self.range = span
            self.step = 1
            self.page = 10

        def change(self, value):
            if value < 0:
                value = 0
            if value > self.range:
                value = self.range
            self.value = value
            return None

    class Preference:
        def get_selected(self):
            return True

    class Bar:
        def __init__(self, adjustment):
            self.adjustment = adjustment
            self.action = Preference()
            self.value = self.action  # bar value Preference("music volume")
            self.mcp_id = "volume"

    class Viewport:
        def __init__(self, horizontal, vertical):
            self.xadjustment = horizontal
            self.yadjustment = vertical

    class Drag:
        def __init__(self, name, filename, x):
            self.drag_name = name
            self.draggable = name != "slot"
            self.droppable = True
            self.child = types.SimpleNamespace(filename=filename)
            self.x, self.y, self.w, self.h = x, 0, 40, 40
            self.clicked = None
            self.dragged = None
            self.dropped = None

    class ScreenDisplayable:
        def __init__(self, widgets, children):
            self.screen_name = ("puzzle", None)
            self.layer = "screens"
            self.modal = False
            self.hiding = False
            self.widgets = widgets
            self.children = children
            self.child = children[0]

    volume = Adjustment(2, 10)
    horizontal = Adjustment(0, 100)
    vertical = Adjustment(5, 80)
    bar = Bar(volume)
    page = Viewport(horizontal, vertical)
    ribbon = Drag("ribbon", "images/ribbon.png", 0)
    slot = Drag("slot", "images/slot.png", 50)
    calls = []

    def clicked():
        calls.append("clicked")
        return None

    def dragged(joined, drop):
        calls.append(("dragged", None if drop is None else drop.drag_name, joined[0] is ribbon))
        return None

    def dropped(target, joined):
        calls.append(("dropped", target.drag_name))
        return None

    ribbon.clicked = clicked
    ribbon.dragged = dragged
    slot.dropped = dropped
    # Ren'Py looks for a drop target among the source's drag group only.
    ribbon.drag_group = slot.drag_group = types.SimpleNamespace(children=[ribbon, slot])
    screen = ScreenDisplayable({"page": page}, [page, ribbon, slot])
    _arm_stable_interaction(running_bridge, generation=6)
    renpy.game.context = lambda: types.SimpleNamespace(
        interacting=True,
        scene_lists=types.SimpleNamespace(
            layers={"screens": [types.SimpleNamespace(displayable=screen)]}
        ),
    )
    renpy.display.interface.ongoing_transition = {}
    focus = _FakeFocus("", 200, 200, 80, 16, widget=bar)
    focus.screen_name = "puzzle"
    renpy.display.focus.focus_list[:] = [focus]

    def _run(action, *args):
        return action(*args)

    renpy.display.behavior.run = _run

    snapshot = classify(running_bridge.client.observe(screenshot=False))
    by_id = {item["id"]: item for item in snapshot["controls"]}
    assert set(by_id) == {"puzzle/volume", "puzzle/page", "puzzle/ribbon", "puzzle/slot"}
    assert by_id["puzzle/volume"]["operations"] == ["value"]
    assert by_id["puzzle/volume"]["adjustment"] == {"value": 2, "range": 10, "step": 1, "page": 10}
    assert by_id["puzzle/volume"]["selected"] is True
    assert by_id["puzzle/volume"]["scroll"] is False  # a slider is input
    assert by_id["puzzle/page"]["scroll"] is True
    assert by_id["puzzle/page"]["adjustment"]["x"]["range"] == 100
    assert by_id["puzzle/page"]["adjustment"]["y"]["value"] == 5
    assert by_id["puzzle/ribbon"]["image"] == "ribbon.png"
    assert by_id["puzzle/ribbon"]["operations"] == ["drop", "click"]

    valued = running_bridge.client.act(interaction=6, control_id="puzzle/volume", value=11)
    assert valued.get("ok") is True, valued
    assert valued["via"] == "action"
    assert valued["value"] == 10
    assert volume.value == 10

    shifted = running_bridge.client.act(interaction=6, control_id="puzzle/page", x=3, y=4)
    assert shifted.get("ok") is True, shifted
    assert shifted["x"] == 3
    assert shifted["y"] == 4
    assert horizontal.value == 3
    assert vertical.value == 4

    clicked_reply = running_bridge.client.act(interaction=6, control_id="puzzle/ribbon")
    assert clicked_reply.get("ok") is True, clicked_reply
    assert clicked_reply["operation"] == "click"
    assert calls == ["clicked"]

    dropped_reply = running_bridge.client.act(
        interaction=6, control_id="puzzle/ribbon", drop="puzzle/slot"
    )
    assert dropped_reply.get("ok") is True, dropped_reply
    assert dropped_reply["operation"] == "drop"
    assert dropped_reply["drop"] == "puzzle/slot"
    assert calls == ["clicked", ("dragged", "slot", True), ("dropped", "slot")]

    released = running_bridge.client.act(interaction=6, control_id="puzzle/ribbon", drop="")
    assert released.get("ok") is True, released
    assert released["drop"] is None
    assert calls[-1] == ("dragged", None, True)
    missing = running_bridge.client.act(interaction=6, control_id="puzzle/ribbon", drop="puzzle/missing")
    assert missing.get("ok") is False and missing.get("error") == "missing", missing

    # The play tool's single input is read by the control's type.
    assert running_bridge.client.act(interaction=6, control_id="puzzle/volume", input_value=3)["ok"]
    assert volume.value == 3
    assert running_bridge.client.act(interaction=6, control_id="puzzle/page", input_value={"x": 7})["ok"]
    assert horizontal.value == 7 and vertical.value == 4
    # An axis a viewport does not have is refused before any axis moves.
    unknown_axis = running_bridge.client.act(interaction=6, control_id="puzzle/page", input_value={"x": 9, "z": 9})
    assert unknown_axis.get("ok") is False and unknown_axis.get("error") == "unsupported_input", unknown_axis
    assert horizontal.value == 7 and vertical.value == 4
    dropped_again = running_bridge.client.act(interaction=6, control_id="puzzle/ribbon", input_value="puzzle/slot")
    assert dropped_again["ok"] and dropped_again["drop"] == "puzzle/slot"
    wrong = running_bridge.client.act(interaction=6, control_id="puzzle/volume", input_value="loud")
    assert wrong.get("ok") is False and wrong.get("error") == "unsupported_input", wrong
    assert volume.value == 3
    # A control that takes no input refuses one rather than ignoring it.
    takes_none = running_bridge.client.act(interaction=6, control_id="puzzle/slot", input_value=1)
    assert takes_none.get("ok") is False and takes_none.get("error") == "unsupported_input", takes_none


def test_act_key_is_physical_and_refused_when_the_interaction_changed(running_bridge):
    import sys

    pygame = sys.modules["pygame_sdl2"]
    pygame.K_a = 97
    pygame.K_LEFT = 276
    pygame.K_SPACE = 32
    _arm_stable_interaction(running_bridge, generation=3)

    stale = running_bridge.client.act(interaction=2, key="a")
    assert stale.get("ok") is False and stale.get("error") == "stale", stale
    assert running_bridge.renpy._pygame_events == []

    tap = running_bridge.client.act(interaction=3, key="a")
    assert tap.get("ok") is True, tap
    assert tap["operation"] == "key"
    assert tap["events"] == ["keydown", "keyup"]
    assert tap["hold"] is None
    assert [event.type for event in running_bridge.renpy._pygame_events] == [pygame.KEYDOWN, pygame.KEYUP]
    assert [event.key for event in running_bridge.renpy._pygame_events] == [97, 97]
    # Key-down types the letter, so a bare `key "a"` binding fires.
    assert [event.unicode for event in running_bridge.renpy._pygame_events] == ["a", ""]
    assert running_bridge.renpy._queued_events == []

    running_bridge.renpy._pygame_events.clear()
    held = running_bridge.client.act(interaction=3, key="left", hold=True)
    assert held.get("ok") is True, held
    assert held["hold"] is True
    assert held["events"] == ["keydown"]
    assert running_bridge.renpy._pygame_events[0].key == 276
    assert running_bridge.renpy._pygame_events[0].type == pygame.KEYDOWN
    assert running_bridge.renpy._pygame_events[0].unicode == ""

    running_bridge.renpy._pygame_events.clear()
    released = running_bridge.client.act(interaction=3, key="left", hold=False)
    assert released.get("ok") is True, released
    assert released["events"] == ["keyup"]
    assert running_bridge.renpy._pygame_events[0].type == pygame.KEYUP

    unknown = running_bridge.client.act(interaction=3, key="banana")
    assert unknown.get("ok") is False, unknown
    assert "accepted keys: a-z, up, down, left, right, escape, return, space" in unknown["error"]
    assert running_bridge.renpy._queued_events == []


def test_act_rejects_another_session_and_rebuilt_controls(running_bridge):
    renpy = running_bridge.renpy
    _arm_stable_interaction(running_bridge, generation=5)
    focus = _FakeFocus("Go", 0, 0, 40, 40)
    focus.screen_name = "map"
    renpy.display.focus.focus_list[:] = [focus]
    raw = running_bridge.client.observe()
    assert raw["session_id"] == running_bridge.session_id
    assert isinstance(raw["observation_id"], str)
    wrong_session = running_bridge.client.act(
        interaction=5, control_id="map/button/0", session_id="c" * 32,
        observation_id=raw["observation_id"],
    )
    assert wrong_session["error"] == "stale"
    focus.widget = _FakeWidget("Go")
    rebuilt = running_bridge.client.act(
        interaction=5, control_id="map/button/0", session_id=raw["session_id"],
        observation_id=raw["observation_id"],
    )
    assert rebuilt["error"] == "stale"
    assert renpy._clicks == []


def test_owned_key_can_be_released_after_interaction_and_stability_change(running_bridge):
    import sys

    pygame = sys.modules["pygame_sdl2"]
    pygame.K_LEFT = 276
    bridge = _arm_stable_interaction(running_bridge, generation=3)
    held = running_bridge.client.act(interaction=3, key="left", hold=True,
                                     session_id=running_bridge.session_id)
    assert held["ok"]
    bridge.observe_generation = 4
    running_bridge.renpy.game.context = lambda: types.SimpleNamespace(interacting=False)
    wrong = running_bridge.client.act(interaction=3, key="left", hold=False, session_id="c" * 32)
    assert wrong["error"] == "stale"
    released = running_bridge.client.act(interaction=3, key="left", hold=False,
                                         session_id=running_bridge.session_id)
    assert released["ok"] and released["events"] == ["keyup"]
    assert bridge.held_keys == set()


def test_a_held_key_is_released_by_any_of_its_names(running_bridge):
    """``esc`` and ``escape`` are one physical key: holding one, releasing the other is the owned release."""
    import sys

    pygame = sys.modules["pygame_sdl2"]
    pygame.K_ESCAPE = 27
    bridge = _arm_stable_interaction(running_bridge, generation=3)
    held = running_bridge.client.act(interaction=3, key="esc", hold=True,
                                     session_id=running_bridge.session_id)
    assert held["ok"]
    bridge.observe_generation = 4
    running_bridge.renpy.game.context = lambda: types.SimpleNamespace(interacting=False)
    released = running_bridge.client.act(interaction=3, key="escape", hold=False,
                                         session_id=running_bridge.session_id)
    assert released["ok"] and released["events"] == ["keyup"], released
    assert bridge.held_keys == set()


def test_act_collects_scene_inventory_once_and_skips_readout(running_bridge, monkeypatch):
    _arm_stable_interaction(running_bridge)
    focus = _FakeFocus("Go", 0, 0, 40, 40)
    focus.widget.role = "button"
    running_bridge.renpy.display.focus.focus_list[:] = [focus]
    original = running_bridge.globs["_renforge_scene_inventory"]
    calls = []

    def inventory():
        calls.append(True)
        return original()

    monkeypatch.setitem(running_bridge.globs, "_renforge_scene_inventory", inventory)
    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_readout",
                        lambda *args: pytest.fail("act does not need readout"))
    reply = running_bridge.client.act(interaction=1, control_id="screen/button/0")
    assert reply["ok"], reply
    assert len(calls) == 1


def test_viewport_rejection_does_not_partially_change_an_axis(running_bridge):
    calls = []
    horizontal = types.SimpleNamespace(change=lambda value: calls.append(value), value=0)
    vertical = types.SimpleNamespace(value=0)  # Missing the adapter on the second axis.
    viewport = types.SimpleNamespace(xadjustment=horizontal, yadjustment=vertical)
    adapter = running_bridge.globs["_renforge_act_value"]
    reply = adapter({"x": 20, "y": 30}, types.SimpleNamespace(widget=viewport),
                    {"id": "page", "interaction": 1}, {"role": "viewport"})
    assert reply["error"] == "unsupported"
    assert calls == []
    reply = adapter({"x": 20, "y": float("nan")}, types.SimpleNamespace(widget=viewport),
                    {"id": "page", "interaction": 1}, {"role": "viewport"})
    assert reply["error"] == "value_required"
    assert calls == []


def test_viewport_update_that_ends_the_interaction_says_which_axes_ran(running_bridge, monkeypatch):
    """The x change ends the interaction, so y never runs: the reply must say so."""
    EndInteraction = type("EndInteraction", (Exception,), {})
    monkeypatch.setattr(running_bridge.renpy.display, "core",
                        types.SimpleNamespace(EndInteraction=EndInteraction), raising=False)
    calls = []

    def change_x(value):
        calls.append(("x", value))
        horizontal.value = value
        raise EndInteraction()

    horizontal = types.SimpleNamespace(change=change_x, value=0)
    vertical = types.SimpleNamespace(change=lambda value: calls.append(("y", value)), value=0)
    viewport = types.SimpleNamespace(xadjustment=horizontal, yadjustment=vertical)
    adapter = running_bridge.globs["_renforge_act_value"]
    result = {"ok": True, "id": "page", "interaction": 1}
    with pytest.raises(EndInteraction):
        adapter({"x": 20, "y": 30}, types.SimpleNamespace(widget=viewport), result, {"role": "viewport"})
    assert calls == [("x", 20)]
    assert result["x"] == 20 and "y" not in result
    assert result["interrupted"] is True
    assert result["skipped_axes"] == ["y"]


def test_pending_screen_restart_is_not_an_actionable_observation(running_bridge):
    _arm_stable_interaction(running_bridge)
    running_bridge.renpy.display.interface.restart_interaction = True
    raw = running_bridge.client.observe()
    assert raw["stable"] is False and raw["unstable_reason"] == "not_ready"
    refused = running_bridge.client.act(interaction=1, key="left")
    assert refused["error"] == "unstable"
    assert running_bridge.renpy._pygame_events == []


def test_drag_target_eligibility_and_target_only_callback(running_bridge):
    adapter = running_bridge.globs["_renforge_act_drop"]
    calls = []
    source = types.SimpleNamespace(draggable=True, dragged=None, clicked=None)
    target = types.SimpleNamespace(dropped=lambda drop, joined: calls.append((drop, joined)))
    target.drop_allowable = lambda drop, joined: drop is target and joined == [source]
    source.drag_group = types.SimpleNamespace(children=[source, target])
    running_bridge.renpy.display.behavior.run = lambda action, *args: action(*args)
    focuses = [types.SimpleNamespace(widget=source), types.SimpleNamespace(widget=target)]
    controls = [{"id": "source", "role": "drag", "draggable": True},
                {"id": "target", "role": "drag", "droppable": False}]
    pairs = list(zip(focuses, controls))
    refused = adapter({"drop": "target"}, focuses[0], {"ok": True, "id": "source", "interaction": 1}, pairs)
    assert refused["error"] == "unsupported" and calls == []
    controls[1]["droppable"] = True
    accepted = adapter({"drop": "target"}, focuses[0], {"ok": True, "id": "source", "interaction": 1}, pairs)
    assert accepted["ok"] and calls == [(target, [source])]


def test_drag_joined_names_resolve_to_widgets(running_bridge):
    partner = object()
    source = types.SimpleNamespace(drag_joined=lambda drag: [("partner", 0, 0)],
                                   get_drag_from_name=lambda name: partner)
    assert running_bridge.globs["_renforge_drag_joined"](source) == [partner]


def _drop_scene(running_bridge):
    """A source drag and a droppable target in one drag group, with the drop adapter's inputs."""
    calls = []
    source = types.SimpleNamespace(draggable=True, clicked=None,
                                   dragged=lambda joined, drop: calls.append(("dragged", "source")))
    target = types.SimpleNamespace(dropped=lambda drop, joined: calls.append(("dropped", "target")))
    source.drag_group = types.SimpleNamespace(children=[source, target])
    running_bridge.renpy.display.behavior.run = lambda action, *args: action(*args)
    focuses = [types.SimpleNamespace(widget=source), types.SimpleNamespace(widget=target)]
    controls = [{"id": "source", "role": "drag", "draggable": True},
                {"id": "target", "role": "drag", "droppable": True}]
    return source, target, calls, focuses[0], list(zip(focuses, controls))


def test_drop_refuses_a_target_outside_the_source_drag_group(running_bridge):
    """Ren'Py searches only the source's drag group for a drop; another group's drag is out of reach."""
    adapter = running_bridge.globs["_renforge_act_drop"]
    source, target, calls, focus, pairs = _drop_scene(running_bridge)
    source.drag_group = types.SimpleNamespace(children=[source])
    refused = adapter({"drop": "target"}, focus, {"ok": True, "id": "source", "interaction": 1}, pairs)
    assert refused["error"] == "unsupported" and calls == []
    # A source with no drag group has nowhere to drop.
    source.drag_group = None
    refused = adapter({"drop": "target"}, focus, {"ok": True, "id": "source", "interaction": 1}, pairs)
    assert refused["error"] == "unsupported" and calls == []
    # Dropping on nothing needs no group.
    released = adapter({"drop": ""}, focus, {"ok": True, "id": "source", "interaction": 1}, pairs)
    assert released["ok"] and calls == [("dragged", "source")]


def test_drop_refuses_a_target_that_moves_with_the_source(running_bridge):
    adapter = running_bridge.globs["_renforge_act_drop"]
    source, target, calls, focus, pairs = _drop_scene(running_bridge)
    source.drag_joined = lambda drag: [(source, 0, 0), (target, 40, 0)]
    source.get_drag_from_name = lambda name: name
    refused = adapter({"drop": "target"}, focus, {"ok": True, "id": "source", "interaction": 1}, pairs)
    assert refused["error"] == "unsupported" and calls == []


def test_drop_runs_the_first_joined_drags_callback(running_bridge):
    """A handle joined behind another drag runs that drag's ``dragged``, as Ren'Py does."""
    adapter = running_bridge.globs["_renforge_act_drop"]
    source, target, calls, focus, pairs = _drop_scene(running_bridge)
    lead = types.SimpleNamespace(dragged=lambda joined, drop: calls.append(("dragged", "lead")) or None)
    source.drag_group.children.append(lead)
    source.drag_joined = lambda drag: [(lead, 0, 0), (source, 0, 40)]
    source.get_drag_from_name = lambda name: name
    accepted = adapter({"drop": "target"}, focus, {"ok": True, "id": "source", "interaction": 1}, pairs)
    assert accepted["ok"] and calls == [("dragged", "lead"), ("dropped", "target")]
    # A lead without a callback refuses rather than running the handle's.
    calls.clear()
    lead.dragged = None
    target.dropped = None
    refused = adapter({"drop": ""}, focus, {"ok": True, "id": "source", "interaction": 1}, pairs)
    assert refused["error"] == "unsupported" and calls == []


@pytest.mark.parametrize("draggable", [False, True])
def test_a_drag_click_passes_the_drag_to_its_callback(running_bridge, monkeypatch, draggable):
    """``clicked(drag)`` gets the Drag on both the click-only and the draggable path."""
    renpy = running_bridge.renpy
    clicks = []

    class Drag:
        drag_name, droppable = "token", False
        dragged, dropped = None, None

        def clicked(self, drag):
            clicks.append(drag)

    token = Drag()
    token.draggable = draggable
    record = {"id": "board/token", "control_id": "board/token", "screen": "board", "text": None,
              "role": "drag", "enabled": True, "clickable": True, "covered": False,
              "operations": ["drop", "click"] if draggable else ["click"],
              "bounds": None, "click_point": None}
    pairs = [(types.SimpleNamespace(widget=token), record)]
    raw = {"ok": True, "interaction": 1, "stable": True, "session_id": running_bridge.session_id,
           "observation_id": "o1", "screens": [{"name": "board", "layer": "screens", "modal": False}],
           "elements": [dict(record, widget_id="token")], "say_dismiss": None}
    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw",
                        lambda *a, **k: (dict(raw), list(pairs)) if k.get("with_pairs") else dict(raw))
    renpy.display.behavior.run = lambda action, *args: action(*args)

    reply = running_bridge.client.act(interaction=1, control_id="board/token", observation_id="o1")

    assert reply.get("ok") is True and reply["operation"] == "click", reply
    assert clicks == [token]


def _engine_run(action, *args):
    """Ren'Py's ``behavior.run``: a list runs each item with the arguments, a callable is called."""
    if isinstance(action, (list, tuple)):
        rv = None
        for item in action:
            result = _engine_run(item, *args)
            if result is not None:
                rv = result
        return rv
    return action(*args)


def _drag_focus(running_bridge, clicked):
    """A focus on a drag whose ``clicked`` is *clicked*, with the engine's ``run`` installed."""
    running_bridge.renpy.display.behavior.run = _engine_run
    token = types.SimpleNamespace(drag_name="token", clicked=clicked)
    return types.SimpleNamespace(widget=token), token


@pytest.mark.parametrize("grabbed", [False, True])
def test_a_drag_click_keeps_the_games_own_type_error_and_runs_once(running_bridge, grabbed):
    """A TypeError raised inside ``clicked(drag)`` is the game's: no retry, no replaced message."""
    calls = []

    def clicked(drag):
        calls.append(drag)
        raise TypeError("the card has no suit")

    focus, token = _drag_focus(running_bridge, clicked)
    with pytest.raises(TypeError, match="the card has no suit"):
        running_bridge.globs["_renforge_click_drag"](focus, grabbed=grabbed)
    assert calls == [token]


def test_a_drag_click_that_takes_either_form_runs_once(running_bridge):
    calls = []

    def clicked(drag=None):
        calls.append(drag)
        raise TypeError("the card has no suit")

    focus, token = _drag_focus(running_bridge, clicked)
    with pytest.raises(TypeError, match="the card has no suit"):
        running_bridge.globs["_renforge_click_drag"](focus)
    assert calls == [token]


def test_a_grabbed_drag_click_runs_an_action_list_once_without_the_drag(running_bridge):
    """The engine calls a draggable drag's ``clicked`` directly; a list is not callable, so it runs with no argument."""
    calls = []

    def note(drag=None):
        calls.append(("note", drag))

    def finish():
        calls.append(("finish", None))

    focus, _token = _drag_focus(running_bridge, [note, finish])
    assert running_bridge.globs["_renforge_click_drag"](focus, grabbed=True) is True
    assert calls == [("note", None), ("finish", None)]


def test_a_drag_click_with_an_unreadable_signature_follows_the_engine(running_bridge):
    """No signature to read: try with the drag, then without it, as Drag.event does."""
    calls = []

    class Opaque:
        __signature__ = "unreadable"

        def __call__(self):
            calls.append("ran")

    focus, _token = _drag_focus(running_bridge, Opaque())
    assert running_bridge.globs["_renforge_click_drag"](focus) is True
    assert calls == ["ran"]


@pytest.mark.parametrize("phase,stop", [("ended", "end"), ("main_menu", "main_menu")])
def test_native_skip_stops_at_lifecycle_boundaries(running_bridge, monkeypatch, phase, stop):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    # Reaching an ending or the main menu starts a new interaction.
    renpy.config.start_interact_callbacks[0]()
    raw["interaction"] = bridge.observe_generation
    raw["lifecycle"] = {"phase": phase, "ending": {"reason": "script_return"} if phase == "ended" else None}
    # Even a menu that advertises dismiss must never be skipped.
    running_bridge.globs["_renforge_progress_tick"]()
    assert bridge.progression["stop"] == stop
    assert renpy.config.skipping is None
    assert renpy.store._preferences.skip_unseen is False


@pytest.mark.parametrize("kind", ["choice", "input", "custom"])
def test_bounded_native_skip_stops_at_decisions_and_restores_preferences(running_bridge, monkeypatch, kind):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    assert renpy.config.skipping == "slow"
    assert renpy.store._preferences.skip_unseen is True
    assert renpy.store._preferences.skip_after_choices is False
    # Every new interaction freezes skip even before screen inventory settles.
    renpy.config.start_interact_callbacks[0]()
    assert renpy.config.skipping is None
    raw["interaction"] = bridge.observe_generation
    raw["elements"] = [{"screen": kind, "role": "input" if kind == "input" else "button",
                        "enabled": True, "clickable": True, "covered": False}]
    running_bridge.globs["_renforge_progress_tick"]()
    assert bridge.progression["active"] is False
    assert bridge.progression["stop"] == "choose"
    assert renpy.config.skipping is None
    assert renpy.store._preferences.skip_unseen is False
    assert renpy.store._preferences.skip_after_choices is True
    assert renpy._queued_events == []


def test_progression_clicks_through_lines_when_the_game_turns_skipping_off(running_bridge, monkeypatch):
    """A game sets ``_skipping = False`` in battles; a player still clicks each line."""
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    callback = renpy.config.start_interact_callbacks[0]
    callback()
    raw["interaction"] = bridge.observe_generation
    renpy.store._skipping = False
    renpy._queued_events.clear()
    tick = running_bridge.globs["_renforge_progress_tick"]
    tick()
    assert bridge.progression["active"]
    assert renpy.config.skipping is None
    assert renpy._queued_events == ["dismiss"]
    # One click per line, unless the line is still up a moment later.
    tick()
    assert renpy._queued_events == ["dismiss"]
    bridge.progression["clicked"] -= 1
    tick()
    assert renpy._queued_events == ["dismiss", "dismiss"]
    callback()
    raw["interaction"] = bridge.observe_generation
    assert bridge.progression["stop"] == "max_steps"


def test_bounded_native_skip_enforces_budget_without_host_poll(running_bridge, monkeypatch):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    callback = renpy.config.start_interact_callbacks[0]
    callback()
    raw["interaction"] = bridge.observe_generation
    running_bridge.globs["_renforge_progress_tick"]()
    callback()
    assert bridge.progression["steps"] == 2
    assert bridge.progression["stop"] == "max_steps"
    assert not bridge.progression["active"]
    assert renpy.config.skipping is None
    assert not renpy.store._preferences.skip_unseen


def test_bounded_native_skip_lease_restores_state_when_its_deadline_passes(running_bridge, monkeypatch):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    # This test ticks progression by hand; the main-thread pump could end the
    # lease first and leave the restore half done when the tick returns.
    running_bridge.stop_pump()
    bridge.progression["deadline"] = 0
    running_bridge.globs["_renforge_progress_tick"]()
    assert bridge.progression["stop"] == "timeout"
    assert renpy.config.skipping is None
    assert not renpy.store._preferences.skip_unseen
    assert renpy.store._preferences.skip_after_choices


def test_bounded_native_skip_stop_cannot_cancel_another_owner(running_bridge, monkeypatch):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    assert running_bridge.client.progression("stop", "other")["error"] == "stale_operation"
    assert bridge.progression["active"]
    reply = running_bridge.client.progression("stop", "owner", reason="cancelled")
    assert reply["progression"]["stop"] == "cancelled"
    assert renpy.config.skipping is None


def test_act_accepts_physical_tab(running_bridge, monkeypatch):
    import sys
    pygame = sys.modules["pygame_sdl2"]
    pygame.K_TAB = 9
    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_stability", lambda: (True, None))
    snapshot = running_bridge.client.observe()
    result = running_bridge.client.act(interaction=snapshot["interaction"], key="tab")
    assert result["ok"], result
    assert result["key"] == "tab"
    assert result["events"] == ["keydown", "keyup"]


def test_bounded_skip_restores_presentation_preferences(running_bridge, monkeypatch):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    running_bridge.client.progression("stop", "owner")
    prefs = renpy.store._preferences
    prefs.transitions = 2
    prefs.text_cps = 40
    reply = running_bridge.client.progression("start", "presentation", interaction=raw["interaction"],
        max_steps=2, timeout=10)
    assert reply["ok"], reply
    assert prefs.transitions == 0 and prefs.text_cps == 0
    running_bridge.client.progression("stop", "presentation")
    assert prefs.transitions == 2 and prefs.text_cps == 40


def test_bounded_skip_restores_preferences_on_engine_quit(running_bridge, monkeypatch):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    for callback in renpy.config.quit_callbacks:
        callback()
    assert bridge.progression["stop"] == "cancelled"
    assert renpy.config.skipping is None
    assert not renpy.store._preferences.skip_unseen
    assert renpy.store._preferences.skip_after_choices


def test_expired_native_skip_start_never_changes_preferences(running_bridge, monkeypatch):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    running_bridge.client.progression("stop", "owner")
    result = running_bridge.client.progression("start", "late", interaction=raw["interaction"],
        max_steps=2, timeout=10, expires_at=0)
    assert result["error"] == "expired"
    assert not renpy.store._preferences.skip_unseen
    assert renpy.store._preferences.skip_after_choices
    assert renpy.config.skipping is None


class _BridgeClock:
    """A fake clock for the bridge's own ``time`` import; reads that take time move it."""

    def __init__(self):
        import time as real
        self._real = real
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return 5000.0 + self.now

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("observe_cost,expected", [(2.0, "lease"), (6.0, "expired")])
def test_the_lease_deadline_counts_from_before_the_start_observation(running_bridge, monkeypatch,
                                                                    observe_cost, expected):
    """A slow start observation spends the caller's budget; it never extends it past ``expires_at``."""
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    running_bridge.client.progression("stop", "owner")
    clock = _BridgeClock()
    # The injected bridge binds its ``time`` import to a private name.
    monkeypatch.setitem(running_bridge.globs, "_rfb_time", clock)

    def slow_observe(*_args, **_kwargs):
        clock.now += observe_cost
        return dict(raw)

    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw", slow_observe)
    start = clock.now
    result = running_bridge.globs["_renforge_h_progression"]({
        "action": "start", "id": "late", "interaction": raw["interaction"], "max_steps": 2,
        "timeout": 10, "expires_at": clock.time() + 5})
    if expected == "expired":
        assert result["error"] == "expired"
        assert not renpy.store._preferences.skip_unseen
        assert renpy.config.skipping is None
    else:
        assert result["ok"], result
        assert bridge.progression["deadline"] == start + 5


@pytest.mark.parametrize("observe_cost,expected", [(0.03, "lease"), (0.06, "expired")])
def test_a_start_whose_timeout_ran_out_during_its_observation_is_expired(running_bridge, monkeypatch,
                                                                        observe_cost, expected):
    """Without ``expires_at`` too, a start whose own timeout ended while the frame was read changes nothing."""
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    running_bridge.client.progression("stop", "owner")
    # The handler is called directly below; the pump must not tick it meanwhile.
    running_bridge.stop_pump()
    clock = _BridgeClock()
    monkeypatch.setitem(running_bridge.globs, "_rfb_time", clock)

    def slow_observe(*_args, **_kwargs):
        clock.now += observe_cost
        return dict(raw)

    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw", slow_observe)
    start = clock.now
    result = running_bridge.globs["_renforge_h_progression"]({
        "action": "start", "id": "late", "interaction": raw["interaction"], "max_steps": 2, "timeout": 0.05})
    if expected == "expired":
        assert result == {"ok": False, "error": "expired"}
        assert not renpy.store._preferences.skip_unseen
        assert renpy.config.skipping is None
        assert bridge.progression is None or bridge.progression["id"] != "late"
    else:
        assert result["ok"], result
        assert bridge.progression["deadline"] == start + 0.05


def test_custom_input_candidates_keep_eligibility_unknown_and_block_dismiss(running_bridge):
    from renforge.interaction import classify
    renpy = running_bridge.renpy

    class CustomRegion:
        def event(self, ev, x, y, st):
            raise AssertionError('inspection must not invoke custom input')

    class Decoration:
        pass

    class ScreenDisplayable:
        screen_name = ('wander_map', None)
        layer = 'hub_layer'
        modal = False
        hiding = False
        widgets = {}
        scope = {}

    target, decoration = CustomRegion(), Decoration()
    screen = ScreenDisplayable()
    screen.children = [target, decoration]
    _arm_stable_interaction(running_bridge, generation=8)
    renpy.game.context = lambda: types.SimpleNamespace(interacting=True,
        scene_lists=types.SimpleNamespace(layers={'hub_layer': [types.SimpleNamespace(displayable=screen)]}))
    renpy.config.screen_width, renpy.config.screen_height = 800, 600
    renpy.display.focus.focus_list[:] = []
    renpy.display.render = types.SimpleNamespace(screen_render=_completed_render(800, 600, [screen],
        children=[(_completed_render(120, 80, [target]), 240, 180, True, True),
                  (_completed_render(50, 50, [decoration]), 0, 0, True, True)]))
    raw = running_bridge.client.observe(screenshot=False)
    snapshot = classify(raw)
    assert snapshot['controls'] == []
    assert snapshot['omitted']['unclassified'] is True
    assert len(snapshot['input_candidates']) == 1
    candidate = snapshot['input_candidates'][0]
    assert candidate['bounds'] == {'x': 240, 'y': 180, 'width': 120, 'height': 80}
    assert candidate['layer'] == 'hub_layer'
    assert not any(key in candidate for key in ('enabled', 'clickable', 'action'))
    from renforge.interaction import progression_boundary
    assert progression_boundary(snapshot) == 'unsupported'
    assert running_bridge.client.dismiss_if(interaction=8)['ok'] is False


def test_a_choice_the_screen_draws_without_an_action_is_disabled(running_bridge):
    """A choice screen draws a disabled=... item as `textbutton caption action None sensitive False`."""
    from renforge.interaction import classify
    renpy = running_bridge.renpy
    calls = []

    class Action:
        def __init__(self, value):
            self.value = value

        def __call__(self):
            calls.append(self.value)

    class ScreenDisplayable:
        screen_name = ('choice', None)
        layer = 'screens'
        modal = False
        hiding = False
        children = []
        widgets = {}

    locked_action, done = Action("locked"), Action("continue")
    screen = ScreenDisplayable()
    screen.scope = {'items': [_menu_entry('Take the locked path', locked_action),
                              _menu_entry('Continue', done)]}
    locked = _FakeWidget('Take the locked path')
    locked.clicked = None
    button = _FakeWidget('Continue')
    button.clicked = button.action = done
    focuses = [_FakeFocus(None, 0, 0, 200, 40, widget=locked), _FakeFocus(None, 0, 50, 200, 40, widget=button)]
    for focus in focuses:
        focus.screen = screen
    _arm_stable_interaction(running_bridge, generation=12)
    renpy.game.context = lambda: types.SimpleNamespace(interacting=True,
        scene_lists=types.SimpleNamespace(layers={'screens': [types.SimpleNamespace(displayable=screen)]}))
    renpy.display.focus.focus_list[:] = focuses
    renpy.display.behavior.is_sensitive = lambda action: True
    renpy.display.behavior.run = lambda action: action()
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    controls = {control['text']: control for control in snapshot['controls']}
    assert sorted(controls) == ['Continue', 'Take the locked path']
    assert controls['Take the locked path']['enabled'] is False
    assert controls['Continue']['enabled'] is True
    assert controls['Take the locked path']['id'].startswith('choice/item/')
    assert 'Take the locked path' not in [item['text'] for item in snapshot.get('readout', [])]
    refused = running_bridge.client.act(interaction=12, control_id=controls['Take the locked path']['id'])
    assert refused['ok'] is False and calls == []


def test_a_choice_button_that_wraps_its_item_in_a_function_is_the_item(running_bridge):
    """`textbutton "1. " + i.caption action Function(pick_intercept, menu_item=i)`."""
    from renforge.interaction import classify
    renpy = running_bridge.renpy
    calls = []

    class Action:
        def __init__(self, value):
            self.value = value

        def __call__(self):
            calls.append(self.value)

    class Function:
        def __init__(self, callable, *args, **kwargs):
            self.callable, self.args, self.kwargs = callable, args, kwargs

        def __call__(self):
            return self.callable(*self.args, **self.kwargs)

    class ScreenDisplayable:
        screen_name = ('choice', None)
        layer = 'screens'
        modal = False
        hiding = False
        children = []
        widgets = {}

    def intercept(menu_item):
        calls.append("intercepted")
        menu_item.action()

    items = [_menu_entry('Open the hatch.', Action("hatch")),
             _menu_entry('Wait by the door.', Action("door"))]
    screen = ScreenDisplayable()
    screen.scope = {'items': items}
    class Button(_FakeWidget):
        pass

    focuses = []
    for number, item in enumerate(items):
        button = Button('%d. %s' % (number + 1, item.caption))
        button.clicked = button.action = Function(intercept, menu_item=item)
        focus = _FakeFocus(None, 0, 50 * number, 200, 40, widget=button)
        focus.screen = screen
        focuses.append(focus)
    _arm_stable_interaction(running_bridge, generation=14)
    renpy.game.context = lambda: types.SimpleNamespace(interacting=True,
        scene_lists=types.SimpleNamespace(layers={'screens': [types.SimpleNamespace(displayable=screen)]}))
    renpy.display.focus.focus_list[:] = focuses
    renpy.display.behavior.is_sensitive = lambda action: True
    renpy.display.behavior.run = lambda action: action()
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    # One control per item, with its bounds, not a drawn button plus a bound-less item.
    assert [control['text'] for control in snapshot['controls']] == ['Open the hatch.', 'Wait by the door.']
    assert all(control.get('bounds') for control in snapshot['controls'])
    acted = running_bridge.client.act(interaction=14, control_id=snapshot['controls'][1]['id'])
    assert acted['ok'] is True, acted
    assert calls == ["intercepted", "door"]  # the game's own callback ran


def test_a_screen_key_bound_to_a_click_is_a_control(running_bridge):
    """A tutorial screen advances only on `key "mousedown_1"`."""
    from renforge.interaction import classify
    renpy = running_bridge.renpy
    calls = []

    class Keymap:
        def __init__(self, **keymap):
            self.keymap = keymap

    class Advance:
        field = "step"

        def __call__(self):
            calls.append("advanced")

    class ScreenDisplayable:
        screen_name = ('tutorial', None)
        layer = 'screens'
        modal = False
        hiding = False
        widgets = {}

    screen = ScreenDisplayable()
    screen.children = [Keymap(mousedown_1=Advance(), K_ESCAPE=Advance())]
    renpy.display.behavior.Keymap = Keymap
    renpy.display.behavior.is_sensitive = lambda action: True
    renpy.display.behavior.run = lambda action: action()
    _arm_stable_interaction(running_bridge, generation=15)
    renpy.game.context = lambda: types.SimpleNamespace(interacting=True,
        scene_lists=types.SimpleNamespace(layers={'screens': [types.SimpleNamespace(displayable=screen)]}))
    renpy.display.focus.focus_list[:] = []
    snapshot = classify(running_bridge.client.observe(screenshot=False))
    assert snapshot["forward"] == "choose"
    [control] = snapshot["controls"]
    assert control["text"] == "click anywhere (mousedown_1)"
    acted = running_bridge.client.act(interaction=15, control_id=control["id"])
    assert acted["ok"] is True and calls == ["advanced"]


def test_isolated_session_turns_transitions_off_once(running_bridge, monkeypatch):
    renpy = running_bridge.renpy
    renpy.store._preferences = types.SimpleNamespace(transitions=2)
    monkeypatch.setenv("RENFORGE_BRIDGE_TRANSITIONS", "off")

    renpy.config.start_interact_callbacks[0]()
    assert renpy.store._preferences.transitions == 0

    # Applied once: a player (or agent) may turn them back on afterwards.
    renpy.store._preferences.transitions = 2
    renpy.config.start_interact_callbacks[0]()
    assert renpy.store._preferences.transitions == 2


def test_native_skip_checks_a_line_once_unless_its_screens_rebuild(running_bridge, monkeypatch):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    # This test ticks progression by hand; the main-thread pump would tick it too.
    running_bridge.stop_pump()
    calls = []
    real = running_bridge.globs["_renforge_observe_raw"]
    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    assert renpy.config.skipping == "slow"
    running_bridge.globs["_renforge_progress_tick"]()
    assert calls == []
    renpy.display.interface.restart_interaction = True
    try:
        running_bridge.globs["_renforge_progress_tick"]()
    finally:
        renpy.display.interface.restart_interaction = False
    assert calls == [1]


def test_native_skip_does_not_hold_lines_and_restores_skip_delay(running_bridge, monkeypatch):
    running_bridge.renpy.config.skip_delay = 150
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    assert renpy.config.skip_delay == 0
    running_bridge.client.progression("stop", "owner", reason="cancelled")
    assert renpy.config.skip_delay == 150


@pytest.mark.parametrize("reason", ["pause", "transition"])
def test_progression_skips_through_a_pause_without_judging_the_screens_behind_it(
        running_bridge, monkeypatch, reason):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    renpy.config.start_interact_callbacks[0]()  # a new interaction: skip frozen
    raw["interaction"] = bridge.observe_generation
    raw["stable"], raw["unstable_reason"] = False, reason
    # A stale hub is still drawn under the pause; it must not stop progression.
    raw["elements"] = [{"screen": "hub", "role": "button", "enabled": True, "clickable": True,
                        "covered": False, "action": "Jump('harbor')"}]
    running_bridge.globs["_renforge_progress_tick"]()
    assert bridge.progression["active"] is True
    assert renpy.config.skipping == "slow"


def test_progression_hands_back_when_it_comes_round_to_a_line_again(running_bridge, monkeypatch):
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    raw["statement"], raw["label"] = {"file": "game/map.rpy", "line": 12}, "where_to"
    bridge.progression["max_steps"] = 10

    def next_interaction():
        renpy.config.start_interact_callbacks[0]()
        raw["interaction"] = bridge.observe_generation
        running_bridge.globs["_renforge_progress_tick"]()

    # A line paused with {w} shows again from the same run of its say
    # statement (a creature's repeated lines): not a loop.
    next_interaction()
    next_interaction()
    assert bridge.progression["active"] is True
    # The say statement running again with the same words is one.
    bridge.say_id += 1
    next_interaction()
    assert bridge.progression["active"] is False
    assert bridge.progression["stop"] == "loop"


def test_progression_keeps_the_rendered_line_in_its_say_event_marked_plain(running_bridge, monkeypatch):
    """The say event gets the observed, tag-free copy, marked so the host does not strip it again."""
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    raw["statement"], raw["label"] = {"file": "game/script.rpy", "line": 4}, "start"
    raw["dialogue"] = {"who": None, "what": "Press {b} now"}
    bridge.push_event("say", {"what": "Press {{b}} now", "who": None, "say_id": bridge.say_id})
    renpy.config.start_interact_callbacks[0]()
    raw["interaction"] = bridge.observe_generation
    running_bridge.globs["_renforge_progress_tick"]()

    said = [event for event in bridge.events if event["type"] == "say"][-1]
    assert said["what"] == "Press {b} now" and said["plain_text"] is True


def test_a_subroutine_line_called_from_another_place_is_not_a_loop(running_bridge, monkeypatch):
    """Each scene line `call Aside(odi)` says "*Hums*" from one label."""
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    raw["statement"], raw["label"] = {"file": "game/a.rpy", "line": 663}, "Aside"
    raw["dialogue"] = {"who": "Odile", "what": "*Hums*"}
    bridge.progression["max_steps"] = 10
    stack = []
    monkeypatch.setattr(renpy, "game", types.SimpleNamespace(
        context=lambda: types.SimpleNamespace(return_stack=list(stack))), raising=False)

    def call_from(site):
        stack[:] = [site]
        bridge.say_id += 1
        renpy.config.start_interact_callbacks[0]()
        raw["interaction"] = bridge.observe_generation
        running_bridge.globs["_renforge_progress_tick"]()

    call_from("_call_Aside_1")
    call_from("_call_Aside_2")
    assert bridge.progression["active"] is True
    # Called again from the same place: the story went round.
    call_from("_call_Aside_2")
    assert bridge.progression["active"] is False and bridge.progression["stop"] == "loop"


def test_an_action_from_a_recent_observation_stands_while_its_control_is_unchanged(running_bridge):
    import sys

    bridge = sys.modules["_renforge_runtime"].bridge
    fingerprints = running_bridge.globs["_renforge_control_fingerprints"]
    accept = running_bridge.globs["_renforge_accept_unchanged_control"]
    door, go = object(), object()
    pairs = [(types.SimpleNamespace(widget=door, action=go), {"id": "hall/door", "enabled": True})]
    bridge.recent_observations = {"old": ("s1", 3, fingerprints(pairs))}
    raw = {"observation_id": "new", "session_id": "s1", "interaction": 3}

    # Only something else changed (a notification closed): the action stands.
    assert accept({"id": "hall/door", "observation_id": "old"}, raw, pairs)["observation_id"] == "new"
    # The control itself changed, or the interaction moved on: still stale.
    changed = [(types.SimpleNamespace(widget=door, action=object()), {"id": "hall/door", "enabled": True})]
    assert accept({"id": "hall/door", "observation_id": "old"}, raw, changed)["observation_id"] == "old"
    later = dict(raw, interaction=4)
    assert accept({"id": "hall/door", "observation_id": "old"}, later, pairs)["observation_id"] == "old"
    assert accept({"id": "hall/door", "observation_id": "unknown"}, raw, pairs)["observation_id"] == "unknown"


def test_a_recent_drop_stands_only_while_its_destination_is_unchanged(running_bridge):
    """A drop names two controls; a new drag behind the destination id keeps the token stale."""
    import sys

    bridge = sys.modules["_renforge_runtime"].bridge
    fingerprints = running_bridge.globs["_renforge_control_fingerprints"]
    accept = running_bridge.globs["_renforge_accept_unchanged_control"]
    gem, socket, other = object(), object(), object()
    gem_record = {"id": "vault/gem", "enabled": True, "operations": ["drop"]}
    before = [(types.SimpleNamespace(widget=gem), gem_record),
              (types.SimpleNamespace(widget=socket), {"id": "vault/socket", "enabled": True})]
    bridge.recent_observations = {"old": ("s1", 3, fingerprints(before))}
    raw = {"observation_id": "new", "session_id": "s1", "interaction": 3}

    assert accept({"id": "vault/gem", "drop": "vault/socket", "observation_id": "old"},
                  raw, before)["observation_id"] == "new"
    swapped = [before[0], (types.SimpleNamespace(widget=other), {"id": "vault/socket", "enabled": True})]
    for request in ({"drop": "vault/socket"}, {"input": "vault/socket"}):
        stale = accept(dict(request, id="vault/gem", observation_id="old"), raw, swapped)
        assert stale["observation_id"] == "old", request
    # A destination the old observation never listed is not proof either.
    assert accept({"id": "vault/gem", "drop": "vault/new", "observation_id": "old"},
                  raw, swapped)["observation_id"] == "old"
    # Dropping on nothing names no second control.
    assert accept({"id": "vault/gem", "drop": "", "observation_id": "old"},
                  raw, swapped)["observation_id"] == "new"


def test_a_menu_entry_keeps_its_fingerprint_when_its_button_list_is_rebuilt(running_bridge):
    """A choice button's ``action [SetVariable(...), item.action]`` is a new list on every evaluation."""
    fingerprints = running_bridge.globs["_renforge_control_fingerprints"]
    button, item_action = object(), object()

    def entry():
        focus = types.SimpleNamespace(widget=button, menu_action=[object(), item_action],
                                      menu_item_action=item_action)
        return [(focus, {"id": "choice/0", "enabled": True})]

    assert fingerprints(entry()) == fingerprints(entry())


def _pausing_line(running_bridge, monkeypatch):
    """Serve a say line whose frame is unstable only because a pause is pending."""
    bridge = __import__("sys").modules["_renforge_runtime"].bridge
    raw = {"ok": True, "interaction": bridge.observe_generation, "stable": False,
           "unstable_reason": "pause", "session_id": bridge.session_id, "observation_id": "frame",
           "screens": [], "elements": [], "say_dismiss": "dismiss",
           "dialogue": {"who": None, "what": "Wait for it."}}
    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw", lambda *a, **k: dict(raw))
    running_bridge.renpy._queued_events[:] = []
    return raw


def test_dismiss_if_clicks_a_pending_pause_only_when_asked(running_bridge, monkeypatch):
    """A `{w=1.0}{nw}` line can stay a pause; the nudge's opt-in clicks it once."""
    raw = _pausing_line(running_bridge, monkeypatch)
    client = running_bridge.client

    refused = client.dismiss_if(interaction=raw["interaction"])
    assert refused == {"ok": False, "error": "unstable", "interaction": raw["interaction"]}
    assert running_bridge.renpy._queued_events == []

    # Only a literal ``true`` opts in, as with ``past_optional_controls``.
    truthy = client.request("dismiss_if", {"interaction": raw["interaction"], "allow_pause": "yes"})
    assert truthy.get("ok") is False and truthy.get("error") == "unstable", truthy
    assert running_bridge.renpy._queued_events == []

    posted = client.dismiss_if(interaction=raw["interaction"], allow_pause=True)
    assert posted.get("ok") is True, posted
    assert running_bridge.renpy._queued_events == ["dismiss"]


def _skip_events(running_bridge):
    return [(event["type"], event.get("reason")) for event in running_bridge.client.poll_events()["events"]
            if event["type"].startswith("skip.")]


def test_a_progression_does_not_report_its_own_skipping_as_skip_events(running_bridge, monkeypatch):
    bridge, renpy, _raw = _native_skip_setup(running_bridge, monkeypatch)
    assert renpy.config.skipping == "slow"
    time.sleep(0.1)  # the bridge's drains run with the progression's skip on

    stopped = running_bridge.client.progression("stop", "owner", reason="cancelled")
    time.sleep(0.1)

    assert stopped["progression"]["stop"] == "cancelled" and renpy.config.skipping is None
    assert _skip_events(running_bridge) == []
    # Skipping the player turns on afterwards is reported again.
    renpy.config.skipping = "fast"
    time.sleep(0.1)
    assert _skip_events(running_bridge) == [("skip.started", None)]


class _JumpOut(Exception):
    pass


def _act_board(running_bridge):
    """A bar and a drag on one screen; each one's callback jumps out."""
    renpy = running_bridge.renpy

    class Adjustment:
        value, range, step, page = 2, 10, 1, 10

        def change(self, value):
            raise _JumpOut()

    class Bar:
        def __init__(self):
            self.adjustment = Adjustment()
            self.mcp_id = "volume"

    class Drag:
        drag_name, draggable, droppable = "token", True, True
        clicked, dropped = None, None
        x, y, w, h = 0, 0, 40, 40
        child = types.SimpleNamespace(filename="images/token.png")

        def dragged(self, joined, drop):
            raise _JumpOut()

    class ScreenDisplayable:
        screen_name, layer, modal, hiding = ("board", None), "screens", False, False

    token = Drag()
    screen = ScreenDisplayable()
    screen.widgets, screen.children, screen.child = {}, [token], token
    _arm_stable_interaction(running_bridge, generation=8)
    renpy.game.context = lambda: types.SimpleNamespace(interacting=True, scene_lists=types.SimpleNamespace(
        layers={"screens": [types.SimpleNamespace(displayable=screen)]}))
    renpy.game.JumpOutException = _JumpOut
    focus = _FakeFocus("", 200, 200, 80, 16, widget=Bar())
    focus.screen_name = "board"
    renpy.display.focus.focus_list[:] = [focus]
    renpy.display.behavior.run = lambda action, *args: action(*args)


@pytest.mark.parametrize("request_, expected", [
    ({"id": "board/volume", "value": 4}, {"operation": "value", "id": "board/volume", "screen": "board"}),
    ({"id": "board/token", "drop": ""}, {"operation": "drop", "id": "board/token", "screen": "board"}),
])
def test_act_value_and_drop_keep_their_reply_when_the_action_jumps(running_bridge, request_, expected):
    _act_board(running_bridge)
    with pytest.raises(_JumpOut) as raised:
        running_bridge.globs["_renforge_h_act"](dict(request_, interaction=8))

    result = getattr(raised.value, "renforge_result", None)
    assert result is not None and result["ok"] is True and result["via"] == "action"
    assert {key: result[key] for key in expected} == expected
    assert result["interaction"] == 8


# --- the configured control directory ----------------------------------------


def test_act_refuses_a_control_with_no_action_and_no_point(running_bridge, monkeypatch):
    """Act never reaches the pointer path without a point: refused by name, nothing clicked."""
    renpy = running_bridge.renpy
    record = {"id": "story/hidden", "control_id": "story/hidden", "screen": "story", "text": "Hidden",
              "role": "button", "enabled": True, "clickable": True, "covered": False, "semantic": False,
              "operations": ["click"], "bounds": None, "click_point": None}
    pairs = [(types.SimpleNamespace(widget=_FakeWidget("Hidden")), record)]
    raw = {"ok": True, "interaction": 1, "stable": True, "session_id": running_bridge.session_id,
           "observation_id": "o1", "screens": [{"name": "story", "layer": "screens", "modal": False}],
           "elements": [dict(record, widget_id="hidden")], "say_dismiss": None}
    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw",
                        lambda *a, **k: (dict(raw), list(pairs)) if k.get("with_pairs") else dict(raw))

    reply = running_bridge.client.act(interaction=1, control_id="story/hidden", observation_id="o1")
    assert reply == {"ok": False, "error": "no_pointer_target", "interaction": 1, "id": "story/hidden"}
    assert renpy._clicks == []


@pytest.mark.parametrize(("change", "options", "error"), [
    (None, {"action": "begin"}, "invalid_operation"),
    (None, {"action": "start", "id": ""}, "invalid_operation"),
    (None, {"max_steps": 0}, "invalid_budget"),
    (None, {"max_steps": True}, "invalid_budget"),
    (None, {"timeout": 0.01}, "invalid_budget"),
    (None, {"expires_at": "soon"}, "invalid_budget"),
    ("skipping", {}, "already_skipping"),
    ("no_preferences", {}, "unsupported"),
    ("busy", {}, "progression_busy"),
])
def test_progression_start_refusals_change_nothing(running_bridge, monkeypatch, change, options, error):
    """Every refused start leaves skipping, the skip delay and the preferences as they were."""
    bridge, renpy, raw = _native_skip_setup(running_bridge, monkeypatch)
    if change != "busy":
        running_bridge.client.progression("stop", "owner")
    prefs = renpy.store._preferences
    if change == "skipping":
        renpy.config.skipping = "fast"
    if change == "no_preferences":
        renpy.store._preferences = None
    renpy.config.skip_delay = 150
    payload = {"action": "start", "id": "second", "interaction": raw["interaction"],
               "session_id": bridge.session_id, "observation_id": "initial", "max_steps": 2, "timeout": 10}
    payload.update(options)

    reply = running_bridge.client.request("progression", payload)

    assert reply == {"ok": False, "error": error}
    assert renpy.config.skip_delay == 150
    if change == "busy":
        assert bridge.progression["id"] == "owner" and bridge.progression["active"]
    else:
        assert renpy.config.skipping == ("fast" if change == "skipping" else None)
        assert prefs.skip_unseen is False and prefs.skip_after_choices is True


def _progression_with_restorable_settings(running_bridge, monkeypatch):
    """Start a progression whose skip delay and periodic timer are observable.

    Returns ``(bridge, renpy, prefs, timer_calls)``; ``timer_calls`` records
    each ``pygame.time.set_timer(event, ms)``.
    """
    renpy = running_bridge.renpy
    timer_calls = []
    monkeypatch.setattr(renpy.display, "core", types.SimpleNamespace(PERIODIC=77, PERIODIC_INTERVAL=50),
                        raising=False)
    pygame = running_bridge.globs["pygame"]
    monkeypatch.setattr(pygame, "time", types.SimpleNamespace(
        set_timer=lambda event, ms: timer_calls.append((event, ms))), raising=False)
    renpy.config.skip_delay = 150
    bridge, renpy, _raw = _native_skip_setup(running_bridge, monkeypatch)
    prefs = renpy.store._preferences
    # The operation changed all of them.
    assert renpy.config.skip_delay == 0
    assert prefs.skip_unseen is True and prefs.skip_after_choices is False
    assert timer_calls == [(77, 5)]
    return bridge, renpy, prefs, timer_calls


def _assert_restored(bridge, renpy, prefs, timer_calls, stop):
    """The operation ended with ``stop`` and left nothing of its own behind."""
    assert bridge.progression["active"] is False
    assert bridge.progression["stop"] == stop
    assert renpy.config.skipping is None
    assert renpy.config.skip_delay == 150
    assert prefs.skip_unseen is False and prefs.skip_after_choices is True
    assert timer_calls[-1] == (77, 50)


def test_an_exception_during_progression_restores_the_settings(running_bridge, monkeypatch):
    bridge, renpy, prefs, timer_calls = _progression_with_restorable_settings(running_bridge, monkeypatch)
    renpy.config.exception_handler("boom", "Traceback ... boom", "traceback.txt")
    _assert_restored(bridge, renpy, prefs, timer_calls, "crash")


@pytest.mark.parametrize("action", ["reload_script", "quit"])
def test_reload_or_quit_during_progression_restores_the_settings(running_bridge, monkeypatch, action):
    bridge, renpy, prefs, timer_calls = _progression_with_restorable_settings(running_bridge, monkeypatch)
    reply = running_bridge.client.control(action)
    assert reply.get("ok") is True, reply
    _assert_restored(bridge, renpy, prefs, timer_calls, "cancelled")


def test_reinstalling_the_callbacks_restores_the_settings(running_bridge, monkeypatch):
    """A script reload re-runs the bridge's init: the old operation must end first."""
    bridge, renpy, prefs, timer_calls = _progression_with_restorable_settings(running_bridge, monkeypatch)
    running_bridge.globs["_renforge_install_callbacks"](bridge)
    _assert_restored(bridge, renpy, prefs, timer_calls, "cancelled")


def test_a_stopping_bridge_restores_the_settings(running_bridge, monkeypatch):
    bridge, renpy, prefs, timer_calls = _progression_with_restorable_settings(running_bridge, monkeypatch)
    running_bridge.stop_pump()
    bridge.stop.set()
    running_bridge.globs["renforge_drain_bridge"]()
    _assert_restored(bridge, renpy, prefs, timer_calls, "cancelled")


def test_a_fault_in_the_progression_accounting_ends_it_and_never_reaches_the_game(running_bridge, monkeypatch):
    """The interaction callback counts progression steps; a fault there restores what it changed."""
    bridge, renpy, prefs, timer_calls = _progression_with_restorable_settings(running_bridge, monkeypatch)
    running_bridge.stop_pump()
    bridge.progression["max_steps"] = None  # the step comparison raises TypeError
    before = bridge.observe_generation

    renpy.config.start_interact_callbacks[0]()  # must not raise

    assert bridge.observe_generation == before + 1
    _assert_restored(bridge, renpy, prefs, timer_calls, "error")
    assert bridge.progression["error"].startswith("TypeError")


def test_a_progression_fault_text_is_bounded(running_bridge, monkeypatch):
    """A check that raises with a huge message leaves at most 300 characters in ``error``."""
    bridge, renpy, prefs, timer_calls = _progression_with_restorable_settings(running_bridge, monkeypatch)
    running_bridge.stop_pump()

    def broken(*_args, **_kwargs):
        raise RuntimeError("x" * 5000)

    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw", broken)
    renpy.config.start_interact_callbacks[0]()
    running_bridge.globs["renforge_drain_bridge"]()

    status = running_bridge.globs["_renforge_h_progression"]({"action": "status", "id": "owner"})
    error = status["progression"]["error"]
    assert error.startswith("RuntimeError: xxx") and error.endswith("...") and len(error) <= 300


def test_a_bridge_fault_in_the_progression_tick_never_reaches_the_game(running_bridge, monkeypatch):
    """The tick runs on the engine's periodic callback: a fault ends the operation instead."""
    bridge, renpy, prefs, timer_calls = _progression_with_restorable_settings(running_bridge, monkeypatch)
    running_bridge.stop_pump()

    def broken(*_args, **_kwargs):
        raise RuntimeError("inventory walk failed")

    monkeypatch.setitem(running_bridge.globs, "_renforge_observe_raw", broken)
    renpy.config.start_interact_callbacks[0]()  # the next line: the tick looks again
    running_bridge.globs["renforge_drain_bridge"]()  # must not raise

    _assert_restored(bridge, renpy, prefs, timer_calls, "error")
    status = running_bridge.globs["_renforge_h_progression"]({"action": "status", "id": "owner"})
    assert status["progression"]["stop"] == "error"
    assert status["progression"]["error"] == "RuntimeError: inventory walk failed"


def test_ping_names_the_guards_this_bridge_checks(running_bridge):
    """The host refuses guarded requests to a bridge whose ping does not name them."""
    capabilities = running_bridge.client.ping()["capabilities"]
    assert "select_choice_guards" in capabilities
    assert "click_at_frame_descriptor" in capabilities
