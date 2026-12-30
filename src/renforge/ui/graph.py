from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from ..dump import run_native_dump, normalize_definitions
from ..navigation import resolve_warp_target
from ..project import RenpyProject
from ..sdk import PROJECT_FILE, dual_build_runs_python3, resolve_supported_sdk
from ..scanner import scan_project
from ..util.files import SCRIPT_SUFFIX, game_scan_root, is_link, read_text_nofollow, resolved_inside, scan_stat, walk_project


_STORY_MAP_CACHE: dict[Path, tuple[tuple[Any, ...], dict[str, Any]]] = {}


def _normalize_autopilot(project_root: Path) -> dict:
    path = project_root / ".renforge" / "autopilot.json"
    if not path.exists():
        return {}

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}

    return payload if isinstance(payload, dict) else {}


def _label_node_id(name: str) -> str:
    return f"label:{name}"


def resolve_game_file_path(
    project_root: str | Path,
    requested_path: str,
    *,
    max_bytes: int = 200_000,
) -> dict[str, Any]:
    root = Path(project_root).expanduser().resolve()
    game_root = root / "game"

    if not isinstance(requested_path, str) or not requested_path.strip():
        return {"ok": False, "error": "path is required"}

    original = Path(requested_path)
    if original.is_absolute():
        return {"ok": False, "error": "path must be relative to game/"}

    normalized = requested_path.replace("\\", "/").lstrip("/")
    if normalized.startswith("game/"):
        normalized = normalized[len("game/") :]
    elif normalized == "game":
        return {"ok": False, "error": "path is required to point to a file inside game/"}

    # The path names a file under game/; links in it are followed only as
    # the project scans follow them: to a file inside game/, and a link at
    # the leaf only to a script. The path checked is the path read.
    candidate = Path(os.path.normpath(game_root / normalized))
    if not candidate.is_relative_to(game_root):
        return {"ok": False, "error": "path must be inside game/"}
    # Nor through a game/ that is the project root or lies in RenForge's state.
    game_real = game_scan_root(game_root, root)
    if game_real is None:
        return {"ok": False, "error": "path must be inside game/"}
    try:
        target = candidate.resolve()
        leaf_is_link = is_link(candidate)
    except (OSError, RuntimeError) as exc:
        return {"ok": False, "error": f"invalid path: {type(exc).__name__}: {exc}"}
    if (
        not resolved_inside(target, game_real)
        or (leaf_is_link and not target.name.endswith(SCRIPT_SUFFIX))
    ):
        return {"ok": False, "error": "path must be inside game/"}

    if not target.is_file():
        return {"ok": False, "error": f"path does not point to a file: {target}"}

    try:
        size = target.stat().st_size
    except Exception as exc:
        return {"ok": False, "error": f"cannot stat file: {type(exc).__name__}: {exc}"}

    if size > max_bytes:
        return {"ok": False, "error": f"file is too large ({size} bytes > {max_bytes})"}

    try:
        # Pin the resolved directories and refuse a replacement link at any level.
        text = read_text_nofollow(target, errors="replace")
    except Exception as exc:
        return {"ok": False, "error": f"cannot read file: {type(exc).__name__}: {exc}"}

    return {
        "ok": True,
        "path": f"game/{normalized}",
        "text": text,
    }


# What decides which engine the dump runs on (or whether it is refused), so a
# corrected pin or an updated engine rebuilds a map cached without the dump.
_ENGINE_INPUTS: tuple[tuple[str, ...], ...] = (
    (PROJECT_FILE,),
    ("renpy", "vc_version.py"),
    ("renpy", "__init__.py"),
    ("game", "script_version.txt"),
)


def _entry_signature(path: Path, *, follow_links: bool = False) -> tuple[int, int, int, int]:
    """``(mtime_ns, size, st_dev, st_ino)`` of the entry *path* itself, or zeros when
    it is missing: a file replaced by another of the same size and time, or a
    link retargeted, changes it, as for the game scripts. ``follow_links`` signs
    the file a link leads to, for an input whose reader follows it."""
    try:
        stats = path.stat() if follow_links else path.lstat()
    except OSError:
        return (0, 0, 0, 0)
    return (stats.st_mtime_ns, stats.st_size, stats.st_dev, stats.st_ino)


