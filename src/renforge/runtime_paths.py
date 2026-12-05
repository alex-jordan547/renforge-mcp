"""Shared paths for private, per-user RenForge runtime state."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path


def _windows_user_digest(identity: str) -> str:
    """Return a stable, non-reversible discriminator for a Windows temp fallback."""
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]


def runtime_root() -> Path:
    """Return the configured or platform-default RenForge runtime root.

    ``RENFORGE_RUNTIME_DIR`` overrides the root for all RenForge runtime state.
    The platform defaults intentionally match the dashboard registry location.
    """
    configured = os.environ.get("RENFORGE_RUNTIME_DIR")
    if configured:
        return Path(configured).expanduser().absolute()

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "RenForge" / "runtime"

    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "RenForge" / "runtime"
        identity = os.environ.get("USERNAME") or "user"
        digest = _windows_user_digest(identity)
        return Path(tempfile.gettempdir()) / f"renforge-{digest}"

    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / "renforge"
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    return Path(tempfile.gettempdir()) / f"renforge-{uid}"


def project_runtime_dir(project: str | Path) -> Path:
    """Return an isolated runtime directory keyed by the canonical project path."""
    canonical = Path(project).expanduser().resolve()
    identity = os.path.normcase(str(canonical)).encode("utf-8")
    project_id = hashlib.sha256(identity).hexdigest()
    return runtime_root() / "projects" / project_id


def activity_log_path(project: str | Path) -> Path:
    """Return the runtime activity journal path for *project*."""
    return project_runtime_dir(project) / "activity.jsonl"


def autopilot_progress_path(project: str | Path) -> Path:
    """Return the runtime Autopilot progress path for *project*."""
    return project_runtime_dir(project) / "autopilot.json"


def captures_dir(project: str | Path) -> Path:
    """Return the runtime capture directory for *project*."""
    return project_runtime_dir(project) / "captures"


def legacy_project_state_path(project: str | Path, *parts: str) -> Path:
    """Return the historical in-project location for read-only compatibility."""
    return Path(project).expanduser().resolve() / ".renforge" / Path(*parts)
