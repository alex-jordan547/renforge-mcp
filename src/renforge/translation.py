"""Translation tools: list languages, generate translations, report completion.

Wraps Ren'Py's built-in translation CLI commands. Completion stats come from
``translate <language> --count``, which prints the number of missing dialogue
and string translations without writing files.
"""

from __future__ import annotations

import re
import ast
from pathlib import Path
from typing import Any

from .project import RenpyProject
from .save_isolation import renpy_tool_environment
from .sdk import RenpySdk
from .util.files import game_scan_root, read_project_text, resolves_inside, scan_target, walk_project
from .util.subprocess import run_command

_TL_DIR = "tl"
_RESERVED = {"None", "none"}
_COUNT_RE = re.compile(
    r"(?P<dialogue>\d+)\s+missing\s+dialogue\s+translations.*?(?P<strings>\d+)\s+missing\s+string\s+translations",
    re.IGNORECASE | re.DOTALL,
)
_QUOTED_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')
_NON_DIALOGUE_STATEMENTS = (
    "voice",
    "play",
    "stop",
    "queue",
    "show",
    "hide",
    "scene",
    "with",
    "window",
    "pause",
    "$",
)


def _quoted_text(line: str) -> str | None:
    match = _QUOTED_STRING_RE.search(line)
    if not match:
        return None
    try:
        value = ast.literal_eval(match.group(0))
    except (SyntaxError, ValueError):
        return match.group(0)[1:-1]
    return value if isinstance(value, str) else str(value)


def list_languages(project_path: str | Path) -> list[str]:
    """Return the translation languages present under ``game/tl/``.

    Only folders named as a language the translation tools accept
    (:func:`invalid_language`) are listed.
    """
    root = Path(project_path).expanduser().resolve()
    game = root / "game"
    tl = game / _TL_DIR
    # A link that leads out of the project (or to RenForge's state), or out of game/, would list another tree.
    game_real = game_scan_root(game, root)
    if not tl.is_dir() or game_real is None or not resolves_inside(tl, game):
        return []
    return sorted(
        d.name
        for d in tl.iterdir()
        if d.name not in _RESERVED
        and invalid_language(d.name) is None
        and scan_target(d, game_real, suffix=None) is not None
        and d.is_dir()
    )


def invalid_language(language: Any) -> dict[str, Any] | None:
    """Return an ``ok: false`` payload if ``language`` is not a Ren'Py language name, else None.

    A language name is a Python identifier (``french``; ``None`` means the
    untranslated game). Ren'Py joins it into ``game/tl/<language>/`` unchecked
    and writes there, so a ``/`` or ``..`` would leave the folder.
    """
    if isinstance(language, str) and language.isidentifier():
        return None
    return {
        "ok": False,
        "code": "LANGUAGE_INVALID",
        "language": language,
        "error": "language must be a Ren'Py language name (an identifier such as french)",
    }


def generate_translations(sdk: RenpySdk, project: RenpyProject, language: str, *, timeout: int = 180) -> dict[str, Any]:
    """Generate/update translation files for ``language`` (writes game/tl/<language>/)."""
    refused = invalid_language(language)
    if refused:
        return refused
    command = project.renpy_command(sdk, ("translate", language))
    with renpy_tool_environment() as env:
        result = run_command(command, timeout=timeout, env=env)
    ok = result.returncode == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "language": language,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    if ok:
        payload["files_touched"] = ["game/tl/%s" % language]
    return payload


def translation_stats(sdk: RenpySdk, project: RenpyProject, language: str, *, timeout: int = 180) -> dict[str, Any]:
    """Report missing dialogue/string counts for ``language`` (no files written)."""
    refused = invalid_language(language)
    if refused:
        return refused
    command = project.renpy_command(sdk, ("translate", language, "--count"))
    with renpy_tool_environment() as env:
        result = run_command(command, timeout=timeout, env=env)
    match = _COUNT_RE.search(result.stdout) or _COUNT_RE.search(result.stderr)
    stats: dict[str, Any] = {
        "ok": result.returncode == 0,
        "language": language,
    }
    if match:
        stats["missing_dialogue"] = int(match.group("dialogue"))
        stats["missing_strings"] = int(match.group("strings"))
    else:
        stats["missing_dialogue"] = None
        stats["missing_strings"] = None
        stats["raw"] = (result.stdout or result.stderr).strip()[:500]
    return stats