def _story_map_signature(
    project_root: Path,
) -> tuple[tuple[Any, ...], tuple[int, int, int, int], tuple[Any, ...]]:
    """What the cached story map depends on: the scripts, autopilot coverage, and the engine-version files and runtimes."""
    game_root = project_root / "game"
    entries: list[tuple[str, int, int, int, int]] = []
    # A game/ link that leads out of the project, or to RenForge's state, would list another tree.
    game_real = game_scan_root(game_root, project_root)
    if game_root.exists() and game_real is not None:
        scripts = (Path(folder) / name for folder, _dirs, names in walk_project(game_root, game_real) for name in names)
        for file_path in sorted(path for path in scripts if path.name.endswith(".rpy")):
            stats = scan_stat(file_path, game_real)
            if stats is None:
                continue
            try:
                relative = str(file_path.relative_to(project_root))
            except ValueError:
                continue
            # The file's identity too: a link (or game/ itself) moved to another
            # file with the same size and time must not reuse the cached map.
            entries.append((relative, stats.st_mtime_ns, stats.st_size, stats.st_dev, stats.st_ino))

    # Autopilot writes and the map reads this file through a link, so its target is signed.
    autopilot_signature = _entry_signature(project_root / ".renforge" / "autopilot.json", follow_links=True)
    # lib/ (or, without it, the compiled engine) only decides which engine of
    # a dual build runs: the decision is kept, not the folder's names.
    engine_signature = (*(_entry_signature(project_root.joinpath(*parts)) for parts in _ENGINE_INPUTS),
                        dual_build_runs_python3(project_root))
    return (tuple(entries), autopilot_signature, engine_signature)


def build_story_map(project_root: str) -> dict:
    """The dashboard's label graph: the static scan, with label locations from Ren'Py's JSON dump when it runs.

    The dump is skipped (and nothing downloaded) for a game or SDK older than
    Ren'Py 8.0, or when it fails; the map then rests on the scan alone.
    """
    root = Path(project_root).expanduser().resolve()
    if not root.is_dir():
        return {"ok": False, "error": f"Project root does not exist: {root}", "nodes": [], "edges": []}

    signature = _story_map_signature(root)
    cached = _STORY_MAP_CACHE.get(root)
    if cached is not None and cached[0] == signature:
        return copy.deepcopy(cached[1])

    index = scan_project(str(root))
    nodes: list[dict] = []
    edges: list[dict] = []

    labels = {label["name"]: label for label in index.get("labels", []) if label.get("name")}
    discovered = set(labels.keys())
    autopilot = _normalize_autopilot(root)
    covered = set(autopilot.get("labels_covered", []))

    native_locations: dict[str, dict] = {}
    try:
        project = RenpyProject(root)
        # A game older than Ren'Py 8.0 is refused (and the map built from the
        # scan alone) before any SDK download.
        sdk = resolve_supported_sdk(project_root=project.abs_root)
        raw_dump = run_native_dump(sdk, project)
        for definition in normalize_definitions(raw_dump):
            if definition.get("kind") == "label" and definition.get("name"):
                native_locations[definition["name"]] = definition
    except Exception:
        native_locations = {}

    for name, item in labels.items():
        node_data = {
            "label": name,
            "type": "label",
            "covered": name in covered,
            "name": name,
        }
        if item.get("file"):
            node_data["file"] = item.get("file")
        if item.get("line"):
            node_data["line"] = item.get("line")

        node = {
            "id": _label_node_id(name),
            "label": name,
            "data": node_data,
        }
        native = native_locations.get(name)
        if native:
            if native.get("file"):
                node["data"]["file"] = native.get("file")
            if native.get("line"):
                node["data"]["line"] = native.get("line")
        nodes.append(node)

    for edge in index.get("graph", {}).get("edges", []):
        source = edge.get("source") or "_entry"
        target = edge.get("target")

        if target and target not in discovered and edge.get("kind") in {"jump", "call"}:
            discovered.add(target)
            edge_type = edge.get("kind") or "jump"
            discovered_data = {
                "label": target,
                "type": edge_type,
                "covered": False,
                "name": target,
            }
            nodes.append(
                {
                    "id": _label_node_id(target),
                    "label": target,
                    "data": discovered_data,
                }
            )

        edge_type = edge.get("kind") or "jump"
        edges.append(
            {
                "id": f"{source}:{edge.get('kind')}:{target}:{edge.get('line', 0)}",
                "source": _label_node_id(source) if source else _label_node_id("_entry"),
                "target": _label_node_id(target) if target else _label_node_id("_entry"),
                "label": str(edge_type),
                "type": edge_type,
            }
        )

    payload = {
        "ok": True,
        "project": str(root),
        "nodes": nodes,
        "edges": edges,
        "autopilot": autopilot,
        "coverage": {"covered": sorted(covered), "total": len(nodes)},
    }
    return _cache_story_map(root, signature, payload)


def _cache_story_map(project_root: Path, signature: tuple[Any, ...], payload: dict[str, Any]) -> dict[str, Any]:
    _STORY_MAP_CACHE[project_root] = (signature, copy.deepcopy(payload))
    return copy.deepcopy(payload)
