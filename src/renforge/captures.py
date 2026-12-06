from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .runtime_paths import ensure_project_state_dir, ensure_state_directory, project_runtime_dir
from .util import write_atomic

CAPTURE_NAME_PATTERN = r"^[A-Za-z0-9_.-]{1,80}$"
CAPTURE_NAME_FORBIDDEN = (".", "..")
_CAPTURE_BASENAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")


def capture_name_json_schema() -> dict[str, Any]:
    return {
        "type": "string",
        "pattern": CAPTURE_NAME_PATTERN,
        "not": {"enum": list(CAPTURE_NAME_FORBIDDEN)},
    }


def validate_capture_name(value: Any) -> str:
    if not isinstance(value, str) or not _CAPTURE_BASENAME_RE.fullmatch(value):
        raise ValueError("capture name must contain only letters, digits, dot, dash, or underscore")
    if value in CAPTURE_NAME_FORBIDDEN:
        raise ValueError("capture name must be a basename, not a path")
    return value


def write_project_capture(project_path: str | Path, name: Any, data: bytes) -> tuple[Path, Path]:
    filename = validate_capture_name(name) + ".png"
    runtime_project_root = ensure_project_state_dir(project_path)
    capture_dir = ensure_state_directory(runtime_project_root / "captures")
    target = capture_dir / filename
    write_atomic(target, data, mode=0o600, follow_symlinks=False)
    return runtime_project_root, target


def relative_capture_path(project_path: str | Path, path: str | Path) -> str:
    """Return a capture path relative to the project's runtime directory.

    Both operands are resolved and normalized so a runtime root that contains a
    symlink or a relative component still matches the written target. A capture
    outside the runtime directory falls back to its absolute POSIX path, which
    matches the documented write-receipt base rules.
    """
    runtime_project_root = project_runtime_dir(project_path).resolve()
    target = Path(path).expanduser().resolve()
    try:
        return target.relative_to(runtime_project_root).as_posix()
    except ValueError:
        return target.as_posix()


def resolve_image_input(project_path: str | Path, value: str | Path) -> Path:
    """Resolve a screenshot input against the project, then its runtime directory.

    Absolute inputs are returned unchanged. Relative inputs keep working for
    project-relative paths (for example ``.renforge/captures/shot.png``) and also
    resolve receipt ``relative_path`` values, which are relative to the project's
    runtime directory.
    """
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        return candidate
    project_root = Path(project_path).expanduser().resolve()
    for base in (project_root, project_runtime_dir(project_root)):
        resolved = base / candidate
        if resolved.exists():
            return resolved
    return project_root / candidate


__all__ = [
    "CAPTURE_NAME_FORBIDDEN",
    "CAPTURE_NAME_PATTERN",
    "capture_name_json_schema",
    "relative_capture_path",
    "resolve_image_input",
    "validate_capture_name",
    "write_project_capture",
]
