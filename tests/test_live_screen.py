from __future__ import annotations

import sys
import threading
import time
import types

import pytest

from renforge.save_isolation import LaunchIsolation
from renforge.tools import live


def test_save_slot_receipt_uses_the_bridge_savedir(tmp_path):
    savedir = tmp_path / "saves"
    project = tmp_path / "project"
    project.mkdir()

    class FakeClient:
        def save_slot(self, slot, extra_info=""):
            return {
                "ok": True,
                "slot": slot,
                "savedir": str(savedir),
            }

    reply = live._save_slot_with_receipt(str(project), "slot1", "", FakeClient())

    # Outside the project: the receipt is the savedir's absolute POSIX path,
    # and ``savedir`` names the same directory in native form.
    assert reply["files_touched"] == [savedir.resolve().as_posix()]
    assert reply["savedir"] == str(savedir.resolve())


def test_save_slot_relative_savedir_is_reported_without_a_receipt(tmp_path):
    # A relative savedir is relative to the game's working directory, not the
    # project, so the reply keeps it as reported and names no folder.
    project = tmp_path / "project"
    project.mkdir()

    for reported in ("saves", "~/saves"):
        class FakeClient:
            def save_slot(self, slot, extra_info="", reported=reported):
                return {"ok": True, "slot": slot, "savedir": reported}

        reply = live._save_slot_with_receipt(str(project), "slot1", "", FakeClient())

        # A ``~`` path is not expanded on the game's behalf. The save wrote
        # files, so the receipt is omitted rather than empty ("wrote nothing").
        assert reply["savedir"] == reported
        assert "files_touched" not in reply


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_save_slot_savedir_and_receipt_name_where_a_link_leads(tmp_path):
    # Every receipt names where links lead; ``savedir`` in the same reply must
    # name the same directory, not the link the bridge reported.
    real = tmp_path / "real"
    (real / "saves").mkdir(parents=True)
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    project = tmp_path / "project"
    project.mkdir()

    class FakeClient:
        def save_slot(self, slot, extra_info=""):
            return {"ok": True, "slot": slot, "savedir": str(tmp_path / "link" / "saves")}

    reply = live._save_slot_with_receipt(str(project), "slot1", "", FakeClient())

    assert reply["files_touched"] == [(real / "saves").resolve().as_posix()]
    assert reply["savedir"] == str((real / "saves").resolve())


def test_save_slot_savedir_and_receipt_come_from_one_resolution(tmp_path, monkeypatch):
    # The savedir link is resolved once: a link retargeted between two
    # resolutions could make ``savedir`` and the receipt name different folders.
    (tmp_path / "saves").mkdir()
    project = tmp_path / "project"
    project.mkdir()
    calls = []
    real_target = live.receipt_target

    def counting_target(root, path):
        calls.append(path)
        return real_target(root, path)

    monkeypatch.setattr(live, "receipt_target", counting_target)
    monkeypatch.setattr(live, "receipt_path", lambda *_args: pytest.fail("the savedir was resolved a second time"))

    class FakeClient:
        def save_slot(self, slot, extra_info=""):
            return {"ok": True, "slot": slot, "savedir": str(tmp_path / "saves")}

    reply = live._save_slot_with_receipt(str(project), "slot1", "", FakeClient())

    assert calls == [str(tmp_path / "saves")]
    assert reply["files_touched"] == [(tmp_path / "saves").resolve().as_posix()]
    assert reply["savedir"] == str((tmp_path / "saves").resolve())


def test_save_slot_receipt_inside_the_project_is_project_relative(tmp_path):
    class FakeClient:
        def save_slot(self, slot, extra_info=""):
            return {"ok": True, "slot": slot, "savedir": str(tmp_path / "game" / "saves")}

    reply = live._save_slot_with_receipt(str(tmp_path), "slot1", "", FakeClient())

    assert reply["files_touched"] == ["game/saves"]


def test_save_slot_with_no_known_savedir_omits_the_receipt(tmp_path, monkeypatch):
    # The save succeeded, so an empty list ("wrote nothing") would be wrong.
    monkeypatch.setattr(live, "_known_savedir", lambda project_path: None)

    class FakeClient:
        def save_slot(self, slot, extra_info=""):
            return {"ok": True, "slot": slot}

    reply = live._save_slot_with_receipt(str(tmp_path), "slot1", "", FakeClient())

    assert "files_touched" not in reply


def test_save_slot_failure_declares_no_writes(tmp_path):
    class FakeClient:
        def save_slot(self, slot, extra_info=""):
            return {"ok": False, "error": "save failed"}

    reply = live._save_slot_with_receipt(str(tmp_path), "slot1", "", FakeClient())

    assert reply["files_touched"] == []


