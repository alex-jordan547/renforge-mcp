"""A game folder is untrusted: a link in it must not make RenForge read and
report files elsewhere on the machine.

Every project scan is covered: ``renforge_scan_project`` (``scan_project``),
``renforge_assets`` (``analyze_assets``), ``renforge_find_references``
(``find_references``), the dashboard's translation strings, script list and
story-map signature.
"""

from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from renforge import scanner
from renforge.assets import analyze_assets
from renforge.save_isolation import parse_save_directory
from renforge.scanner import scan_project
from renforge.symbols import find_references
from renforge.translation import list_languages, list_translation_strings
from renforge.ui.graph import _story_map_signature, resolve_game_file_path
from renforge.ui import server as ui_server
from renforge.ui.server import _list_script_files
from renforge.util import files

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
    assert _list_script_files(root)["files"] == ["game/script.rpy"]
    assert [Path(entry[0]).as_posix() for entry in _story_map_signature(root)[0]] == ["game/script.rpy"]
    assert resolve_game_file_path(root, "game/notes.rpy")["ok"] is False


# --- a game/ folder that is a link ------------------------------------------


def _linked_game(tmp_path: Path, target: Path) -> Path:
    """A project whose game/ is a link (a junction on Windows) to *target*, which holds script.rpy."""
    target.mkdir(parents=True)
    (target / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    _link_folder(root / "game", target)
    return root


# Each scan, run on a project whose game/ is a link that stays inside it.
_SCANS_OF_A_LINKED_GAME = {
    "scan_project": lambda root: [item["file"] for item in scan_project(str(root))["files"]]
    == ["game/script.rpy", "game/tl/french/strings.rpy"],
    "find_references": lambda root: len(find_references(root, "start")["occurrences"]) == 1,
    "analyze_assets": lambda root: analyze_assets(root)["asset_files"] == ["picture.png"],
    "list_languages": lambda root: list_languages(root) == ["french"],
    "list_translation_strings": lambda root: [row["tr"] for row in list_translation_strings(root, "french")]
    == ["Bonjour"],
    "_list_script_files": lambda root: _list_script_files(root)["files"]
    == ["game/script.rpy", "game/tl/french/strings.rpy"],
    "_story_map_signature": lambda root: [Path(entry[0]).as_posix() for entry in _story_map_signature(root)[0]]
    == ["game/script.rpy", "game/tl/french/strings.rpy"],
    "resolve_game_file_path": lambda root: resolve_game_file_path(root, "game/script.rpy")["ok"] is True,
    "parse_save_directory": lambda root: parse_save_directory(root) == "linked-1",
}


@pytest.mark.parametrize("scan", sorted(_SCANS_OF_A_LINKED_GAME))
def test_every_scan_reads_a_game_folder_linked_inside_the_project(tmp_path: Path, scan: str) -> None:
    """The scan root itself may be a link that stays inside the project; every scan reads through it."""
    target = tmp_path / "project" / "src_game"
    root = _linked_game(tmp_path, target)
    (target / "script.rpy").write_text(
        'define config.save_directory = "linked-1"\nlabel start:\n    return\n', encoding="utf-8"
    )
    (target / "picture.png").write_bytes(b"")
    (target / "tl" / "french").mkdir(parents=True)
    (target / "tl" / "french" / "strings.rpy").write_text(
        'translate french strings:\n    old "Hello"\n    new "Bonjour"\n', encoding="utf-8"
    )
    assert _SCANS_OF_A_LINKED_GAME[scan](root)


def test_a_game_folder_linked_out_of_the_project_is_refused_by_every_scan(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    root = _linked_game(tmp_path, outside)
    _outside_tree(outside / "tl" / "french")

    assert scan_project(str(root))["files"] == []
    assert find_references(root, "start")["occurrences"] == []
    assert "error" in analyze_assets(root)
    assert list_translation_strings(root, "french") == []
    assert list_languages(root) == []
    assert _list_script_files(root)["files"] == []
    assert resolve_game_file_path(root, "game/script.rpy")["ok"] is False
    assert _story_map_signature(root)[0] == ()


# --- a linked folder under game/ (junctions included) -----------------------


@pytest.fixture
def junction_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Real folders named ``junction`` that util.files reports as links leading out of the project.

    A Windows junction is not a symlink, and os.walk and pathlib may enter
    one depending on the Python version. Marking real folders through
    is_link and resolves_inside, the checks walk_project makes, runs that
    case on every platform.
    """
    root = tmp_path / "project"
    game = _game(root)
    _outside_tree(game / "junction")
    _outside_tree(game / "tl" / "french" / "junction")
    real_is_link, real_inside = files.is_link, files.resolves_inside
    monkeypatch.setattr(files, "is_link", lambda path: Path(path).name == "junction" or real_is_link(path))
    monkeypatch.setattr(
        files, "resolves_inside", lambda path, root: Path(path).name != "junction" and real_inside(path, root)
    )
    return root


def test_walk_project_prunes_linked_folders_that_lead_out(junction_project: Path) -> None:
    walked = files.walk_project(junction_project / "game", junction_project)
    seen = [Path(folder).name for folder, _dirs, _files in walked]
    assert "junction" not in seen and "french" in seen


def test_scans_do_not_walk_into_a_linked_folder_that_leads_out(junction_project: Path) -> None:
    _assert_no_scan_reports(junction_project, scripts=["game/script.rpy"])
    assert not any("junction" in name for name in analyze_assets(junction_project)["asset_files"])


def test_walk_project_prunes_a_folder_whose_link_state_cannot_be_read(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "unreadable").mkdir()
    real = files.is_link

    def refuse(path):
        if Path(path).name == "unreadable":
            raise PermissionError("cannot read attributes")
        return real(path)

    monkeypatch.setattr(files, "is_link", refuse)
    assert [dirs for _root, dirs, _files in files.walk_project(tmp_path, tmp_path)] == [[]]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions that root bypasses")
def test_walk_project_prunes_a_folder_it_may_list_but_not_search(tmp_path: Path) -> None:
    """Read without search permission: the child's name is listed but lstat fails; the walk goes on."""
    (tmp_path / "a_readable").mkdir()
    (tmp_path / "a_readable" / "kept.rpy").write_text("", encoding="utf-8")
    listed_only = tmp_path / "listed_only"
    (listed_only / "child").mkdir(parents=True)
    listed_only.chmod(0o600)
    try:
        walked = {Path(root).name: sorted(names) for root, _dirs, names in files.walk_project(tmp_path, tmp_path)}
    finally:
        listed_only.chmod(0o700)
    assert walked["a_readable"] == ["kept.rpy"]
    assert "child" not in walked


# Windows reparse tags: a name surrogate (symlink, junction, WSL symlink)
# redirects; a cloud-file placeholder (OneDrive Files On-Demand), a
# deduplicated file or an AF_UNIX socket does not. An unreadable tag counts
# as a link.
_REPARSE_TAGS = [
    (0xA000000C, True),
    (0xA0000003, True),
    (0xA000001D, True),
    (0, True),
    (0x9000601A, False),
    (0x80000013, False),
    (0x80000023, False),
]
_REPARSE_IDS = ["symlink", "junction", "wsl-symlink", "unreadable-tag", "cloud", "dedup", "af-unix"]


def _fake_reparse(monkeypatch, name: str, tag: int) -> None:
    """Make util.files see the folder *name* as a Windows reparse point with *tag*."""
    real_lstat = files._lstat

    def lstat(path):
        st = real_lstat(path)
        if Path(path).name != name:
            return st
        # FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT
        return SimpleNamespace(st_mode=st.st_mode, st_file_attributes=0x410, st_reparse_tag=tag)

    monkeypatch.setattr(files, "_windows", lambda: True)
    monkeypatch.setattr(files, "_lstat", lstat)


@pytest.mark.parametrize(("tag", "link"), _REPARSE_TAGS, ids=_REPARSE_IDS)
def test_is_link_counts_only_name_surrogate_reparse_points(tmp_path: Path, monkeypatch, tag: int, link: bool) -> None:
    (tmp_path / "synced").mkdir()
    _fake_reparse(monkeypatch, "synced", tag)
    assert files.is_link(tmp_path / "synced") is link


@pytest.mark.parametrize(("tag", "link"), _REPARSE_TAGS, ids=_REPARSE_IDS)
def test_walk_project_checks_where_a_reparse_folder_leads_only_when_it_is_a_link(
    tmp_path: Path, monkeypatch, tag: int, link: bool
) -> None:
    """A link is resolved and must stay inside game/; any other folder lies inside its parent."""
    root = tmp_path / "project"
    game = _game(root)
    for name in ("synced", "leaving"):
        (game / name).mkdir()
        (game / name / "chapter.rpy").write_text("label chapter:\n    return\n", encoding="utf-8")
    _fake_reparse(monkeypatch, "synced", tag)
    _fake_reparse(monkeypatch, "leaving", tag)
    real_inside = files.resolves_inside
    # "leaving" stands for a folder whose target lies outside game/ if it redirects.
    monkeypatch.setattr(
        files, "resolves_inside", lambda path, tree: Path(path).name != "leaving" and real_inside(path, tree)
    )
    walked = [Path(folder).name for folder, _dirs, _names in files.walk_project(game)]
    assert "synced" in walked
    assert ("leaving" in walked) is not link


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


def test_folder_links_inside_game_and_link_loops_end(tmp_path: Path, monkeypatch) -> None:
    """On Windows real junctions, on POSIX symlinks: links inside game/ are walked, loops end."""
    root = tmp_path / "project"
    game = _game(root)
    for folder, name in (("parts", "x.rpy"), ("m1", "a.rpy"), ("m2", "b.rpy")):
        (game / folder).mkdir()
        (game / folder / name).write_text(f"label {folder}_label:\n    return\n", encoding="utf-8")
    _link_folder(game / "alias", game / "parts")
    _link_folder(game / "parts" / "back", game)  # back to an ancestor
    _link_folder(game / "m1" / "to2", game / "m2")  # mutual links
    _link_folder(game / "m2" / "to1", game / "m1")
    # Fail, rather than hang, if a loop is walked.
    real_walk = files.walk_project

    def bounded_walk(*args, **kwargs):
        for count, entry in enumerate(real_walk(*args, **kwargs)):
            assert count < 50, "the walk did not end"
            yield entry

    monkeypatch.setattr(scanner, "walk_project", bounded_walk)
    monkeypatch.setattr(ui_server, "walk_project", bounded_walk)

    listed = [item["file"] for item in scan_project(str(root))["files"]]
    assert {"game/script.rpy", "game/parts/x.rpy", "game/m1/a.rpy", "game/m2/b.rpy"} <= set(listed)
    # Each script once directly, at most once more through a link; never through a loop.
    assert len(listed) <= 6, listed
    assert not any("/back/" in path or ("to1" in path and "to2" in path) for path in listed), listed
    assert set(_list_script_files(root)["files"]) == set(listed)


def test_walk_project_does_not_enter_a_link_to_an_ancestor_of_its_top(tmp_path: Path) -> None:
    """Walking game/tl/french inside game/: a link up to game/ would walk the language again."""
    game = _game(tmp_path / "project")
    french = game / "tl" / "french"
    french.mkdir(parents=True)
    _link_folder(french / "up", game)
    walked = [Path(folder).name for folder, _dirs, _names in files.walk_project(french, game)]
    assert walked == ["french"]


def test_a_tl_folder_linked_elsewhere_in_the_project_is_not_read(tmp_path: Path) -> None:
    root = tmp_path / "project"
    game = _game(root)
    _outside_tree(root / "shared_tl" / "french")
    _link_folder(game / "tl", root / "shared_tl")

    assert list_languages(root) == []
    assert list_translation_strings(root, "french") == []


def test_a_link_swapped_after_the_check_is_not_read(tmp_path: Path, monkeypatch) -> None:
    """The path checked is the path read: a link swapped between check and read changes nothing."""
    root = tmp_path / "project"
    game = _game(root)
    (game / "lib").mkdir()
    (game / "lib" / "real.rpy").write_text("label real_label:\n    return\n", encoding="utf-8")
    outside = _outside_tree(tmp_path / "outside")
    race = game / "race.rpy"
    try:
        race.symlink_to(game / "lib" / "real.rpy")
    except OSError:
        pytest.skip("symlinks are not available")
    checked = files.scan_target

    def check_then_swap(path, tree, **kwargs):
        result = checked(path, tree, **kwargs)
        if Path(path).name == "race.rpy":
            race.unlink()
            race.symlink_to(outside / "other.rpy")
        return result

    monkeypatch.setattr(files, "scan_target", check_then_swap)
    text = files.read_project_text(race, game.resolve())
    assert "real_label" in text and SECRET not in text


@needs_symlinks
def test_dangling_and_looping_links_are_not_listed(tmp_path: Path) -> None:
    root = tmp_path / "project"
    game = _game(root)
    (game / "dangling.rpy").symlink_to(game / "lib" / "nope.rpy")
    (game / "loop1.rpy").symlink_to(game / "loop2.rpy")
    (game / "loop2.rpy").symlink_to(game / "loop1.rpy")
    scripts = ["game/script.rpy"]
    assert [item["file"] for item in scan_project(str(root))["files"]] == scripts
    assert _list_script_files(root)["files"] == scripts
    assert [Path(entry[0]).as_posix() for entry in _story_map_signature(root)[0]] == scripts


def test_scans_do_not_walk_into_a_real_linked_folder_that_leads_out(tmp_path: Path) -> None:
    """On Windows a real junction, on POSIX a real symlink, under game/ and game/tl/<language>/."""
    root = tmp_path / "project"
    game = _game(root)
    outside = _outside_tree(tmp_path / "outside")
    (game / "tl" / "french").mkdir(parents=True)
    _link_folder(game / "junction", outside)
    _link_folder(game / "tl" / "french" / "junction", outside)
    assert files.is_link(game / "junction")

    seen = [Path(folder).name for folder, _dirs, _names in files.walk_project(game, root)]
    assert "junction" not in seen and "french" in seen
    _assert_no_scan_reports(root, scripts=["game/script.rpy"])


def test_a_language_folder_linked_out_of_the_project_is_not_read(tmp_path: Path) -> None:
    root = tmp_path / "project"
    game = _game(root)
    (game / "tl").mkdir()
    _link_folder(game / "tl" / "french", _outside_tree(tmp_path / "outside"))

    assert list_translation_strings(root, "french") == []
    assert list_languages(root) == []
    _assert_no_scan_reports(root, scripts=["game/script.rpy"])


# --- links that stay inside game/ -------------------------------------------


@needs_symlinks
def test_a_link_is_followed_only_to_a_script_inside_game(tmp_path: Path) -> None:
    """Ren'Py loads a linked script wherever it points; the scans follow one only inside game/."""
    root = tmp_path / "project"
    game = _game(root)
    (game / "script.rpy").write_text("label start:\n    jump common\n", encoding="utf-8")
    (game / "lib").mkdir()
    (game / "lib" / "common_impl.rpy").write_text("label common:\n    return\n", encoding="utf-8")
    (game / "common.rpy").symlink_to(Path("lib") / "common_impl.rpy")
    # Not followed: RenForge's own state, another project file, a non-script in game/.
    for folder, name in ((root / ".renforge", "state.rpy"), (root / "shared", "other.rpy"), (game / "lib", "notes.txt")):
        folder.mkdir(exist_ok=True)
        (folder / name).write_text(f"label leaked:\n    $ {SECRET} = 1\n    show {SECRET}\n", encoding="utf-8")
    (game / "state.rpy").symlink_to(root / ".renforge" / "state.rpy")
    # Nor a translation file or language folder that leads out of game/.
    (game / "tl" / "french").mkdir(parents=True)
    (root / ".renforge" / "tl.rpy").write_text(
        f'translate french strings:\n    old "{SECRET}"\n    new "x"\n', encoding="utf-8"
    )
    (game / "tl" / "french" / "linked.rpy").symlink_to(root / ".renforge" / "tl.rpy")
    (root / "shared" / "spanish").mkdir(parents=True)
    (game / "tl" / "spanish").symlink_to(root / "shared" / "spanish", target_is_directory=True)
    (game / "other.rpy").symlink_to(root / "shared" / "other.rpy")
    (game / "notes.rpy").symlink_to(game / "lib" / "notes.txt")
    # A link back to game/ or to the project root is not walked.
    (game / "back").symlink_to(game, target_is_directory=True)
    (game / "up").symlink_to(root, target_is_directory=True)
    scripts = ["game/common.rpy", "game/lib/common_impl.rpy", "game/script.rpy"]

    assert list_translation_strings(root, "french") == []
    assert list_languages(root) == ["french"]
    scanned = scan_project(str(root))
    assert SECRET not in json.dumps(scanned) and "leaked" not in json.dumps(scanned)
    assert sorted(item["file"] for item in scanned["files"]) == scripts
    assert scanned["unresolved_targets"] == []
    assert find_references(root, SECRET)["occurrences"] == []
    assert {item["file"] for item in find_references(root, "common")["occurrences"]} == set(scripts)
    assert SECRET not in json.dumps(analyze_assets(root))
    assert _list_script_files(root)["files"] == scripts
    assert sorted(Path(entry[0]).as_posix() for entry in _story_map_signature(root)[0]) == scripts
    for script in scripts:
        assert resolve_game_file_path(root, script)["ok"] is True, script
    for script in ("game/state.rpy", "game/other.rpy", "game/notes.rpy"):
        assert resolve_game_file_path(root, script)["ok"] is False, script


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
    (game / "Other.RPY").write_text(
        f'define config.save_directory = "unloaded-1"\nlabel unloaded:\n    $ {UNLOADED} = 1\n', encoding="utf-8"
    )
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
    assert parse_save_directory(named_project) is None


def test_the_save_folder_lookup_reads_only_the_scripts_renpy_loads(tmp_path: Path, monkeypatch) -> None:
    """Stand-in for Windows: glob matching ``*.rpy`` case-insensitively, as pathlib does there."""
    game = _game(tmp_path / "project")
    (game / "OPTIONS.RPY").write_text('define config.save_directory = "unloaded-1"\n', encoding="utf-8")
    (game / "Other.RPY").write_text('define config.save_directory = "unloaded-2"\n', encoding="utf-8")
    (game / "zz.rpy").write_text('define config.save_directory = "loaded-1"\n', encoding="utf-8")

    def glob_ignoring_case(self, pattern):
        return (path for path in self.iterdir() if fnmatch.fnmatch(path.name.lower(), pattern.lower()))

    monkeypatch.setattr(Path, "glob", glob_ignoring_case)
    assert parse_save_directory(game.parent) == "loaded-1"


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


# --- a game/ that is the project root or lies in RenForge's state -----------


@pytest.mark.parametrize("target", ["", ".renforge", ".renforge/game"], ids=["root", "state", "in-state"])
def test_a_game_folder_linked_to_the_project_root_or_renforge_state_is_refused(tmp_path: Path, target: str) -> None:
    """Inside the project, but a scan or the file view would read RenForge's own state as game/ files."""
    root = tmp_path / "project"
    root.mkdir()
    _outside_tree(root / ".renforge")
    (root / ".renforge" / "options.rpy").write_text('define config.save_directory = "state-1"\n', encoding="utf-8")
    (root / ".renforge" / "tl" / "french").mkdir(parents=True)
    (root / ".renforge" / "tl" / "french" / "strings.rpy").write_text(
        f'translate french strings:\n    old "{SECRET}"\n    new "{SECRET}"\n', encoding="utf-8"
    )
    real = root.joinpath(*Path(target).parts)
    real.mkdir(parents=True, exist_ok=True)
    (real / "notes.rpy").write_text(f"label leaked:\n    $ {SECRET} = 1\n", encoding="utf-8")
    _link_folder(root / "game", real)
    state_file = Path(".renforge" if target == "" else ".", "other.rpy").as_posix()

    assert scan_project(str(root))["files"] == []
    assert find_references(root, SECRET)["occurrences"] == []
    assert "error" in analyze_assets(root)
    assert list_languages(root) == []
    assert list_translation_strings(root, "french") == []
    assert _list_script_files(root)["files"] == []
    assert _story_map_signature(root)[0] == ()
    assert parse_save_directory(root) is None
    for path in (state_file, "notes.rpy"):
        assert resolve_game_file_path(root, f"game/{path}")["ok"] is False, path


@needs_symlinks
def test_assets_list_a_linked_file_only_when_the_scans_would_follow_it(tmp_path: Path) -> None:
    """A link out of game/, a dangling link and a loop are not assets; a link inside game/ is."""
    root = tmp_path / "project"
    game = _game(root)
    outside = _outside_tree(tmp_path / "outside")
    (game / "real.png").write_bytes(b"")
    (game / "alias.png").symlink_to(game / "real.png")
    (game / "leak.png").symlink_to(outside / f"{SECRET}.png")
    (game / "gone.png").symlink_to(game / "nope.png")
    (game / "loop1.png").symlink_to(game / "loop2.png")
    (game / "loop2.png").symlink_to(game / "loop1.png")
    (game / "script.rpy").write_text('label start:\n    play sound "gone.png"\n', encoding="utf-8")

    result = analyze_assets(root)
    assert result["asset_files"] == ["alias.png", "real.png"]
    assert result["missing_files"] == ["gone.png"]


def test_the_story_map_signature_changes_when_a_game_link_is_retargeted(tmp_path: Path) -> None:
    """Same names, sizes and times behind a game/ link moved to another folder: the cached map is stale."""
    root = tmp_path / "project"
    for folder, label in (("first", "aaa"), ("second", "bbb")):
        (root / folder).mkdir(parents=True)
        script = root / folder / "script.rpy"
        script.write_text(f"label {label}:\n    return\n", encoding="utf-8")
        os.utime(script, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    _link_folder(root / "game", root / "first")
    before = _story_map_signature(root)

    if sys.platform == "win32":
        os.rmdir(root / "game")  # removes the junction, not its target
    else:
        (root / "game").unlink()
    _link_folder(root / "game", root / "second")
    assert _story_map_signature(root) != before


@needs_symlinks
def test_the_story_map_signature_changes_when_a_script_link_is_retargeted(tmp_path: Path) -> None:
    root = tmp_path / "project"
    game = _game(root)
    for name, label in (("a.rpy", "aaa"), ("b.rpy", "bbb")):
        (game / "lib").mkdir(exist_ok=True)
        (game / "lib" / name).write_text(f"label {label}:\n    return\n", encoding="utf-8")
        os.utime(game / "lib" / name, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    (game / "common.rpy").symlink_to(game / "lib" / "a.rpy")
    before = _story_map_signature(root)

    (game / "common.rpy").unlink()
    (game / "common.rpy").symlink_to(game / "lib" / "b.rpy")
    assert _story_map_signature(root) != before


@pytest.mark.parametrize("spelled", [".RENFORGE", ".RenForge/game"])
def test_a_game_folder_spelling_renforge_state_in_other_case_is_refused(
    tmp_path: Path, monkeypatch, spelled: str
) -> None:
    """Stand-in for a case-insensitive volume (macOS, Windows): ``.RENFORGE`` is the state folder there.

    The link target is spelled in other case, which resolves to a path that
    is not string-relative to ``.renforge``; the folder's identity is checked.
    """
    root = tmp_path / "project"
    (root / ".renforge" / "game").mkdir(parents=True)
    _link_folder(root / "game", root.joinpath(*Path(spelled).parts))
    real_id = files._folder_id

    def id_ignoring_state_case(path: Path):
        parts = [".renforge" if part.casefold() == ".renforge" else part for part in Path(path).parts]
        return real_id(Path(*parts))

    monkeypatch.setattr(files, "_folder_id", id_ignoring_state_case)
    assert files.game_scan_root(root / "game", root) is None


# --- each folder is walked once ---------------------------------------------


def test_walk_project_walks_each_real_folder_once(tmp_path: Path) -> None:
    """Links to folders inside game/ add no work: each real folder is walked once, under its own path.

    A link to a nested folder is listed with its parent, before the parent
    is walked, so without the rule both the link and the plain path walked
    it; a chain of links to ever deeper folders walked the deepest one once
    per link.
    """
    game = _game(tmp_path / "project")
    chain = game.joinpath(*(f"d{i}" for i in range(8)))
    chain.mkdir(parents=True)
    for index in range(50):
        (chain / f"s{index}.rpy").write_text("label x:\n", encoding="utf-8")
    folder = game
    for depth in range(8):
        folder = folder / f"d{depth}"
        _link_folder(game / f"l{depth}", folder)
    for sibling in range(4):
        (game / f"a{sibling}" / "b").mkdir(parents=True)
        (game / f"a{sibling}" / "b" / "s.rpy").write_text("label y:\n", encoding="utf-8")
        _link_folder(game / f"link{sibling}", game / f"a{sibling}" / "b")

    walked = [(Path(folder), names) for folder, _dirs, names in files.walk_project(game, game)]
    folders = [path.relative_to(game).as_posix() for path, _names in walked]
    assert len(folders) == len(set(folders)) == 1 + 8 + 4 * 2, folders
    assert not any(part.startswith("l") for path in folders for part in path.split("/")), folders
    assert sum(len(names) for _path, names in walked) == 1 + 50 + 4


@pytest.mark.parametrize("reverse", [False, True], ids=["sub-first", "shared-first"])
def test_a_link_to_a_folder_holding_another_links_target_is_still_walked(
    tmp_path: Path, monkeypatch, reverse: bool
) -> None:
    """tl/french/a leads to shared/sub and tl/french/b to shared: in either order, all of shared is read once."""
    root = tmp_path / "project"
    game = _game(root)
    shared = game / "shared"
    (shared / "sub").mkdir(parents=True)
    (shared / "other.rpy").write_text('translate french other_line:\n    e "Bonjour"\n', encoding="utf-8")
    (shared / "sub" / "inner.rpy").write_text('translate french inner_line:\n    e "Salut"\n', encoding="utf-8")
    french = game / "tl" / "french"
    french.mkdir(parents=True)
    _link_folder(french / "a", shared / "sub")
    _link_folder(french / "b", shared)
    real_walk = os.walk

    def ordered_walk(top, *args, **kwargs):
        for current, dirs, names in real_walk(top, *args, **kwargs):
            dirs.sort(reverse=reverse)  # in place: the links are seen in this order
            yield current, dirs, names

    monkeypatch.setattr(files.os, "walk", ordered_walk)
    ids = sorted(entry["id"] for entry in list_translation_strings(root, "french"))
    assert ids == ["inner_line", "other_line"]


def test_a_link_back_to_a_folder_holding_the_walk_is_still_a_loop(tmp_path: Path) -> None:
    game = _game(tmp_path / "project")
    french = game / "tl" / "french"
    french.mkdir(parents=True)
    _link_folder(french / "up", game / "tl")
    _link_folder(french / "top", game)
    walked = [Path(folder) for folder, _dirs, _names in files.walk_project(french, game.resolve())]
    assert walked == [french]


# --- review round: CodeRabbit -----------------------------------------------


def test_assets_say_a_refused_game_folder_is_refused_not_missing(tmp_path: Path) -> None:
    missing = tmp_path / "empty"
    missing.mkdir()
    assert "no game/ directory" in analyze_assets(missing)["error"]
    root = _linked_game(tmp_path, tmp_path / "outside")
    error = analyze_assets(root)["error"]
    assert "no game/ directory" not in error and "not scanned" in error


def test_the_save_folder_lookup_reads_options_rpy_first_in_any_case(tmp_path: Path, monkeypatch) -> None:
    """Stand-in for a case-insensitive volume: the literal options.rpy names Options.rpy there."""
    game = _game(tmp_path / "project")
    (game / "00_override.rpy").write_text('define config.save_directory = "override-1"\n', encoding="utf-8")
    (game / "Options.rpy").write_text('define config.save_directory = "options-1"\n', encoding="utf-8")
    real_lstat = os.lstat

    def lstat_ignoring_case(path, *args, **kwargs):
        if Path(path) == game / "options.rpy":
            path = game / "Options.rpy"
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat_ignoring_case)
    assert parse_save_directory(game.parent) == "options-1"


def test_the_save_folder_lookup_does_not_prefer_another_case_of_options_rpy(tmp_path: Path) -> None:
    """On a case-sensitive volume Options.rpy is not options.rpy: name order decides."""
    game = _game(tmp_path / "project")
    (game / "00_override.rpy").write_text('define config.save_directory = "override-1"\n', encoding="utf-8")
    (game / "Options.rpy").write_text('define config.save_directory = "options-1"\n', encoding="utf-8")
    if (game / "options.rpy").exists():
        pytest.skip("case-insensitive volume")
    assert parse_save_directory(game.parent) == "override-1"


def test_scan_project_does_not_hold_a_script_three_times_over(tmp_path: Path) -> None:
    """The lines are read from the checked file; the whole text and a StringIO copy are not kept too."""
    import tracemalloc

    game = _game(tmp_path / "project")
    line = "    $ x = " + "1" * 190 + "\n"
    (game / "script.rpy").write_text("label start:\n" + line * 20_000, encoding="utf-8")
    size = (game / "script.rpy").stat().st_size
    tracemalloc.start()
    try:
        assert scan_project(str(game.parent))["files"][0]["line_count"] == 20_001
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * size, (peak, size)  # about 2.3x; 5.2x with the text and a StringIO copy held too


def test_scan_project_counts_lines_as_readlines_does(tmp_path: Path) -> None:
    game = _game(tmp_path / "project")
    (game / "script.rpy").write_bytes(b"label start:\r\n    \"a\x0cb\"\r    \"c\xe2\x80\xa8d\"\n    return\n")
    assert scan_project(str(game.parent))["files"][0]["line_count"] == 4

@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions that root bypasses")
def test_find_references_fails_rather_than_skip_an_unreadable_script(tmp_path: Path) -> None:
    """Only a link the rule refuses is skipped; an unreadable script must not yield ``unused: true``."""
    game = _game(tmp_path / "project")
    (game / "defs.rpy").write_text("define lonely = 1\n", encoding="utf-8")
    locked = game / "uses.rpy"
    locked.write_text("label x:\n    $ y = lonely\n", encoding="utf-8")
    locked.chmod(0)
    try:
        with pytest.raises(OSError):
            find_references(game.parent, "lonely")
    finally:
        locked.chmod(0o600)

def test_walk_project_keeps_folders_that_path_equality_would_merge(tmp_path: Path, monkeypatch) -> None:
    """Stand-in, on any volume, for Windows ``Path`` equality merging ``Scenes`` and ``scenes``.

    The Path class here treats ``scenes-a`` and ``scenes-b`` as one name, as
    Windows Path treats names that differ only by case; real case-variant
    folders cannot exist on a case-insensitive volume.
    """

    def fold(path: object) -> str:
        return str(path).replace("scenes-b", "scenes-a")

    class MergingPath(type(Path())):
        def __eq__(self, other):
            return isinstance(other, Path) and fold(self) == fold(other)

        def __hash__(self):
            return hash(fold(self))

    game = _game(tmp_path / "project")
    for name in ("scenes-a", "scenes-b"):
        (game / name).mkdir()
        (game / name / f"{name}.rpy").write_text("label x:\n", encoding="utf-8")
    _link_folder(game / "alias", game / "scenes-b")
    monkeypatch.setattr(files, "Path", MergingPath)
    walked = sorted(Path(folder).name for folder, _dirs, _names in files.walk_project(game, game))
    assert walked == ["game", "scenes-a", "scenes-b"]


def _folds_case(folder: Path) -> bool:
    """Whether the volume holding *folder* treats names that differ only by case as one."""
    probe = folder / "case_probe"
    probe.mkdir()
    try:
        return (folder / "CASE_PROBE").exists()
    finally:
        probe.rmdir()


def test_walk_project_walks_real_folders_whose_names_differ_only_by_case(tmp_path: Path) -> None:
    if _folds_case(tmp_path):
        pytest.skip("this volume treats names that differ only by case as one")
    game = _game(tmp_path / "project")
    for name in ("Scenes", "scenes"):
        (game / name).mkdir()
        (game / name / f"{name}.rpy").write_text("label x:\n", encoding="utf-8")
    _link_folder(game / "alias", game / "scenes")
    walked = sorted(Path(folder).name for folder, _dirs, _names in files.walk_project(game, game))
    assert walked == ["Scenes", "game", "scenes"]


def test_find_references_fails_when_a_script_cannot_be_inspected(tmp_path: Path, monkeypatch) -> None:
    """An lstat error is not a link the rule refuses: the search fails rather than report ``unused: true``."""
    game = _game(tmp_path / "project")
    (game / "defs.rpy").write_text("define lonely = 1\n", encoding="utf-8")
    uses = game / "uses.rpy"
    uses.write_text("label x:\n    $ y = lonely\n", encoding="utf-8")
    real_lstat = files._lstat

    def failing_lstat(path):
        if Path(path).name == "uses.rpy":
            raise PermissionError(13, "access denied", str(path))
        return real_lstat(path)

    monkeypatch.setattr(files, "_lstat", failing_lstat)
    with pytest.raises(OSError):
        find_references(game.parent, "lonely")


@needs_symlinks
def test_find_references_still_skips_a_link_the_rule_refuses(tmp_path: Path) -> None:
    game = _game(tmp_path / "project")
    (game / "defs.rpy").write_text("define lonely = 1\n", encoding="utf-8")
    outside = _outside_tree(tmp_path / "outside")
    (game / "out.rpy").symlink_to(outside / "other.rpy")
    (game / "dangling.rpy").symlink_to(game / "nope.rpy")
    result = find_references(game.parent, "lonely")
    assert result["unused"] is True


def test_scan_and_dashboard_open_canonical_scripts_at_pinned_directories(tmp_path, monkeypatch):
    game = _game(tmp_path / "project")
    opened = []
    original = files.open_regular_at_nofollow

    def record(directory, name):
        opened.append((directory, name))
        return original(directory, name)

    monkeypatch.setattr(files, "open_regular_at_nofollow", record)
    assert scan_project(str(game.parent))["files"][0]["line_count"] == 3
    assert find_references(game.parent, "visible")["occurrences"]
    assert resolve_game_file_path(game.parent, "game/script.rpy")["ok"]
    assert opened == [(game.resolve(), "script.rpy")] * 3


def test_pinned_reader_requires_a_canonical_parent_but_scans_allow_internal_aliases(tmp_path):
    game = _game(tmp_path / "project").resolve()
    folder = game / "parts"
    folder.mkdir()
    (folder / "scene.rpy").write_text("label scene_one:\n", encoding="utf-8")
    _link_folder(game / "alias", folder)
    alias = game / "alias" / "scene.rpy"
    with pytest.raises(OSError):
        files.read_text_nofollow(alias)
    assert files.read_project_text(alias, game) == "label scene_one:\n"


@pytest.mark.parametrize("same_directory", [True, False])
def test_windows_case_variants_require_matching_directory_identity(monkeypatch, same_directory):
    from pathlib import PureWindowsPath

    root = PureWindowsPath("C:/project/game")
    file = PureWindowsPath("C:/project/GAME/script.rpy")

    def identity(folder):
        return (1, 10) if same_directory or folder.name == "game" else (1, 11)

    monkeypatch.setattr(files, "_folder_id", identity)
    assert files.resolved_inside(file, root) is same_directory


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFOs")
def test_scanner_omits_non_regular_scripts(tmp_path):
    game = _game(tmp_path / "project")
    os.mkfifo(game / "pipe.rpy")
    assert scan_project(str(game.parent))["files"] == [{"file": "game/script.rpy", "line_count": 3}]


@needs_symlinks
def test_find_references_reports_uninspectable_link_target(tmp_path, monkeypatch):
    game = _game(tmp_path / "project")
    alias = game / "alias.rpy"
    alias.symlink_to(game / "script.rpy")
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        if path.name == alias.name:
            raise PermissionError("cannot inspect script link")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(PermissionError, match="cannot inspect script link"):
        find_references(game.parent, "visible")