def export_dialogue(sdk: RenpySdk, project: RenpyProject, language: str = "None", *, timeout: int = 180) -> dict[str, Any]:
    """Export the game's dialogue as plain text."""
    refused = invalid_language(language)
    if refused:
        return refused
    command = project.renpy_command(sdk, ("dialogue", language, "--text"))
    with renpy_tool_environment() as env:
        result = run_command(command, timeout=timeout, env=env)
    ok = result.returncode == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "language": language,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    if ok:
        # Ren'Py writes this file at the project root (see renforge_export_dialogue).
        payload["files_touched"] = ["dialogue.txt"]
    return payload


def list_translation_strings(project_path: str | Path, language: str) -> list[dict[str, Any]]:
    """Parse real translation blocks (dialogue & strings) from game/tl/<language>/*.rpy."""
    if invalid_language(language):
        return []
    root = Path(project_path).expanduser().resolve()
    game = root / "game"
    tl_dir = game / "tl" / language
    # A link that leads out of the project (or to RenForge's state), or out of game/, would read another tree.
    game_real = game_scan_root(game, root)
    if not tl_dir.is_dir() or game_real is None or not resolves_inside(tl_dir, game):
        return []

    strings = []
    string_idx = 1
    
    # regex for dialogue translation blocks
    dialogue_block_re = re.compile(
        r'^[ \t]*translate\s+' + re.escape(language) + r'\s+(?P<id>(?!strings\b)[a-zA-Z0-9_]+)\s*:\s*\n'
        r'(?P<lines>(?:(?:^[ \t]+.*(?:\n|$))|(?:^[ \t]*\n))*)',
        re.MULTILINE
    )
    
    # regex for strings translation block
    strings_block_re = re.compile(
        r'^[ \t]*translate\s+' + re.escape(language) + r'\s+strings\s*:\s*\n'
        r'(?P<lines>(?:(?:^[ \t]+.*(?:\n|$))|(?:^[ \t]*\n))*)',
        re.MULTILINE
    )
    
    # scan for any .rpy files under the language directory
    rpy_files = (Path(folder) / name for folder, _dirs, names in walk_project(tl_dir, game_real) for name in names)
    for rpy_file in sorted(path for path in rpy_files if path.name.endswith(".rpy")):
        try:
            # Refuses a link that leads out of game/ or to a non-script.
            content = read_project_text(rpy_file, game_real)
        except Exception:
            continue
            
        # 1. Parse dialogue blocks
        for match in dialogue_block_re.finditer(content):
            label_id = match.group("id")
            lines_str = match.group("lines")
            
            src_text = ""
            tr_text = ""
            
            for line in lines_str.split("\n"):
                line_trimmed = line.strip()
                if not line_trimmed:
                    continue
                if line_trimmed.startswith("#"):
                    text = _quoted_text(line_trimmed)
                    if text is not None:
                        src_text = text
                else:
                    if line_trimmed.startswith(_NON_DIALOGUE_STATEMENTS):
                        continue
                    text = _quoted_text(line_trimmed)
                    if text is not None:
                        tr_text = text
            
            if src_text or tr_text:
                status = "ok" if tr_text and tr_text != src_text else "todo"
                status_label = "OK" if status == "ok" else "À TRADUIRE"
                strings.append({
                    "id": label_id,
                    "src": src_text,
                    "tr": tr_text,
                    "status": status,
                    "statusLabel": status_label
                })
                
        # 2. Parse strings blocks
        for match in strings_block_re.finditer(content):
            lines_str = match.group("lines")
            
            old_texts = []
            new_texts = []
            
            for line in lines_str.split("\n"):
                line_trimmed = line.strip()
                if line_trimmed.startswith("old"):
                    text = _quoted_text(line_trimmed)
                    if text is not None:
                        old_texts.append(text)
                elif line_trimmed.startswith("new"):
                    text = _quoted_text(line_trimmed)
                    if text is not None:
                        new_texts.append(text)
            
            for i in range(min(len(old_texts), len(new_texts))):
                src = old_texts[i]
                tr = new_texts[i]
                status = "ok" if tr else "todo"
                status_label = "OK" if status == "ok" else "À TRADUIRE"
                strings.append({
                    "id": f"string_{string_idx}",
                    "src": src,
                    "tr": tr,
                    "status": status,
                    "statusLabel": status_label
                })
                string_idx += 1
                
    return strings


__all__ = ["invalid_language", "list_languages", "generate_translations", "translation_stats", "export_dialogue", "list_translation_strings"]
