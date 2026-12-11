"""A game folder is untrusted: a link in it must not make RenForge read and
report files elsewhere on the machine.

Every project scan is covered: ``renforge_scan_project`` (``scan_project``),
``renforge_assets`` (``analyze_assets``), ``renforge_find_references``
(``find_references``), the dashboard's translation strings, script list and
story-map signature.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from renforge.assets import analyze_assets
from renforge.scanner import scan_project
from renforge.symbols import find_references
from renforge.translation import list_translation_strings
from renforge.ui.graph import _story_map_signature
from renforge.ui.server import _list_script_files
from renforge.util import files
from renforge.util.files import PrivatePathError

SECRET = "elsewhere_token"

needs_symlinks = pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")


def _game(root: Path) -> Path:
    game = root / "game"
    game.mkdir(parents=True)
    (game / "script.rpy").write_text("label start:\n    $ visible = 1\n    return\n", encoding="utf-8")
    return game


def _outside_tree(folder: Path) -> Path:
    """A tree outside the project with a script, an image and a translation file."""
    folder.mkdir(parents=True)
    (folder / "other.rpy").write_text(
        f'label leaked:\n    $ {SECRET} = 1\n    image leak = "{SECRET}.png"\n    show {SECRET}\n',
        encoding="utf-8",
    )
    (folder / f"{SECRET}.png").write_bytes(b"")
    (folder / "strings.rpy").write_text(
        f'translate french strings:\n    old "{SECRET}"\n    new "{SECRET}"\n', encoding="utf-8"
    )
    return folder


def _assert_no_scan_reports(root: Path, *, scripts: list[str]) -> None:
    """No scan reports the outside tree; each still reports *scripts*."""
    scanned = scan_project(str(root))
    assert SECRET not in json.dumps(scanned) and "leaked" not in json.dumps(scanned)
    assert [item["file"] for item in scanned["files"]] == scripts
    assert find_references(root, SECRET)["occurrences"] == []
    assert SECRET not in json.dumps(analyze_assets(root))
    assert SECRET not in json.dumps(list_translation_strings(root, "french"))
    assert _list_script_files(root)["files"] == scripts
    assert [Path(entry[0]).as_posix() for entry in _story_map_signature(root)[0]] == scripts


# --- a linked .rpy file -----------------------------------------------------


@needs_symlinks
def test_scans_skip_a_linked_script(tmp_path: Path) -> None:
    root = tmp_path / "project"
    game = _game(root)
    outside = _outside_tree(tmp_path / "outside")
    (game / "notes.rpy").symlink_to(outside / "other.rpy")
    tl = game / "tl" / "french"
    tl.mkdir(parents=True)
    (tl / "linked.rpy").symlink_to(outside / "strings.rpy")

    scanned = scan_project(str(root))
    assert SECRET not in json.dumps(scanned) and "leaked" not in json.dumps(scanned)
    assert [item["file"] for item in scanned["files"]] == ["game/script.rpy"]
    assert find_references(root, SECRET)["occurrences"] == []
    assert find_references(root, "visible")["pagination"]["returned"] == 1
    assert SECRET not in json.dumps(analyze_assets(root))
    assert SECRET not in json.dumps(list_translation_strings(root, "french"))


# --- a game/ folder that is a link ------------------------------------------


def _linked_game(tmp_path: Path, target: Path) -> Path:
    """A project whose game/ is a symlink to *target*, which holds script.rpy."""
    target.mkdir(parents=True)
    (target / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    try:
        (root / "game").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    return root


def test_a_game_folder_linked_inside_the_project_scans_normally(tmp_path: Path) -> None:
    root = _linked_game(tmp_path, tmp_path / "project" / "src_game")

    assert [item["file"] for item in scan_project(str(root))["files"]] == ["game/script.rpy"]
    assert len(find_references(root, "start")["occurrences"]) == 1
    assert _list_script_files(root)["files"] == ["game/script.rpy"]
    assert [Path(entry[0]).as_posix() for entry in _story_map_signature(root)[0]] == ["game/script.rpy"]


def test_a_game_folder_linked_out_of_the_project_is_refused_by_every_scan(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    root = _linked_game(tmp_path, outside)
    _outside_tree(outside / "tl" / "french")

    assert scan_project(str(root))["files"] == []
    assert find_references(root, "start")["occurrences"] == []
    assert "error" in analyze_assets(root)
    assert list_translation_strings(root, "french") == []
    assert _list_script_files(root)["files"] == []
    assert _story_map_signature(root)[0] == ()


# --- a linked folder under game/ (junctions included) -----------------------


@pytest.fixture
def junction_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Real folders named ``junction`` that util.files.is_link reports as links.

    os.walk and pathlib already skip a POSIX symlinked folder, but a Windows
    junction is not a symlink, so before walk_nofollow the scans read the tree
    it points to. Marking the folders through is_link, the check that also
    sees junctions, runs that case on every platform.
    """
    root = tmp_path / "project"
    game = _game(root)
    _outside_tree(game / "junction")
    _outside_tree(game / "tl" / "french" / "junction")
    real = files.is_link
    monkeypatch.setattr(files, "is_link", lambda path: Path(path).name == "junction" or real(path))
    return root


def test_walk_nofollow_prunes_linked_folders(junction_project: Path) -> None:
    seen = [Path(root).name for root, _dirs, _files in files.walk_nofollow(junction_project / "game")]
    assert "junction" not in seen and "french" in seen