def test_inspect_screen_forwards_name_to_bridge_client(tmp_path, monkeypatch):
    (tmp_path / "game").mkdir()
    calls = {}

    class FakeClient:
        def inspect_screen(self, name):
            calls["name"] = name
            return {"ok": True, "active": False, "name": name}

    monkeypatch.setattr(live, "_client", lambda _path: FakeClient())

    result = live.inspect_screen(str(tmp_path), "custom")

    assert result == {"ok": True, "active": False, "name": "custom"}
    assert calls == {"name": "custom"}


def _running_session(language: str):
    process = types.SimpleNamespace(returncode=None)
    process.poll = lambda: process.returncode
    session = types.SimpleNamespace(
        editor=True,
        closed=False,
        process=process,
        client=types.SimpleNamespace(
            get_state=lambda: {"current_label": "start", "language": language}
        ),
    )

    def close():
        session.closed = True
        return {"cleaned": {}, "failed": []}

    session.close = close
    return session


def test_start_launch_keeps_the_language_warning_for_a_ready_session(tmp_path, monkeypatch):
    (tmp_path / "game").mkdir()
    session = _running_session("english")
    monkeypatch.setitem(live._SESSIONS, live._key(tmp_path), session)

    first = live.start_launch(
        str(tmp_path),
        lambda _root, _cancel: {
            "ok": True,
            "ready": True,
            "already_running": True,
            "requested_language": "english",
            "active_language": "english",
        },
        language="english",
        wait_timeout=1.0,
    )
    assert first["ready"] is True

    note = (
        "The requested language cannot be applied to the already-running session. "
        "Stop it and launch again to change language."
    )
    second = live.start_launch(
        str(tmp_path),
        lambda _root, _cancel: {
            "ok": True,
            "ready": True,
            "already_running": True,
            "requested_language": "german",
            "active_language": "english",
            "language_applied": False,
            "message": note,
        },
        language="german",
        wait_timeout=1.0,
    )

    assert second["ready"] is True
    assert second["already_running"] is True
    assert second["requested_language"] == "german"
    assert second["active_language"] == "english"
    assert second["language_applied"] is False
    assert second["message"] == note

    session.process.returncode = 0


def test_start_launch_echoes_requested_language(tmp_path):
    (tmp_path / "game").mkdir()

    result = live.start_launch(
        str(tmp_path),
        lambda _project_root, _cancel_event: {
            "ok": True,
            "ready": True,
            "current_label": "main_menu",
        },
        language="japanese",
        wait_timeout=1.0,
    )

    assert result["ok"] is True
    assert result["ready"] is True
    assert result["requested_language"] == "japanese"
    assert result["active_language"] is None


def test_launch_status_reports_requested_language_while_starting(tmp_path):
    (tmp_path / "game").mkdir()
    release = threading.Event()
    started = threading.Event()

    def delayed_launch(_project_root, _cancel_event):
        started.set()
        assert release.wait(2.0)
        return {"ok": True, "ready": True, "current_label": "main_menu"}

    result = live.start_launch(
        str(tmp_path),
        delayed_launch,
        language="japanese",
        wait_timeout=0.0,
    )
    assert started.wait(1.0)
    assert result["status"] == "starting"
    assert result["requested_language"] == "japanese"

    release.set()
    deadline = time.monotonic() + 2.0
    final = result
    while time.monotonic() < deadline:
        final = live.launch_status(str(tmp_path))
        if final.get("ready"):
            break
        time.sleep(0.01)

    assert final["ready"] is True
    assert final["requested_language"] == "japanese"
    assert final["active_language"] is None


def test_start_launch_does_not_claim_a_new_language_for_a_running_task(tmp_path):
    (tmp_path / "game").mkdir()
    release = threading.Event()
    started = threading.Event()

    def delayed_launch(_project_root, _cancel_event):
        started.set()
        assert release.wait(2.0)
        return {"ok": True, "ready": True, "current_label": "main_menu"}

    live.start_launch(
        str(tmp_path),
        delayed_launch,
        language="japanese",
        wait_timeout=0.0,
    )
    assert started.wait(1.0)
    try:
        conflict = live.start_launch(
            str(tmp_path),
            lambda _project_root, _cancel_event: {"ok": True, "ready": True},
            language="german",
            wait_timeout=0.0,
        )

        assert conflict["code"] == "LAUNCH_IN_PROGRESS"
        assert conflict["requested_language"] == "german"
        assert conflict["language_applied"] is False
    finally:
        release.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if live.launch_status(str(tmp_path)).get("ready"):
                break
            time.sleep(0.01)
        live.stop_game(str(tmp_path))


