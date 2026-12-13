"""Shared paths for private RenForge runtime state.

``RENFORGE_RUNTIME_DIR`` is opt-in: when it is unset, per-project state keeps
the historical in-project ``<project>/.renforge/`` layout, byte-identical to
earlier releases. When it is set, that state moves to a private per-user root,
separated by a hash of the canonical project path so the directory layout never
exposes a project path.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

from .util.files import ensure_nofollow_directory, ensure_private_directory

PROJECT_STATE_DIRNAME = ".renforge"


def _configured_runtime_root() -> str | None:
    """Return the configured runtime root, treating blank values as unset."""
    configured = os.environ.get("RENFORGE_RUNTIME_DIR")
    if configured is None:
        return None
    configured = configured.strip()
    return configured or None


def runtime_override_active() -> bool:
    """Return whether ``RENFORGE_RUNTIME_DIR`` moves state out of the project.

    Public receipts depend on this mode: the unset layout keeps historical
    project-relative paths, and a configured root stays private and absolute.
    """
    return _configured_runtime_root() is not None


def _windows_user_digest(identity: str) -> str:
    """Return a stable, non-reversible discriminator for a Windows temp fallback."""
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]


def _default_runtime_root() -> Path:
    """Return the platform default runtime root, ignoring any override."""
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


def runtime_root() -> Path:
    """Return the configured or platform-default RenForge runtime root.

    ``RENFORGE_RUNTIME_DIR`` overrides the root for the dashboard registry and for
    per-project runtime state. The platform defaults intentionally match the
    dashboard registry location. A configured override is resolved so a symlinked
    or ``..``-containing value cannot defeat the no-follow checks applied to the
    directories derived from it.
    """
    configured = _configured_runtime_root()
    if configured:
        return Path(configured).expanduser().resolve()
    return _default_runtime_root()


COORDINATION_DIRNAME = "coordination"


def coordination_root() -> Path:
    """Return the root for cross-configuration per-project coordination locks.

    ``RENFORGE_RUNTIME_DIR`` moves per-mode state, so it must not move this: two
    sessions for one project have to find the same lock even when only one of them
    sets the variable, because their per-mode control directories differ.
    ``RENFORGE_COORDINATION_DIR`` is an explicit override for tests and sandboxes;
    every session that must exclude the others has to share its value.
    """
    override = os.environ.get("RENFORGE_COORDINATION_DIR")
    if override is not None:
        override = override.strip()
        if override:
            return Path(override).expanduser().resolve()
    # Linux sessions can have different XDG_RUNTIME_DIR and temporary directories.
    if sys.platform == "linux":
        return Path.home() / ".cache" / "renforge" / COORDINATION_DIRNAME
    return _default_runtime_root() / COORDINATION_DIRNAME


def project_coordination_lock_path(project: str | Path) -> Path:
    """Return the configuration-independent lock path for one project.

    The name is a hash of the canonical project path, so the layout exposes no
    project name. The path deliberately ignores ``RENFORGE_RUNTIME_DIR``.
    """
    canonical = Path(project).expanduser().resolve()
    identity = os.fsencode(os.path.normcase(str(canonical)))
    return coordination_root() / f"{hashlib.sha256(identity).hexdigest()}.lock"


def project_runtime_dir(project: str | Path) -> Path:
    """Return the private state directory for *project*.

    With ``RENFORGE_RUNTIME_DIR`` unset this is the historical in-project
    ``<project>/.renforge``, so existing installs keep the same paths. With the
    override set it is a per-project directory under the runtime root, keyed by a
    hash of the canonical project path.
    """
    canonical = Path(project).expanduser().resolve()
    if _configured_runtime_root() is None:
        return canonical / PROJECT_STATE_DIRNAME
    # Hash filesystem bytes, not text: a POSIX filename may carry surrogate
    # escapes that a plain utf-8 encode rejects with UnicodeEncodeError.
    identity = os.fsencode(os.path.normcase(str(canonical)))
    project_id = hashlib.sha256(identity).hexdigest()
    return runtime_root() / "projects" / project_id


def ensure_state_directory(path: str | Path) -> Path:
    """Create a state directory with the policy that matches the active mode.

    A configured runtime root is created fresh, so it can require a protected
    DACL. The legacy in-project layout keeps the historical no-follow policy:
    an existing ``<project>/.renforge`` inherits its project ACLs and must stay
    usable after an upgrade.
    """
    target = Path(path).expanduser()
    if _configured_runtime_root() is None:
        return ensure_nofollow_directory(target)
    return ensure_private_directory(target)


def activity_log_path(project: str | Path) -> Path:
    """Return the runtime activity journal path for *project*."""
    return project_runtime_dir(project) / "activity.jsonl"


def autopilot_progress_path(project: str | Path) -> Path:
    """Return the runtime Autopilot progress path for *project*."""
    return project_runtime_dir(project) / "autopilot.json"


def captures_dir(project: str | Path) -> Path:
    """Return the runtime capture directory for *project*."""
    return project_runtime_dir(project) / "captures"


def ensure_project_state_dir(project: str | Path) -> Path:
    """Create or validate the project's runtime state directory.

    Every writer goes through this helper first, so the directory is created with
    the policy of the active mode instead of as a plain ancestor of a deeper path.
    """
    return ensure_state_directory(project_runtime_dir(project))


def bridge_control_dir(project: str | Path) -> Path:
    """Return the private bridge control directory for *project*.

    The launcher publishes ``bridge.json`` here and passes the same path to the
    injected bridge, so this directory follows the runtime root and therefore
    stays outside the project whenever the override is set.
    """
    return project_runtime_dir(project) / "control"


def legacy_project_state_path(project: str | Path, *parts: str) -> Path:
    """Return the historical in-project location for read-only compatibility."""
    return Path(project).expanduser().resolve() / PROJECT_STATE_DIRNAME / Path(*parts)


def state_path_candidates(project: str | Path, *parts: str) -> tuple[Path, ...]:
    """Return the runtime and legacy state paths for *parts*, deduplicated.

    The runtime location comes first. Both entries are identical whenever
    ``RENFORGE_RUNTIME_DIR`` is unset, so callers must not treat them as two
    distinct files.
    """
    runtime = project_runtime_dir(project) / Path(*parts)
    legacy = legacy_project_state_path(project, *parts)
    if legacy == runtime:
        return (runtime,)
    return (runtime, legacy)


def newest_state_path(project: str | Path, *parts: str) -> Path | None:
    """Return the most recently modified existing state path for *parts*.

    The runtime location wins ties, so a live runtime write always beats a stale
    legacy file, while an older process that still appends to the legacy file
    stays visible.
    """
    newest: Path | None = None
    newest_mtime: int | None = None
    for path in state_path_candidates(project, *parts):
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            continue
        if newest_mtime is None or mtime > newest_mtime:
            newest = path
            newest_mtime = mtime
    return newest