def test_scans_do_not_walk_into_a_linked_folder(junction_project: Path) -> None:
    _assert_no_scan_reports(junction_project, scripts=["game/script.rpy"])
    assert not any("junction" in name for name in analyze_assets(junction_project)["asset_files"])


def test_walk_nofollow_prunes_a_folder_whose_attributes_cannot_be_read(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "unreadable").mkdir()
    real = files.is_link

    def refuse(path):
        if Path(path).name == "unreadable":
            raise PrivatePathError("PATH_UNVERIFIABLE", "cannot read attributes")
        return real(path)

    monkeypatch.setattr(files, "is_link", refuse)
    assert [dirs for _root, dirs, _files in files.walk_nofollow(tmp_path)] == [[]]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions that root bypasses")
def test_walk_nofollow_prunes_a_folder_it_may_list_but_not_search(tmp_path: Path) -> None:
    """Read without search permission: the child's name is listed but lstat fails; the walk goes on."""
    (tmp_path / "a_readable").mkdir()
    (tmp_path / "a_readable" / "kept.rpy").write_text("", encoding="utf-8")
    listed_only = tmp_path / "listed_only"
    (listed_only / "child").mkdir(parents=True)
    listed_only.chmod(0o600)
    try:
        walked = {Path(root).name: sorted(names) for root, _dirs, names in files.walk_nofollow(tmp_path)}
    finally:
        listed_only.chmod(0o700)
    assert walked["a_readable"] == ["kept.rpy"]
    assert "child" not in walked


def _link_folder(link: Path, target: Path) -> None:
    """A real directory junction on Windows, a symlink elsewhere."""
    if sys.platform == "win32":
        import _winapi

        try:
            _winapi.CreateJunction(str(target), str(link))
        except (AttributeError, OSError):
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, check=False
            )
            if completed.returncode != 0:
                pytest.skip("cannot create a directory junction here")
    else:
        link.symlink_to(target, target_is_directory=True)


def test_scans_do_not_walk_into_a_real_linked_folder(tmp_path: Path) -> None:
    """On Windows a real junction, on POSIX a real symlink, under game/ and game/tl/<language>/."""
    root = tmp_path / "project"
    game = _game(root)
    outside = _outside_tree(tmp_path / "outside")
    (game / "tl" / "french").mkdir(parents=True)
    _link_folder(game / "junction", outside)
    _link_folder(game / "tl" / "french" / "junction", outside)
    assert files.is_link(game / "junction")

    seen = [Path(folder).name for folder, _dirs, _names in files.walk_nofollow(game)]
    assert "junction" not in seen and "french" in seen
    _assert_no_scan_reports(root, scripts=["game/script.rpy"])


# --- which names are scripts ------------------------------------------------

UNLOADED = "unloaded_token"
LOADED = "loaded_token"


@pytest.fixture
def named_project(tmp_path: Path) -> Path:
    """Ren'Py loads only names ending in lower-case ``.rpy``, on every OS.

    ``renpy/script.py`` filters with ``fn.endswith(".rpy")`` on the name as
    listed, so ``Other.RPY`` is not part of the game. pathlib's ``glob``
    matches ``*.rpy`` case-insensitively on Windows, so the scans that used
    it reported such a file there.
    """
    root = tmp_path / "project"
    game = _game(root)
    (game / "Other.RPY").write_text(f"label unloaded:\n    $ {UNLOADED} = 1\n", encoding="utf-8")
    tl = game / "tl" / "french"
    tl.mkdir(parents=True)
    (tl / "Strings.RPY").write_text(
        f'translate french strings:\n    old "{UNLOADED}"\n    new "{UNLOADED}"\n', encoding="utf-8"
    )
    # A lower-case control under another name, so a case-insensitive volume keeps both.
    (tl / "loaded.rpy").write_text(
        f'translate french strings:\n    old "{LOADED}"\n    new "{LOADED}"\n', encoding="utf-8"
    )
    return root


def test_scans_report_only_the_scripts_renpy_loads(named_project: Path) -> None:
    loaded = ["game/script.rpy", "game/tl/french/loaded.rpy"]
    assert [item["file"] for item in scan_project(str(named_project))["files"]] == loaded
    assert find_references(named_project, UNLOADED)["occurrences"] == []
    assert [item["file"] for item in find_references(named_project, "visible")["occurrences"]] == ["game/script.rpy"]
    strings = json.dumps(list_translation_strings(named_project, "french"))
    assert UNLOADED not in strings and LOADED in strings
    assert _list_script_files(named_project)["files"] == loaded
    assert [Path(entry[0]).as_posix() for entry in _story_map_signature(named_project)[0]] == loaded


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions that bind")
def test_the_dashboard_script_list_skips_an_unreadable_folder(named_project: Path) -> None:
    """pathlib's rglob skipped it too (3.11 drops PermissionError, 3.12+ any OSError)."""
    locked = named_project / "game" / "locked"
    locked.mkdir()
    (locked / "hidden.rpy").write_text("label hidden:\n    return\n", encoding="utf-8")
    locked.chmod(0)
    try:
        assert _list_script_files(named_project) == {
            "ok": True,
            "files": ["game/script.rpy", "game/tl/french/loaded.rpy"],
        }
    finally:
        locked.chmod(0o700)
