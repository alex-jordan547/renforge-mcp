from __future__ import annotations

import json
import os
from pathlib import Path

from renforge.activity_log import log_tool_call
from renforge.captures import write_project_capture
from renforge.project import RenpyProject
from renforge.runtime_paths import (
    activity_log_path,
    autopilot_progress_path,
    bridge_control_dir,
    captures_dir,
    newest_state_path,
    project_runtime_dir,
    runtime_root,
    state_path_candidates,
)
from renforge.session_registry import _registry_dir


def test_runtime_root_override_is_shared_with_dashboard_registry(
    monkeypatch, tmp_path: Path
) -> None:
    configured = tmp_path / "custom-runtime"
    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(configured))

    assert runtime_root() == configured.resolve()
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
    assert activity_log_path(project).is_relative_to(runtime.resolve())
    assert capture.is_relative_to(runtime.resolve())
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
    assert progress_path.is_relative_to((tmp_path / "renforge-runtime").resolve())
    assert not (project_root / ".renforge").exists()


def test_unset_runtime_dir_keeps_the_project_local_layout(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("RENFORGE_RUNTIME_DIR", raising=False)
    project = tmp_path / "visual-novel"
    project.mkdir()
    resolved = project.resolve()

    assert project_runtime_dir(project) == resolved / ".renforge"
    assert activity_log_path(project) == resolved / ".renforge" / "activity.jsonl"
    assert autopilot_progress_path(project) == resolved / ".renforge" / "autopilot.json"
    assert captures_dir(project) == resolved / ".renforge" / "captures"
    assert state_path_candidates(project, "autopilot.json") == (
        resolved / ".renforge" / "autopilot.json",
    )


def test_unset_runtime_dir_keeps_writes_inside_the_project(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("RENFORGE_RUNTIME_DIR", raising=False)
    project = tmp_path / "visual-novel"
    project.mkdir()

    runtime_project, capture = write_project_capture(project, "frame", b"png")
    log_tool_call(
        project,
        "renforge_capture_screenshot",
        {"project_path": str(project)},
        1.0,
        {"ok": True, "files_touched": ["captures/frame.png"]},
    )

    assert runtime_project == project.resolve() / ".renforge"
    assert capture == project.resolve() / ".renforge" / "captures" / "frame.png"
    assert capture.read_bytes() == b"png"
    assert activity_log_path(project).is_file()


def test_configured_runtime_root_is_normalized(monkeypatch, tmp_path: Path) -> None:
    configured = tmp_path / "base" / "unused" / ".." / "runtime"
    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(configured))

    assert runtime_root() == (tmp_path / "base" / "runtime").resolve()
    assert project_runtime_dir(tmp_path).is_relative_to(runtime_root())


def test_configured_runtime_dir_adds_a_legacy_candidate(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    project = tmp_path / "visual-novel"
    project.mkdir()

    runtime_path, legacy_path = state_path_candidates(project, "autopilot.json")

    assert runtime_path == autopilot_progress_path(project)
    assert legacy_path == project.resolve() / ".renforge" / "autopilot.json"


def test_newest_state_path_follows_the_latest_write(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    project = tmp_path / "visual-novel"
    project.mkdir()
    runtime_path = autopilot_progress_path(project)
    runtime_path.parent.mkdir(parents=True, exist_ok=True)
    runtime_path.write_text("{}", encoding="utf-8")
    legacy_path = project.resolve() / ".renforge" / "autopilot.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("{}", encoding="utf-8")

    os.utime(runtime_path, ns=(1_000_000_000, 1_000_000_000))
    os.utime(legacy_path, ns=(2_000_000_000, 2_000_000_000))
    assert newest_state_path(project, "autopilot.json") == legacy_path

    os.utime(runtime_path, ns=(3_000_000_000, 3_000_000_000))
    assert newest_state_path(project, "autopilot.json") == runtime_path
    assert newest_state_path(project, "missing.json") is None


def test_project_identity_accepts_surrogate_escaped_paths(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    project = Path(str(tmp_path) + os.sep + "bad\udcff-name")

    runtime = project_runtime_dir(project)

    assert runtime.is_relative_to(runtime_root())


def test_relative_capture_path_keeps_a_configured_receipt_absolute(
    monkeypatch, tmp_path: Path
) -> None:
    from renforge.captures import relative_capture_path, resolve_image_input

    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    project = tmp_path / "visual-novel"
    project.mkdir()
    _, capture = write_project_capture(project, "frame", b"png")

    receipt = relative_capture_path(project, capture)

    # A relative receipt would resolve project-first, so a project file created
    # later could redirect it; the configured receipt is absolute instead.
    assert receipt == capture.resolve().as_posix()
    assert resolve_image_input(project, receipt) == capture.resolve()


def test_resolve_image_input_still_accepts_a_manual_runtime_relative_path(
    monkeypatch, tmp_path: Path
) -> None:
    from renforge.captures import resolve_image_input

    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    project = tmp_path / "visual-novel"
    project.mkdir()
    _, capture = write_project_capture(project, "frame", b"png")

    assert resolve_image_input(project, "captures/frame.png") == capture.resolve()


def test_relative_capture_path_keeps_the_project_form_when_the_override_is_unset(
    monkeypatch, tmp_path: Path
) -> None:
    from renforge.captures import relative_capture_path, resolve_image_input

    monkeypatch.delenv("RENFORGE_RUNTIME_DIR", raising=False)
    project = tmp_path / "visual-novel"
    project.mkdir()
    _, capture = write_project_capture(project, "frame", b"png")

    receipt_relative = relative_capture_path(project, capture)

    assert receipt_relative == ".renforge/captures/frame.png"
    assert resolve_image_input(project, receipt_relative) == capture.resolve()


def test_a_stored_receipt_cannot_be_redirected_by_a_later_project_file(
    monkeypatch, tmp_path: Path
) -> None:
    from renforge.captures import relative_capture_path, resolve_image_input

    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    project = tmp_path / "visual-novel"
    project.mkdir()
    _, capture = write_project_capture(project, "frame", b"png")
    receipt = relative_capture_path(project, capture)

    # The project gains a same-named file after the receipt was stored.
    decoy_dir = project / "captures"
    decoy_dir.mkdir()
    (decoy_dir / "frame.png").write_bytes(b"decoy")

    assert resolve_image_input(project, receipt) == capture.resolve()


def test_relative_capture_path_falls_back_to_an_absolute_path(monkeypatch, tmp_path: Path) -> None:
    from renforge.captures import relative_capture_path

    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    project = tmp_path / "visual-novel"
    project.mkdir()
    outside = tmp_path / "elsewhere.png"
    outside.write_bytes(b"x")

    assert relative_capture_path(project, outside) == outside.resolve().as_posix()


def test_unset_mode_keeps_an_existing_inherited_state_directory_usable(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("RENFORGE_RUNTIME_DIR", raising=False)
    project = tmp_path / "visual-novel"
    project.mkdir()
    # Releases before the override created this directory with a plain mkdir,
    # so it inherits the project ACLs instead of a protected private DACL.
    (project / ".renforge").mkdir()

    _, capture = write_project_capture(project, "frame", b"png")
    log_tool_call(
        project,
        "renforge_capture_screenshot",
        {"project_path": str(project)},
        1.0,
        {"ok": True, "files_touched": ["captures/frame.png"]},
    )

    assert capture.read_bytes() == b"png"
    assert activity_log_path(project).is_file()


def test_bridge_control_dir_follows_the_runtime_override(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "visual-novel"
    project.mkdir()

    monkeypatch.delenv("RENFORGE_RUNTIME_DIR", raising=False)
    assert bridge_control_dir(project) == project.resolve() / ".renforge" / "control"

    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    assert bridge_control_dir(project).is_relative_to(runtime_root())


def test_configured_runtime_dir_keeps_launch_state_out_of_the_project(
    monkeypatch, tmp_path: Path
) -> None:
    from renforge.bridge.control import write_starting_bridge_info

    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "runtime"))
    project = tmp_path / "visual-novel"
    project.mkdir()

    # Issue #111 acceptance: launch, capture and activity must not create
    # anything under the project .renforge directory when the override is set.
    write_starting_bridge_info(project, session_id="a" * 32, token="b" * 64)
    write_project_capture(project, "frame", b"png")
    log_tool_call(
        project,
        "renforge_capture_screenshot",
        {"project_path": str(project)},
        1.0,
        {"ok": True, "files_touched": ["captures/frame.png"]},
    )

    assert (bridge_control_dir(project) / "bridge.json").is_file()
    assert not (project / ".renforge").exists()


def test_coordination_root_ignores_the_runtime_override(monkeypatch, tmp_path: Path) -> None:
    from renforge.runtime_paths import coordination_root, project_coordination_lock_path

    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "custom-runtime"))
    monkeypatch.setenv("RENFORGE_COORDINATION_DIR", str(tmp_path / "coordination"))
    project = tmp_path / "visual-novel"
    project.mkdir()

    assert coordination_root() == (tmp_path / "coordination").resolve()
    lock = project_coordination_lock_path(project)
    assert lock.parent == coordination_root()
    assert lock.name.endswith(".lock")
    assert "visual-novel" not in lock.as_posix()
