import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from renforge.ui import activity as activity_module
from renforge.ui import graph
from renforge.ui import poller
from renforge.runtime_paths import activity_log_path, autopilot_progress_path
from renforge.tools import live as live_module

try:
    from starlette.testclient import TestClient
except ModuleNotFoundError as exc:  # optional dependency
    if exc.name != "starlette" and not str(exc.name).startswith("starlette."):
        raise
    TestClient = None


if TestClient is not None:
    from renforge.ui.server import create_ui_app


def _project_root(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    game = project / "game"
    game.mkdir(parents=True)
    (game / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    return project


def _project_at(path: Path) -> Path:
    game = path / "game"
    game.mkdir(parents=True)
    (game / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    return path


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_root_route_returns_stable_error_when_static_assets_are_missing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    missing_static_dir = tmp_path / "ui-static-missing"
    assert not missing_static_dir.exists()

    monkeypatch.setattr(server, "_static_dir", lambda: missing_static_dir)

    app = server.create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.get("/")

    assert response.status_code == 503
    assert response.json() == {
        "ok": False,
        "error_code": "ui_assets_missing",
        "details": {
            "hint": "cd ui && npm ci && npm run build or install a RenForge wheel",
            "path": str(missing_static_dir),
        },
        "error": "UI assets are not built yet",
    }


def test_resolve_game_file_path_rejects_traversal(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    result = graph.resolve_game_file_path(project, "../outside.rpy")
    assert result["ok"] is False
    assert "game/" in str(result["error"])


def test_resolve_game_file_path_reads_game_file(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    result = graph.resolve_game_file_path(project, "game/script.rpy")
    assert result["ok"] is True
    assert result["path"] == "game/script.rpy"
    assert result["text"].startswith("label start:")


def test_resolve_game_file_path_respects_size_limit(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    huge = project / "game" / "huge.rpy"
    huge.write_text("x" * 250_000, encoding="utf-8")
    result = graph.resolve_game_file_path(project, "huge.rpy", max_bytes=200_000)
    assert result["ok"] is False
    assert "too large" in str(result["error"])


def test_resolve_warp_target_prefers_file_spec() -> None:
    result = graph.resolve_warp_target("/tmp", "script.rpy:123")
    assert result["ok"] is True
    assert result["target"] == "script.rpy:123"


def test_resolve_warp_target_uses_project_label(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    result = graph.resolve_warp_target(str(project), "start")
    assert result["ok"] is True
    assert result["target"] == "game/script.rpy:1"


def test_resolve_warp_target_supports_unique_local_label(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    (project / "game" / "script.rpy").write_text(
        "label chapter:\n    return\nlabel .detail:\n    return\n",
        encoding="utf-8",
    )

    result = graph.resolve_warp_target(str(project), ".detail")

    assert result == {"ok": True, "target": "game/script.rpy:3"}


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_ui_translation_stats_requires_language(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.get("/api/translation-stats?token=token")
    assert response.status_code == 400
    assert response.json()["error"] == "language is required"


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
@pytest.mark.parametrize("route", ["/api/translation-strings", "/api/translation-stats"])
def test_translation_routes_reject_a_language_that_is_not_a_name(tmp_path: Path, monkeypatch, route: str) -> None:
    import renforge.ui.server as server
    from renforge.translation import invalid_language

    monkeypatch.setattr(
        server.project_ops, "translation_stats", lambda *_a, **_k: pytest.fail("Ren'Py must not run")
    )
    client = TestClient(create_ui_app(_project_root(tmp_path), ui_token="token"))
    response = client.get(route, params={"token": "token", "language": "../.."})
    assert response.status_code == 400
    assert response.json()["error_code"] == "translation_language_invalid"
    # The same wording as the MCP tools' LANGUAGE_INVALID.
    assert response.json()["error"] == invalid_language("../..")["error"]


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_file_is_restricted_to_game_directory(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.get("/api/file?path=../outside.rpy&token=token")
    assert response.status_code == 400
    data = response.json()
    assert data["ok"] is False
    assert "inside game" in str(data["error"]).lower()


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_files_lists_game_scripts_recursively(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    game = project / "game"
    (game / "tl" / "french").mkdir(parents=True)
    (game / "tl" / "french" / "script.rpy").write_text("# tl\n", encoding="utf-8")
    (game / "notes.txt").write_text("not a script\n", encoding="utf-8")
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.get("/api/files?token=token")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["files"] == ["game/script.rpy", "game/tl/french/script.rpy"]


def test_api_screenshot_handles_missing_bridge_as_json_error(tmp_path: Path, monkeypatch) -> None:
    if TestClient is None:
        pytest.skip("starlette not installed")

    import renforge.ui.server as server

    def fail(*_args, **_kwargs):
        raise RuntimeError("bridge unavailable")

    project = _project_root(tmp_path)
    monkeypatch.setattr(server.live, "screenshot_png", fail)
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.post(
        "/api/screenshot?token=token",
        json={"width": 32, "height": 32},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload == {
        "ok": False,
        "error_code": "screenshot_failed",
        "details": {},
        "error": "screenshot failed",
    }
    assert "RuntimeError" not in response.text
    assert "bridge unavailable" not in response.text


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_debug_events_polls_bridge_events(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    calls = {}

    def fake_poll_events(project_path: str, since: int = 0):
        calls["project_path"] = project_path
        calls["since"] = since
        return {
            "ok": True,
            "cursor": 12,
            "events": [{"seq": 12, "type": "label", "label": "start"}],
        }

    monkeypatch.setattr(server.live, "poll_events", fake_poll_events)
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.get("/api/debug/events?token=token&since=5")

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "cursor": 12,
        "events": [{"seq": 12, "type": "label", "label": "start"}],
    }
    assert calls == {"project_path": str(project), "since": 5}


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_live_control_dispatches_runtime_action(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    calls = {}

    def fake_control(project_path: str, action: str):
        calls["project_path"] = project_path
        calls["action"] = action
        return {"ok": True, "action": action, "event": "toggle_skip"}

    monkeypatch.setattr(server.live, "control", fake_control)
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.post(
        "/api/live/control?token=token",
        json={"action": "toggle_skip"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "action": "toggle_skip", "event": "toggle_skip"}
    assert calls == {"project_path": str(project), "action": "toggle_skip"}


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_live_launch_honors_editor_false(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    calls = {}

    def fake_launch(project_path: str, **kwargs):
        calls.update(project_path=project_path, **{k: kwargs.get(k) for k in ("version", "warp", "editor")})
        return {
            "ok": True,
            "ready": True,
            "already_running": False,
            "current_label": "start",
            "editor": kwargs.get("editor"),
        }

    monkeypatch.setattr(server.live, "launch_game", fake_launch)
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.post(
        "/api/live/launch?token=token",
        json={"version": "stable", "editor": False},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body.get("status") in ("ready", "starting")
    assert body.get("editor") is False
    assert calls["project_path"] == str(project)
    assert calls.get("editor") is False


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_live_launch_defaults_editor_true(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    calls = {}

    def fake_launch(project_path: str, **kwargs):
        calls.update(
            project_path=project_path,
            **{k: kwargs.get(k) for k in ("version", "warp", "editor", "language")},
        )
        return {
            "ok": True,
            "ready": True,
            "already_running": False,
            "current_label": "start",
            "editor": True,
        }

    monkeypatch.setattr(server.live, "launch_game", fake_launch)
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.post(
        "/api/live/launch?token=token",
        json={"version": "stable", "language": " japanese "},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body.get("status") in ("ready", "starting")
    # Dashboard-owned launch always requests editor mode.
    assert body.get("editor") is True
    assert calls["project_path"] == str(project)
    assert calls.get("editor") is True
    assert calls.get("language") == "japanese"


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_live_launch_rejects_non_boolean_editor(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    monkeypatch.setattr(
        server.live,
        "launch_game",
        lambda *_args, **_kwargs: pytest.fail("launch_game should not run for invalid editor mode"),
    )
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.post(
        "/api/live/launch?token=token",
        json={"version": "stable", "editor": "yes"},
    )

    assert response.status_code == 400
    assert response.json() == {
        "ok": False,
        "error_code": "launch_editor_invalid",
        "details": {"editor": "yes"},
        "error": "editor must be a boolean",
    }


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_live_launch_rejects_invalid_language(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    monkeypatch.setattr(
        server.live,
        "launch_game",
        lambda *_args, **_kwargs: pytest.fail("launch_game should not run for an invalid language"),
    )
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.post(
        "/api/live/launch?token=token",
        json={"version": "stable", "language": "ja/panese"},
    )

    assert response.status_code == 400
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error_code"] == "launch_language_invalid"
    assert payload["details"] == {"language": "ja/panese"}


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_live_stop_dispatches_runtime_stop(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    calls = {}

    def fake_stop(project_path: str):
        calls["project_path"] = project_path
        return {"ok": True, "was_running": True}

    monkeypatch.setattr(server.live, "stop_game", fake_stop)
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)
    response = client.post("/api/live/stop?token=token", json={})

    assert response.status_code == 200
    assert response.json() == {"ok": True, "was_running": True}
    assert calls == {"project_path": str(project)}


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_live_saves_import_runs_in_the_dashboard_process(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    calls = {}

    def fake_saves(*args, **kwargs):
        calls.update(args=args, kwargs=kwargs)
        return {"ok": True, "imported": ["1-1"]}

    monkeypatch.setattr(server.live, "saves", fake_saves)
    client = TestClient(create_ui_app(project, ui_token="token"))
    response = client.post("/api/live/saves/import?token=token", json={"slots": ["1-1"]})

    assert response.status_code == 200
    assert response.json() == {"ok": True, "imported": ["1-1"]}
    assert calls == {
        "args": (str(project), "import"),
        "kwargs": {"slot": None, "slots": ["1-1"], "pattern": None},
    }


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_live_saves_import_rejects_a_malformed_selection(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    listed = []
    monkeypatch.setattr(server.live, "select_host_slots", lambda *a, **k: listed.append(1), raising=False)
    client = TestClient(create_ui_app(project, ui_token="token"))
    response = client.post("/api/live/saves/import?token=token", json={"slots": "1-1"})

    # The saves shape, with the code the MCP side relays (not a bare 400).
    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "code": "SAVE_IMPORT_INVALID",
        "error": "slots must be a list of slot names",
        "files_touched": [],
    }
    assert listed == []


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_project_browser_opens_current_project_and_lists_project_parent(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    _project_at(tmp_path / "other-project")
    (tmp_path / "notes").mkdir()
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)

    response = client.get("/api/project/browser?token=token")

    assert response.status_code == 200
    payload = response.json()
    assert payload["root_id"] == "current-project"
    assert payload["path"] == ""
    assert payload["project"] is True
    assert {entry["name"] for entry in payload["entries"]} == {"game"}

    parent = client.get("/api/project/browser?token=token&root_id=project-parent")
    assert parent.status_code == 200
    assert {entry["name"] for entry in parent.json()["entries"]} == {"other-project", "project", "notes"}
    assert next(entry for entry in parent.json()["entries"] if entry["name"] == "other-project")["project"] is True

    child = client.get("/api/project/browser?token=token&root_id=project-parent&path=other-project")
    assert child.status_code == 200
    assert child.json()["parent_path"] == ""


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_project_browser_rejects_paths_outside_root(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)

    response = client.get("/api/project/browser?token=token&path=../outside")

    assert response.status_code == 400
    assert response.json()["ok"] is False
    assert "selected root" in response.json()["error"]


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_project_selection_rejects_non_project_directory(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    (tmp_path / "not-a-project").mkdir()
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)

    response = client.post(
        "/api/project?token=token",
        json={"root_id": "project-parent", "path": "not-a-project"},
    )

    assert response.status_code == 422
    assert "missing game/" in response.json()["error"]


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_project_selection_refuses_while_game_is_running(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    _project_at(tmp_path / "other-project")
    monkeypatch.setattr(server.live, "game_state", lambda _path: {"ok": True})
    app = create_ui_app(project, ui_token="token")
    client = TestClient(app)

    response = client.post(
        "/api/project?token=token",
        json={"root_id": "project-parent", "path": "other-project"},
    )

    assert response.status_code == 409
    assert response.json()["error"] == "stop the running game before switching projects"
    assert client.get("/api/project?token=token").json()["project"] == str(project)


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_project_selection_switches_runtime_and_notifies_clients(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    target = _project_at(tmp_path / "other-project")
    broadcasts: list[dict] = []

    async def wait_for_stop(_root, _hub, stop_event):
        await stop_event.wait()

    async def record_broadcast(_self, payload):
        broadcasts.append(payload)

    monkeypatch.setattr(server.live, "game_state", lambda _path: {"ok": False})
    monkeypatch.setattr(server, "poll_bridge", wait_for_stop)
    monkeypatch.setattr(server, "tail_activity", wait_for_stop)
    monkeypatch.setattr(server.WebSocketHub, "broadcast", record_broadcast)
    app = create_ui_app(project, ui_token="token")

    with TestClient(app) as client:
        response = client.post(
            "/api/project?token=token",
            json={"root_id": "project-parent", "path": "other-project"},
        )
        assert response.status_code == 200
        assert response.json()["project"] == str(target)
        assert client.get("/api/project?token=token").json()["project"] == str(target)

    assert broadcasts[0]["kind"] == "project"
    assert broadcasts[0]["type"] == "project-changed"
    assert broadcasts[0]["payload"]["project"] == str(target)


def test_list_choices_filters_out_non_choice_screen_controls(monkeypatch, tmp_path) -> None:
    class FakeClient:
        def get_state(self):
            return {"menu": True}

        def list_choices(self):
            return [
                {"index": 0, "text": "history", "screen": "quick_menu"},
                {"index": 10, "text": "Continue", "screen": "choice"},
                {"index": 11, "text": "Retry", "screen": "choice"},
                {"index": 12, "text": "Auto", "screen": None},
            ]

    monkeypatch.setattr(live_module, "_client", lambda _path: FakeClient())
    result = live_module.list_choices(str(tmp_path))
    assert result == {
        "ok": True,
        "choices": [
            {"index": 10, "text": "Continue", "screen": "choice"},
            {"index": 11, "text": "Retry", "screen": "choice"},
        ],
    }


def test_list_choices_returns_empty_when_no_active_menu(monkeypatch, tmp_path) -> None:
    class FakeClient:
        def get_state(self):
            return {"menu": False}

        def list_choices(self):
            return [{"index": 0, "text": "should not see", "screen": "choice"}]

    monkeypatch.setattr(live_module, "_client", lambda _path: FakeClient())
    result = live_module.list_choices(str(tmp_path))
    assert result == {"ok": True, "choices": []}


def test_read_recent_activity_combines_runtime_and_legacy_history(tmp_path: Path) -> None:
    project_root = _project_root(tmp_path)
    runtime_path = activity_log_path(project_root)
    runtime_path.parent.mkdir(parents=True, exist_ok=True)
    runtime_path.write_text(json.dumps({"ts": 2, "name": "runtime"}) + "\n", encoding="utf-8")
    legacy_path = project_root / ".renforge" / "activity.jsonl"
    legacy_path.parent.mkdir(parents=True)
    legacy_path.write_text(json.dumps({"ts": 1, "name": "legacy"}) + "\n", encoding="utf-8")

    events = activity_module.read_recent_activity(project_root)

    assert [event["payload"]["name"] for event in events] == ["legacy", "runtime"]


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_activity_recent_endpoint_returns_tail_events_and_skips_invalid_lines(tmp_path: Path) -> None:
    project_root = _project_root(tmp_path)
    activity_path = project_root / ".renforge" / "activity.jsonl"
    activity_path.parent.mkdir(parents=True, exist_ok=True)
    activity_path.write_text(
        "\n".join(
            [
                json.dumps({"ts": 1000, "name": "ignored"}),
                "{broken json",
                json.dumps({"ts": 2000, "name": "alive"}),
                json.dumps({"ts": 3000, "name": "newest"}),
                "",
            ]
        ),
        encoding="utf-8",
    )

    app = create_ui_app(project_root, ui_token="token")
    client = TestClient(app)
    response = client.get("/api/timeline/recent?token=token&n=2")

    assert response.status_code == 200
    payload = response.json()
    assert payload == {
        "ok": True,
        "events": [
            {
                "kind": "activity",
                "type": "activity",
                "timestamp": 2000,
                "payload": {"ts": 2000, "name": "alive"},
            },
            {
                "kind": "activity",
                "type": "activity",
                "timestamp": 3000,
                "payload": {"ts": 3000, "name": "newest"},
            },
        ],
    }


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_activity_recent_endpoint_returns_empty_when_activity_file_missing(tmp_path: Path) -> None:
    project_root = _project_root(tmp_path)
    app = create_ui_app(project_root, ui_token="token")
    client = TestClient(app)
    response = client.get("/api/activity/recent?token=token")

    assert response.status_code == 200
    payload = response.json()
    assert payload == {"ok": True, "events": []}


class _RecordingHub:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def broadcast(self, payload: dict) -> None:
        self.messages.append(payload)


def test_tail_activity_broadcasts_stable_activity_envelope(tmp_path: Path, monkeypatch) -> None:
    project_root = _project_root(tmp_path)
    path = activity_log_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    activity = {"ts": 1234567890, "name": "tool-call"}
    path.write_text(json.dumps(activity) + "\n", encoding="utf-8")

    stop_event = asyncio.Event()
    hub = _RecordingHub()

    async def _stop_sleep(_delay: float) -> None:
        stop_event.set()

    monkeypatch.setattr(activity_module.asyncio, "sleep", _stop_sleep)
    asyncio.run(activity_module.tail_activity(project_root, hub, stop_event))

    assert hub.messages == [
        {
            "kind": "activity",
            "type": "activity",
            "timestamp": 1234567890,
            "payload": activity,
        }
    ]


def test_story_map_caches_after_first_build(tmp_path: Path, monkeypatch) -> None:
    project = _project_root(tmp_path)
    calls = {"scan": 0, "native": 0, "normalize": 0}

    def fake_scan(root: str):
        calls["scan"] += 1
        return {"labels": [], "graph": {"edges": []}}

    def fake_run_native(_sdk, _project):
        calls["native"] += 1
        return []

    def fake_normalize(_raw):
        calls["normalize"] += 1
        return []

    monkeypatch.setattr(graph, "scan_project", fake_scan)
    monkeypatch.setattr(graph, "run_native_dump", fake_run_native)
    monkeypatch.setattr(graph, "normalize_definitions", fake_normalize)
    monkeypatch.setattr(
        graph,
        "RenpyProject",
        lambda root: SimpleNamespace(abs_root=Path(root).resolve()),
    )
    monkeypatch.setattr(graph, "get_or_install_sdk", lambda **_kwargs: "sdk")

    first = graph.build_story_map(project)
    second = graph.build_story_map(project)

    assert first == second
    assert calls["scan"] == 1
    assert calls["native"] == 1
    assert calls["normalize"] == 1


def test_read_autopilot_uses_runtime_progress(tmp_path: Path) -> None:
    from renforge.ui.server import _read_autopilot

    project = _project_root(tmp_path)
    progress_path = autopilot_progress_path(project)
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    progress_path.write_text(json.dumps({"labels_covered": ["start"]}), encoding="utf-8")

    result = _read_autopilot(project)

    assert result["ok"] is True
    assert result["path"] == str(progress_path)
    assert result["coverage"]["labels_covered"] == ["start"]


def test_read_autopilot_falls_back_to_legacy_progress(tmp_path: Path) -> None:
    from renforge.ui.server import _read_autopilot

    project = _project_root(tmp_path)
    legacy_path = project / ".renforge" / "autopilot.json"
    legacy_path.parent.mkdir(parents=True)
    payload = {"labels_covered": ["legacy-start"]}
    legacy_path.write_text(json.dumps(payload), encoding="utf-8")

    dashboard_result = _read_autopilot(project)

    assert dashboard_result["ok"] is True
    assert dashboard_result["coverage"] == payload
    assert graph._normalize_autopilot(project) == payload


def test_story_map_signature_changes_on_script_or_autopilot_change(tmp_path: Path) -> None:
    project = _project_root(tmp_path)
    root_sig = graph._story_map_signature(project)
    script = project / "game" / "script.rpy"
    script.write_text("label start:\n    pass\n", encoding="utf-8")
    changed_script_sig = graph._story_map_signature(project)
    assert root_sig != changed_script_sig

    progress_path = autopilot_progress_path(project)
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    progress_path.write_text("{}", encoding="utf-8")
    with_autopilot_sig = graph._story_map_signature(project)
    assert changed_script_sig != with_autopilot_sig


class _FakePollerClient:
    def get_state(self):
        return {"current_label": "start"}

    def poll_events(self, _cursor: int):
        return {"events": [{"type": "label", "label": "start"}], "cursor": 1}


def test_poll_bridge_cycle_tracks_change_only_for_state_payload() -> None:
    assert poller._cycle_changed({"x": 1}, {}, []) is True
    assert poller._cycle_changed({}, {"x": 1}, []) is True
    assert poller._cycle_changed({}, {}, []) is False
    assert poller._cycle_changed({}, {}, [{}]) is True


def test_run_in_thread_forwards_keyword_arguments() -> None:
    # Regression: the poller connects with ``from_project(root, timeout=1.0)``.
    # A ``_run_in_thread(fn, *args)`` signature raises TypeError on the keyword,
    # which the poller swallows — silently killing the whole live WS channel.
    def probe(first: int, *, second: int) -> tuple[int, int]:
        return (first, second)

    assert asyncio.run(poller._run_in_thread(probe, 1, second=2)) == (1, 2)


def test_poll_bridge_connects_with_timeout_kwarg_and_broadcasts(tmp_path: Path, monkeypatch) -> None:
    hub = _RecordingHub()
    stop_event = asyncio.Event()
    captured: dict[str, object] = {}

    def fake_from_project(root, *, timeout):
        captured["root"] = root
        captured["timeout"] = timeout
        return _FakePollerClient()

    monkeypatch.setattr(poller.BridgeClient, "from_project", staticmethod(fake_from_project))

    async def _stop_sleep(_delay: float) -> None:
        stop_event.set()

    monkeypatch.setattr(poller.asyncio, "sleep", _stop_sleep)

    asyncio.run(poller.poll_bridge(tmp_path, hub, stop_event, poll_interval=0.0))

    assert captured["timeout"] == 1.0
    broadcast_types = [message["type"] for message in hub.messages]
    assert "state" in broadcast_types
    assert "event" in broadcast_types
    # Screenshots are served over HTTP, never streamed on the socket.
    assert "screenshot" not in broadcast_types


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("home", {"path": "/elsewhere"}, "launch_home_invalid"),
        ("preferences", 1, "launch_preferences_invalid"),
        ("preferences", "fresh", "launch_preferences_invalid"),
        ("persistent", "bogus", "launch_persistent_invalid"),
        ("savedir", ["existing"], "launch_savedir_invalid"),
    ],
)
def test_api_warp_validates_isolation_options_like_launch(
    tmp_path: Path, monkeypatch, field: str, value, code: str
) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    monkeypatch.setattr(
        server.live,
        "launch_game",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not launch")),
    )
    client = TestClient(create_ui_app(project, ui_token="token"))

    response = client.post("/api/warp?token=token", json={"target": "start", field: value})

    assert response.status_code == 400
    assert response.json()["error_code"] == code


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
@pytest.mark.parametrize("field", ["persistent", "preferences"])
def test_api_live_launch_rejects_an_unknown_state_mode(tmp_path: Path, monkeypatch, field: str) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    monkeypatch.setattr(
        server.live,
        "launch_game",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not launch")),
    )
    client = TestClient(create_ui_app(project, ui_token="token"))

    response = client.post("/api/live/launch?token=token", json={field: "bogus"})

    assert response.status_code == 400
    assert response.json()["error_code"] == f"launch_{field}_invalid"
    assert {"auto", "existing", "empty"} <= server.STATE_MODE_TOKENS


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
@pytest.mark.parametrize("field", ["persistent", "preferences"])
@pytest.mark.parametrize("mode", ["auto", "existing", "empty"])
def test_api_live_launch_forwards_supported_state_mode(
    tmp_path: Path, monkeypatch, field: str, mode: str
) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    calls = {}

    def fake_launch(project_path: str, **kwargs):
        calls.update({k: kwargs.get(k) for k in ("persistent", "preferences")})
        return {"ok": True, "ready": True, "already_running": False, "current_label": "start", "editor": True}

    monkeypatch.setattr(server.live, "launch_game", fake_launch)
    client = TestClient(create_ui_app(project, ui_token="token"))

    response = client.post(
        "/api/live/launch?token=token",
        json={"version": "stable", "savedir": "temporary", field: mode},
    )

    assert response.status_code == 200
    assert calls[field] == mode


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
@pytest.mark.parametrize("endpoint", ["/api/live/launch", "/api/warp"])
@pytest.mark.parametrize("savedir", ["existing", None])
@pytest.mark.parametrize("field", ["persistent", "preferences"])
def test_empty_state_without_a_temporary_savedir_is_a_400_before_launch(
    tmp_path: Path, monkeypatch, endpoint: str, savedir: str | None, field: str
) -> None:
    import renforge.ui.server as server

    # Omitted savedir resolves to the user's saves unless this says otherwise.
    monkeypatch.delenv("RENFORGE_ISOLATION", raising=False)
    project = _project_root(tmp_path)
    monkeypatch.setattr(
        server.live,
        "launch_game",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not launch")),
    )
    client = TestClient(create_ui_app(project, ui_token="token"))
    payload: dict[str, object] = {"target": "start", field: "empty"}
    if savedir is not None:
        payload["savedir"] = savedir

    response = client.post(f"{endpoint}?token=token", json=payload)

    assert response.status_code == 400
    body = response.json()
    assert body["error_code"] == "launch_state_mode_conflict"
    assert "savedir='temporary'" in body["error"]


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_warp_leaves_unset_isolation_to_launch_game(tmp_path: Path, monkeypatch) -> None:
    # launch_game keeps an isolated game's isolation on an all-auto relaunch,
    # so the Warp route must pass omitted knobs through unresolved.
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    calls = {}

    def fake_launch(project_path: str, **kwargs):
        calls.update({k: kwargs.get(k) for k in ("savedir", "home", "persistent", "preferences", "warp")})
        return {"ok": True, "ready": True, "already_running": False, "current_label": "start", "editor": True}

    monkeypatch.setattr(server.live, "launch_game", fake_launch)
    client = TestClient(create_ui_app(project, ui_token="token"))

    response = client.post("/api/warp?token=token", json={"target": "start"})

    assert response.status_code == 200
    assert calls["warp"]
    assert {k: calls[k] for k in ("savedir", "home", "persistent", "preferences")} == dict.fromkeys(
        ("savedir", "home", "persistent", "preferences")
    )


def test_read_recent_activity_orders_merged_journals_before_limiting(tmp_path: Path) -> None:
    project_root = _project_root(tmp_path)
    runtime_path = activity_log_path(project_root)
    runtime_path.parent.mkdir(parents=True, exist_ok=True)
    runtime_path.write_text(json.dumps({"ts": 1000, "name": "runtime"}) + "\n", encoding="utf-8")
    legacy_path = project_root / ".renforge" / "activity.jsonl"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps({"ts": 2000, "name": "legacy"}) + "\n", encoding="utf-8")

    merged = activity_module.read_recent_activity(project_root)
    bounded = activity_module.read_recent_activity(project_root, limit=1)

    assert [event["payload"]["name"] for event in merged] == ["runtime", "legacy"]
    assert [event["payload"]["name"] for event in bounded] == ["legacy"]


def test_tail_activity_watches_the_runtime_and_legacy_journals(tmp_path: Path, monkeypatch) -> None:
    project_root = _project_root(tmp_path)
    runtime_path = activity_log_path(project_root)
    runtime_path.parent.mkdir(parents=True, exist_ok=True)
    runtime_path.write_text(json.dumps({"ts": 10, "name": "runtime-write"}) + "\n", encoding="utf-8")
    legacy_path = project_root / ".renforge" / "activity.jsonl"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps({"ts": 20, "name": "legacy-write"}) + "\n", encoding="utf-8")

    stop_event = asyncio.Event()
    hub = _RecordingHub()

    async def _stop_sleep(_delay: float) -> None:
        stop_event.set()

    monkeypatch.setattr(activity_module.asyncio, "sleep", _stop_sleep)
    asyncio.run(activity_module.tail_activity(project_root, hub, stop_event))

    assert [message["payload"]["name"] for message in hub.messages] == [
        "runtime-write",
        "legacy-write",
    ]


def test_read_autopilot_prefers_the_most_recent_progress_file(tmp_path: Path) -> None:
    from renforge.ui.server import _read_autopilot

    project = _project_root(tmp_path)
    runtime_path = autopilot_progress_path(project)
    runtime_path.parent.mkdir(parents=True, exist_ok=True)
    runtime_path.write_text(json.dumps({"labels_covered": ["runtime"]}), encoding="utf-8")
    legacy_path = project / ".renforge" / "autopilot.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps({"labels_covered": ["legacy"]}), encoding="utf-8")

    # An older RenForge process keeps updating the legacy file after the
    # runtime file was written.
    os.utime(runtime_path, ns=(1_000_000_000, 1_000_000_000))
    os.utime(legacy_path, ns=(2_000_000_000, 2_000_000_000))

    result = _read_autopilot(project)

    assert result["ok"] is True
    assert result["path"] == str(legacy_path)
    assert result["coverage"]["labels_covered"] == ["legacy"]
    assert graph._normalize_autopilot(project) == {"labels_covered": ["legacy"]}


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
@pytest.mark.parametrize("literal", ["1e309", "-1e309", "NaN", "Infinity"])
@pytest.mark.parametrize(
    ("route", "rest"),
    [("/api/live/launch", ""), ("/api/warp", '"target": "start", ')],
)
def test_a_timeout_json_cannot_carry_is_refused_not_a_server_error(tmp_path: Path, route, rest, literal) -> None:
    # Python's JSON reader turns these into inf or nan, which the error
    # response could not serialize back.
    project = _project_root(tmp_path)
    client = TestClient(create_ui_app(project, ui_token="token"), raise_server_exceptions=False)

    response = client.post(
        f"{route}?token=token",
        content="{" + rest + f'"timeout": {literal}' + "}",
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json()["error_code"] == "launch_timeout_invalid"
    assert isinstance(response.json()["details"]["timeout"], str)


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
@pytest.mark.parametrize(
    ("route", "body", "code"),
    [
        ("/api/live/launch", {"timeout": True}, "launch_timeout_invalid"),
        # A JSON integer too large for a float deadline is refused, not a 500.
        ("/api/live/launch", {"timeout": 10**400}, "launch_timeout_invalid"),
        ("/api/warp", {"target": "start", "timeout": -(10**400)}, "launch_timeout_invalid"),
        ("/api/live/launch", {"display": "natvie"}, "launch_display_invalid"),
        # Every launch refuses display='none', so the dashboard does not offer it.
        ("/api/live/launch", {"display": "none"}, "launch_display_invalid"),
        ("/api/live/launch", {"audio": "loud"}, "launch_audio_invalid"),
        ("/api/warp", {"target": "start", "timeout": "abc"}, "launch_timeout_invalid"),
        ("/api/warp", {"target": "start", "version": False}, "launch_version_invalid"),
        ("/api/warp", {"target": "start", "cleanup_on_stop": "false"}, "launch_cleanup_on_stop_invalid"),
        ("/api/warp", {"target": "start", "display": "natvie"}, "launch_display_invalid"),
        ("/api/eval", {"expr": None}, "eval_expr_invalid"),
        ("/api/set-var", {"value": 1}, "set_var_name_invalid"),
        ("/api/set-var", {"name": "a.b", "value": 1}, "set_var_name_invalid"),
        # A keyword is an identifier no game code can read as a variable.
        ("/api/set-var", {"name": "class", "value": 1}, "set_var_name_invalid"),
        ("/api/screenshot", {"width": True}, "screenshot_size_invalid"),
        ("/api/screenshot", {"height": -5}, "screenshot_size_invalid"),
        ("/api/select-choice", {"index": "1"}, "select_choice_invalid"),
        ("/api/select-choice", {"text": ""}, "select_choice_invalid"),
        ("/api/live/control", {"action": "advnace"}, "live_action_invalid"),
        # Shapes /api/warp and /api/screenshot used to coerce.
        ("/api/warp", {"target": "start", "display": None}, "launch_display_invalid"),
        ("/api/warp", {"target": "start", "timeout": "30"}, "launch_timeout_invalid"),
        ("/api/screenshot", {"width": "680"}, "screenshot_size_invalid"),
        ("/api/screenshot", {"width": 680.0}, "screenshot_size_invalid"),
        ("/api/screenshot", {"width": None}, "screenshot_size_invalid"),
        ("/api/screenshot", {"width": 680, "height": None}, "screenshot_size_invalid"),
        ("/api/eval", {"expr": "   "}, "eval_expr_invalid"),
        ("/api/select-choice", {"text": "   "}, "select_choice_invalid"),
    ],
)
def test_dashboard_rejects_malformed_requests_before_acting(
    tmp_path: Path, monkeypatch, route: str, body: dict, code: str
) -> None:
    import renforge.ui.server as server

    project = _project_root(tmp_path)
    def _must_not_run(name: str):
        def _fail(*_args, **_kwargs):
            raise AssertionError(f"{name} called")

        return _fail

    for name in ("launch_game", "eval_expr", "set_var", "screenshot_png", "select_choice", "control"):
        monkeypatch.setattr(server.live, name, _must_not_run(name))
    client = TestClient(create_ui_app(project, ui_token="token"))

    response = client.post(f"{route}?token=token", json=body)

    assert response.status_code == 400
    assert response.json()["error_code"] == code


def _recording_launch(seen: dict):
    def fake_launch(project_path: str, **kwargs):
        seen.update(kwargs)
        return {"ok": True, "ready": True, "already_running": True}

    return fake_launch


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_live_launch_treats_an_empty_warp_as_none(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    seen: dict = {}
    monkeypatch.setattr(server.live, "launch_game", _recording_launch(seen))
    client = TestClient(create_ui_app(_project_root(tmp_path), ui_token="token"))

    response = client.post("/api/live/launch?token=token", json={"warp": ""})

    assert response.status_code == 200
    assert seen["warp"] is None


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
@pytest.mark.parametrize("timeout", [0, -5])
def test_api_live_launch_treats_zero_or_negative_timeout_as_default(
    tmp_path: Path, monkeypatch, timeout: int
) -> None:
    # As for renforge_launch: zero or less means the launcher's own deadline.
    import renforge.ui.server as server

    seen: dict = {}
    monkeypatch.setattr(server.live, "launch_game", _recording_launch(seen))
    client = TestClient(create_ui_app(_project_root(tmp_path), ui_token="token"))

    response = client.post("/api/live/launch?token=token", json={"timeout": timeout})

    assert response.status_code == 200
    assert "timeout" in seen and seen["timeout"] is None


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_warp_forwards_valid_launch_options_unchanged(tmp_path: Path, monkeypatch) -> None:
    import renforge.ui.server as server

    seen: dict = {}
    monkeypatch.setattr(server.live, "launch_game", _recording_launch(seen))
    client = TestClient(create_ui_app(_project_root(tmp_path), ui_token="token"))

    response = client.post(
        "/api/warp?token=token",
        json={
            "target": "start",
            "version": "8.3.0",
            "display": "xvfb",
            "audio": "dummy",
            "cleanup_on_stop": False,
            "timeout": 30,
        },
    )

    assert response.status_code == 200
    assert {k: seen[k] for k in ("version", "display", "audio", "cleanup_on_stop", "timeout")} == {
        "version": "8.3.0",
        "display": "xvfb",
        "audio": "dummy",
        "cleanup_on_stop": False,
        "timeout": 30.0,
    }


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_api_select_choice_selects_by_index_when_the_text_is_blank(tmp_path: Path, monkeypatch) -> None:
    # The dashboard sends a choice's caption with its index; a blank caption
    # must not turn a usable index into a refusal (or match every choice).
    import renforge.ui.server as server

    calls = []
    monkeypatch.setattr(
        server.live,
        "select_choice",
        lambda project_path, **kwargs: calls.append(kwargs) or {"ok": True, "text": ""},
    )
    client = TestClient(create_ui_app(_project_root(tmp_path), ui_token="token"))

    response = client.post("/api/select-choice?token=token", json={"index": 2, "text": " "})

    assert response.status_code == 200
    assert calls == [{"text": None, "index": 2}]


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
@pytest.mark.parametrize(
    ("route", "body", "code"),
    [
        ("/api/eval", '{"expr": 1e309}', "eval_expr_invalid"),
        ("/api/screenshot", '{"width": 1e309}', "screenshot_size_invalid"),
        ("/api/screenshot", '{"height": NaN}', "screenshot_size_invalid"),
        ("/api/set-var", '{"name": -Infinity, "value": 1}', "set_var_name_invalid"),
        ("/api/select-choice", '{"index": 1e309}', "select_choice_invalid"),
        ("/api/live/control", '{"action": [1e309]}', "live_action_missing"),
        ("/api/live/launch", '{"version": [1, {"a": NaN}]}', "launch_version_invalid"),
        ("/api/live/launch", '{"display": 1e309}', "launch_display_invalid"),
        ("/api/live/launch", '{"cleanup_on_stop": {"x": -1e309}}', "launch_cleanup_on_stop_invalid"),
        ("/api/live/launch", '{"warp": NaN}', "live_warp_invalid"),
        ("/api/live/launch", '{"editor": Infinity}', "launch_editor_invalid"),
        ("/api/live/launch", '{"home": 1e309}', "launch_home_invalid"),
        ("/api/warp", '{"target": [NaN]}', "warp_target_missing"),
    ],
)
def test_a_rejected_value_json_cannot_carry_is_still_a_400(tmp_path: Path, route, body, code) -> None:
    # Python's JSON reader yields inf/nan for these literals, anywhere in the
    # body; echoing them into the error details must not turn the 400 into a 500.
    client = TestClient(create_ui_app(_project_root(tmp_path), ui_token="token"), raise_server_exceptions=False)

    response = client.post(f"{route}?token=token", content=body, headers={"content-type": "application/json"})

    assert response.status_code == 400, response.text
    assert response.json()["error_code"] == code


@pytest.mark.skipif(TestClient is None, reason="starlette not installed")
def test_a_deeply_nested_rejected_value_is_still_a_400(tmp_path: Path) -> None:
    """The details are made JSON-safe without recursion: 600 nested arrays still come back as the 400."""
    client = TestClient(create_ui_app(_project_root(tmp_path), ui_token="token"), raise_server_exceptions=False)
    body = '{"expr": ' + "[" * 600 + "NaN" + "]" * 600 + "}"

    response = client.post("/api/eval?token=token", content=body, headers={"content-type": "application/json"})

    assert response.status_code == 400, response.text[:200]
    assert response.json()["error_code"] == "eval_expr_invalid"


def test_json_safe_keeps_shape_and_converts_non_finite_floats() -> None:
    from renforge.ui.errors import _json_safe

    value = {"a": [1, float("inf"), ("x", {"b": float("nan")})], "c": None, "d": -float("inf")}
    assert _json_safe(value) == {"a": [1, "inf", ["x", {"b": "nan"}]], "c": None, "d": "-inf"}
    deep: list = [1.5]
    for _ in range(5000):
        deep = [deep]
    safe = _json_safe(deep)
    for _ in range(5000):
        safe = safe[0]
    assert safe == [1.5]
