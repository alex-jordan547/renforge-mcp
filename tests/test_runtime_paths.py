from __future__ import annotations

import json
from pathlib import Path

from renforge.activity_log import log_tool_call
from renforge.captures import write_project_capture
from renforge.project import RenpyProject
from renforge.runtime_paths import (
    activity_log_path,
    captures_dir,
    project_runtime_dir,
    runtime_root,
)
from renforge.session_registry import _registry_dir


def test_runtime_root_override_is_shared_with_dashboard_registry(
    monkeypatch, tmp_path: Path
) -> None:
    configured = tmp_path / "custom-runtime"
    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(configured))

    assert runtime_root() == configured
    assert _registry_dir() == configured / "dashboards"


def test_project_runtime_directories_are_stable_and_isolated(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    first = tmp_path / "project-one"
    second = tmp_path / "project-two"
    first.mkdir()
    second.mkdir()

    first_runtime = project_runtime_dir(first)
    assert first_runtime == project_runtime_dir(first.resolve())
    assert first_runtime != project_runtime_dir(second)
    assert str(first.resolve()) not in str(first_runtime)


def test_activity_and_capture_writes_stay_outside_the_project(
    monkeypatch, tmp_path: Path
) -> None:
    project = tmp_path / "visual-novel"
    project.mkdir()
    runtime = tmp_path / "configured-runtime"
    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(runtime))

    runtime_project, capture = write_project_capture(project, "frame", b"png")
    log_tool_call(
        project,
        "renforge_capture_screenshot",
        {"project_path": str(project)},
        1.0,
        {"ok": True, "files_touched": ["captures/frame.png"]},
    )

    assert runtime_project == project_runtime_dir(project)
    assert capture == captures_dir(project) / "frame.png"
    assert capture.read_bytes() == b"png"
    assert activity_log_path(project).is_file()
    assert activity_log_path(project).is_relative_to(runtime)
    assert capture.is_relative_to(runtime)
    assert not (project / ".renforge").exists()


def test_autopilot_progress_is_written_to_private_runtime_dir(
    monkeypatch, tmp_path: Path
) -> None:
    from renforge import autopilot as autopilot_module
    from renforge.runtime_paths import autopilot_progress_path

    project_root = tmp_path / "story"
    (project_root / "game").mkdir(parents=True)
    project = RenpyProject(project_root)

    class _Client:
        def poll_events(self, since: int) -> dict:
            return {"events": [], "cursor": since}

    class _Session:
        client = _Client()

        def close(self) -> None:
            pass

    monkeypatch.setattr(autopilot_module, "_story_labels", lambda _root: set())
    monkeypatch.setattr(autopilot_module, "launch_with_bridge", lambda *_a, **_k: _Session())

    result = autopilot_module.autopilot(None, project, max_runs=1, max_steps=0)

    progress_path = autopilot_progress_path(project_root)
    assert result["done"] is True
    assert progress_path.is_file()
    assert json.loads(progress_path.read_text(encoding="utf-8"))["runs"] == 1
    assert progress_path.is_relative_to(tmp_path / "renforge-runtime")
    assert not (project_root / ".renforge").exists()
