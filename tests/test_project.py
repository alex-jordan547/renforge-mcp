from pathlib import Path

import pytest

from renforge.project import RenpyProject, discover_project_from


def test_renpy_project_with_game_dir(tmp_path: Path) -> None:
    project_root = tmp_path / "valid_project"
    game_dir = project_root / "game"
    game_dir.mkdir(parents=True)

    project = RenpyProject(project_root)

    assert project.root == project_root
    assert project.game_dir == game_dir
    assert project.cache_dir == project_root / ".renforge"
    assert not project.cache_dir.exists()


def test_renpy_project_does_not_create_project_state_by_default(tmp_path: Path) -> None:
    project_root = tmp_path / "read_only_project"
    (project_root / "game").mkdir(parents=True)

    project = RenpyProject(project_root)

    assert project.cache_dir == project_root / ".renforge"
    assert not project.cache_dir.exists()
    assert not (project_root / ".renforge").exists()


def test_renpy_project_can_explicitly_create_project_state(tmp_path: Path) -> None:
    project_root = tmp_path / "stateful_project"
    (project_root / "game").mkdir(parents=True)

    project = RenpyProject(project_root, create_cache=True)

    assert project.cache_dir == project_root / ".renforge"
    assert project.cache_dir.is_dir()


def test_project_identity_survives_symlink_retarget(tmp_path: Path) -> None:
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    (project_a / "game").mkdir(parents=True)
    (project_b / "game").mkdir(parents=True)
    (project_a / "marker").write_text("a", encoding="utf-8")
    (project_b / "marker").write_text("b", encoding="utf-8")
    alias = tmp_path / "project-link"
    try:
        alias.symlink_to(project_a, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")

    project = RenpyProject(alias)
    alias.unlink()
    alias.symlink_to(project_b, target_is_directory=True)

    assert project.root == project_a.resolve()
    assert project.abs_root == project_a.resolve()
    assert project.game_dir == project_a.resolve() / "game"
    assert project.cache_dir == project_a.resolve() / ".renforge"
    assert project.files(["marker"]) == [project_a.resolve() / "marker"]
    assert project.has_config("marker")


def test_renpy_project_without_game_dir_raises(tmp_path: Path) -> None:
    project_root = tmp_path / "invalid_project"
    project_root.mkdir()

    with pytest.raises(FileNotFoundError, match="missing 'game/'"):
        RenpyProject(project_root)


def test_discover_project_walks_up_from_a_nested_directory(tmp_path: Path) -> None:
    project_root = tmp_path / "my-game"
    game_dir = project_root / "game"
    game_dir.mkdir(parents=True)
    (game_dir / "script.rpy").write_text("label start:\n    return\n")
    nested = game_dir / "images" / "sprites"
    nested.mkdir(parents=True)

    assert discover_project_from(nested) == project_root.resolve()


def test_discover_project_ignores_a_game_dir_without_scripts(tmp_path: Path) -> None:
    # A bare "game" folder (e.g. an assets directory) is not a project.
    (tmp_path / "game").mkdir()

    assert discover_project_from(tmp_path) is None


def test_discover_project_returns_none_outside_any_project(tmp_path: Path) -> None:
    assert discover_project_from(tmp_path) is None


def test_discover_project_finds_scripts_nested_in_subfolders(tmp_path: Path) -> None:
    project_root = tmp_path / "nested-game"
    chapters = project_root / "game" / "chapters"
    chapters.mkdir(parents=True)
    (chapters / "script.rpy").write_text("label start:\n    return\n")

    assert discover_project_from(project_root) == project_root.resolve()


def test_discover_project_survives_a_deleted_start_directory(tmp_path: Path) -> None:
    doomed = tmp_path / "doomed"
    doomed.mkdir()
    doomed.rmdir()

    assert discover_project_from(doomed) is None