def _fresh_session(state):
    return types.SimpleNamespace(
        editor=True,
        display_mode="native",
        startup_ms=1,
        phases=[],
        environment={},
        temporary_savedir=None,
        headless=False,
        process=types.SimpleNamespace(poll=lambda: None),
        client=types.SimpleNamespace(get_state=lambda: state),
    )


def test_launch_game_echoes_language_from_a_fresh_session(tmp_path, monkeypatch):
    (tmp_path / "game").mkdir()
    calls = {}
    session = _fresh_session({"current_label": "start", "language": "japanese"})
    monkeypatch.setattr(live, "get_or_install_sdk", lambda *_args, **_kwargs: object())

    def fake_launch_with_bridge(_sdk, _project, **kwargs):
        calls.update(kwargs)
        return session

    monkeypatch.setattr(live, "launch_with_bridge", fake_launch_with_bridge)

    result = live.launch_game(str(tmp_path), language="japanese")

    assert calls["language"] == "japanese"
    assert result["requested_language"] == "japanese"
    assert result["active_language"] == "japanese"
    assert result["language_applied"] is True
    assert "warning" in result
    live._SESSIONS.pop(live._key(tmp_path), None)


def test_launch_game_keeps_language_unknown_when_the_bridge_does_not_report_it(tmp_path, monkeypatch):
    (tmp_path / "game").mkdir()
    session = _fresh_session({"current_label": "start"})
    monkeypatch.setattr(live, "get_or_install_sdk", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(live, "launch_with_bridge", lambda *_args, **_kwargs: session)

    result = live.launch_game(str(tmp_path), language="japanese")

    assert result["active_language"] is None
    assert result["language_applied"] is None
    assert "warning" in result
    live._SESSIONS.pop(live._key(tmp_path), None)


def test_launch_game_does_not_warn_when_the_language_is_isolated(tmp_path, monkeypatch):
    (tmp_path / "game").mkdir()
    session = _fresh_session({"current_label": "start", "language": "japanese"})
    monkeypatch.setattr(live, "get_or_install_sdk", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(live, "launch_with_bridge", lambda *_args, **_kwargs: session)

    result = live.launch_game(str(tmp_path), language="japanese", savedir="temporary")

    assert result["language_applied"] is True
    assert "warning" not in result
    live._SESSIONS.pop(live._key(tmp_path), None)


def test_language_warning_follows_the_isolation_default(tmp_path, monkeypatch):
    # RENFORGE_ISOLATION=temporary isolates a launch that omits savedir, so the
    # language change stays in the session and no persistence warning applies.
    monkeypatch.setenv("RENFORGE_ISOLATION", "temporary")
    (tmp_path / "game").mkdir()
    calls = {}
    session = _fresh_session({"current_label": "start", "language": "japanese"})
    monkeypatch.setattr(live, "get_or_install_sdk", lambda *_args, **_kwargs: object())

    def fake_launch_with_bridge(_sdk, _project, **kwargs):
        calls.update(kwargs)
        # Record the modes the launcher was handed, as the real one does.
        session.isolation = LaunchIsolation(
            savedir_mode=kwargs["savedir"],
            home_mode=kwargs["home"],
            persistent_mode=kwargs["persistent"],
            preferences_mode=kwargs["preferences"],
            savedir=None,
            home=None,
            session_root=None,
            cleanup=False,
        )
        return session

    monkeypatch.setattr(live, "launch_with_bridge", fake_launch_with_bridge)

    try:
        result = live.launch_game(str(tmp_path), language="japanese")
    finally:
        live._SESSIONS.pop(live._key(tmp_path), None)

    assert calls["savedir"] == "temporary"
    assert calls["language"] == "japanese"
    assert result["language_applied"] is True
    assert "warning" not in result
    assert result["isolation"]["exposes_user_saves"] is False


def test_isolation_mismatch_reports_language_not_applied(tmp_path, monkeypatch):
    monkeypatch.delenv("RENFORGE_ISOLATION", raising=False)
    (tmp_path / "game").mkdir()
    session = _running_session("japanese")
    session.isolation = LaunchIsolation(
        savedir_mode="existing",
        home_mode="existing",
        persistent_mode="existing",
        preferences_mode="existing",
        savedir=None,
        home=None,
        session_root=None,
        cleanup=False,
    )
    monkeypatch.setitem(live._SESSIONS, live._key(tmp_path), session)

    result = live.launch_game(str(tmp_path), savedir="temporary", language="japanese")

    assert result["code"] == "SESSION_ISOLATION_MISMATCH"
    assert result["requested_language"] == "japanese"
    # Even though the running game already shows that language, the refused
    # launch applied nothing.
    assert result["language_applied"] is False
    assert session.closed is False


def test_language_persistence_warning_treats_savedir_sentinels_as_the_default():
    assert live.language_persistence_warning("japanese", "existing") is not None
    assert live.language_persistence_warning("japanese", "default") is not None
    assert live.language_persistence_warning("japanese", "temporary") is None
    assert live.language_persistence_warning("japanese", "/tmp/saves") is None


def test_launch_game_reports_language_cannot_change_a_running_session(tmp_path, monkeypatch):
    (tmp_path / "game").mkdir()
    session = types.SimpleNamespace(
        editor=True,
        process=types.SimpleNamespace(poll=lambda: None),
        client=types.SimpleNamespace(
            get_state=lambda: {"current_label": "start", "language": "english"}
        ),
    )
    monkeypatch.setitem(live._SESSIONS, live._key(tmp_path), session)

    result = live.launch_game(str(tmp_path), language="japanese")

    assert result["already_running"] is True
    assert result["requested_language"] == "japanese"
    assert result["active_language"] == "english"
    assert result["language_applied"] is False
    assert "cannot be applied" in result["message"]


def test_launch_game_reports_an_already_active_language_as_applied(tmp_path, monkeypatch):
    (tmp_path / "game").mkdir()
    session = _running_session("english")
    monkeypatch.setitem(live._SESSIONS, live._key(tmp_path), session)

    result = live.launch_game(str(tmp_path), language="english")

    assert result["already_running"] is True
    assert result["requested_language"] == "english"
    assert result["active_language"] == "english"
    assert result["language_applied"] is True
    assert result["already_active"] is True
    assert "message" not in result


def test_launch_game_reports_language_on_external_session_mode_mismatch(tmp_path, monkeypatch):
    (tmp_path / "game").mkdir()
    monkeypatch.setattr(
        live,
        "_client",
        lambda _path: types.SimpleNamespace(
            get_state=lambda: {"current_label": "start", "language": "english"}
        ),
    )

    result = live.launch_game(str(tmp_path), language="english")

    assert result["code"] == "SESSION_MODE_MISMATCH"
    assert result["requested_language"] == "english"
    assert result["active_language"] == "english"
    assert result["language_applied"] is False
    assert "already_active" not in result


def test_launch_game_reports_language_cannot_apply_when_project_is_locked(tmp_path, monkeypatch):
    (tmp_path / "game").mkdir()
    monkeypatch.setattr(live, "_SESSIONS", {})
    monkeypatch.setattr(
        live,
        "_client",
        lambda _path: types.SimpleNamespace(
            get_state=lambda: {"current_label": "start", "language": "english"}
        ),
    )

    result = live.launch_game(str(tmp_path), warp="game/script.rpy:1", language="english")

    assert result["code"] == "BRIDGE_PROJECT_LOCKED"
    assert result["requested_language"] == "english"
    assert result["active_language"] == "english"
    assert result["language_applied"] is False
    assert "already_active" not in result
    assert "was not applied" in result["message"]


def test_failed_launch_status_never_reports_a_language_as_applied(tmp_path):
    task = live._LaunchTask(tmp_path, requested_language="english")
    task.lifecycle = "failed"
    task.done_event.set()
    task.result = {"ok": False, "code": "LAUNCH_FAILED", "language_applied": True}

    result = live._launch_task_status(task)

    assert result["language_applied"] is False


def test_ready_launch_status_keeps_an_unreported_language_unknown(tmp_path):
    task = live._LaunchTask(tmp_path, requested_language="english")
    task.lifecycle = "ready"
    task.done_event.set()
    task.session = types.SimpleNamespace(
        editor=True,
        process=types.SimpleNamespace(poll=lambda: None),
        client=types.SimpleNamespace(get_state=lambda: {"current_label": "start"}),
    )
    task.result = {"ok": True, "ready": True, "current_label": "start"}

    result = live._launch_task_status(task)

    assert result["language_applied"] is None


def test_ready_launch_status_drops_the_mismatch_message_once_the_language_matches(tmp_path):
    task = live._LaunchTask(tmp_path, requested_language="french")
    task.lifecycle = "ready"
    task.done_event.set()
    task.session = types.SimpleNamespace(
        editor=True,
        process=types.SimpleNamespace(poll=lambda: None),
        client=types.SimpleNamespace(get_state=lambda: {"current_label": "start", "language": "french"}),
    )
    task.result = {
        "ok": True, "ready": True, "already_running": True, "language_applied": False,
        "message": "The requested language cannot be applied to the already-running session.",
        "warning": "kept",
    }

    result = live._launch_task_status(task)

    assert result["language_applied"] is True
    assert "message" not in result
    assert result["warning"] == "kept"
