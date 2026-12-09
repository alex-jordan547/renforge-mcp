from __future__ import annotations

import pytest

from renforge.runtime_paths import captures_dir, project_runtime_dir
from renforge.tools import live


def _private_capture_dir(project):
    from renforge.util.files import ensure_private_directory

    ensure_private_directory(project_runtime_dir(project))
    return ensure_private_directory(captures_dir(project))


def test_run_scenario_set_wait_assert_happy_path(monkeypatch, tmp_path):
    calls = []

    monkeypatch.setattr(
        live,
        "set_var",
        lambda path, name, value: calls.append(("set", name, value)) or {"ok": True},
    )
    monkeypatch.setattr(
        live,
        "wait_until",
        lambda path, **kwargs: {
            "ok": True,
            "matched": {"type": "screen", "value": kwargs.get("screen")},
            "state": {"current_label": "show_thought"},
        },
    )
    monkeypatch.setattr(
        live,
        "eval_expr",
        lambda path, expr: {"ok": True, "value": True},
    )

    result = live.run_scenario(
        str(tmp_path),
        name="Skip stops at choices",
        steps=[
            {"set": {"_preferences.skip_unseen": True}},
            {"wait": {"screen": "choice"}},
            {"assert": {"expr": "config.skipping is None", "message": "Skip must stop"}},
        ],
    )

    assert result["ok"] is True
    assert result["scenario"] == "Skip stops at choices"
    assert result["passed"] == 3
    assert result["failed"] == 0
    assert calls == [("set", "_preferences.skip_unseen", True)]


def test_run_scenario_failure_collects_diagnostics(monkeypatch, tmp_path):
    monkeypatch.setattr(
        live,
        "eval_expr",
        lambda path, expr: {"ok": True, "value": "slow"},
    )
    monkeypatch.setattr(
        live,
        "game_state",
        lambda path, **kwargs: {
            "ok": True,
            "current_label": "show_thought",
            "menu": True,
        },
    )
    monkeypatch.setattr(live, "list_choices", lambda path: {"ok": True, "choices": []})
    monkeypatch.setattr(live, "get_errors", lambda path: {"ok": True, "events": []})
    monkeypatch.setattr(live, "poll_events", lambda path: {"ok": True, "events": []})
    monkeypatch.setattr(live, "screenshot_png", lambda path: b"\x89PNG\r\n")

    result = live.run_scenario(
        str(tmp_path),
        steps=[{"assert": {"expr": "config.skipping is None", "equals": None}}],
        capture_on_failure=True,
    )

    assert result["ok"] is False
    assert result["failed_step"] == 0
    assert "diagnostics" in result["steps"][0] or "screenshot" in result
    assert result["files_touched"] == [
        (captures_dir(tmp_path) / "scenario-failure-step-0.png").as_posix()
    ]


def test_run_scenario_capture_rejects_parent_traversal(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "screenshot_png", lambda path: b"png")

    result = live.run_scenario(
        str(tmp_path),
        steps=[{"capture": {"name": "../outside"}}],
        capture_on_failure=False,
    )

    assert result["ok"] is False
    assert "name" in result["steps"][0]["error"]
    assert not (tmp_path / "outside.png").exists()


def test_run_scenario_capture_rejects_symlinked_capture_directory(monkeypatch, tmp_path):
    from renforge.util.files import ensure_private_directory

    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    ensure_private_directory(project_runtime_dir(tmp_path))
    try:
        captures_dir(tmp_path).symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    monkeypatch.setattr(live, "screenshot_png", lambda path: b"png")

    result = live.run_scenario(
        str(tmp_path),
        steps=[{"capture": {"name": "frame"}}],
        capture_on_failure=False,
    )

    assert result["ok"] is False
    assert "symlink" in result["steps"][0]["error"]
    assert not (outside / "frame.png").exists()


def test_run_scenario_capture_overwrites_only_named_file_in_capture_directory(
    monkeypatch, tmp_path
):
    capture_dir = _private_capture_dir(tmp_path)
    target = capture_dir / "frame.png"
    target.write_bytes(b"old")
    sibling = capture_dir / "other.png"
    sibling.write_bytes(b"keep")
    monkeypatch.setattr(live, "screenshot_png", lambda path: b"new")

    result = live.run_scenario(
        str(tmp_path),
        steps=[{"capture": {"name": "frame"}}],
        capture_on_failure=False,
    )

    assert result["ok"] is True
    assert result["steps"][0]["path"] == str(target)
    assert result["files_touched"] == [target.as_posix()]
    assert target.read_bytes() == b"new"
    assert sibling.read_bytes() == b"keep"


def test_run_scenario_capture_rejects_symlinked_destination(monkeypatch, tmp_path):
    capture_dir = _private_capture_dir(tmp_path)
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"keep")
    try:
        (capture_dir / "frame.png").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable: {exc}")
    monkeypatch.setattr(live, "screenshot_png", lambda path: b"new")

    result = live.run_scenario(
        str(tmp_path),
        steps=[{"capture": {"name": "frame"}}],
        capture_on_failure=False,
    )

    assert result["ok"] is False
    assert "symlink" in result["steps"][0]["error"]
    assert outside.read_bytes() == b"keep"
