"""Live-game tools: drive a running Ren'Py project through the bridge.

These back the MCP tools that let an agent launch a game, look at it
(screenshots, state), advance dialogue, and pick menu choices. A module-level
registry keeps launched sessions alive across stateless tool calls; per-command
tools connect through private control-directory bridge metadata so they also
work against a game launched elsewhere.

This module stays backend-agnostic (no MCP import); the server wraps the raw
PNG from :func:`screenshot_png` into an MCP image.
"""

from __future__ import annotations

import hashlib
import json
import inspect
import keyword
import math
import os
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Mapping

from ..autopilot import autopilot as _autopilot
from ..interaction import classify, crossed_transcript, is_real_number, progression_boundary, validate_act_payload
from ..observe import apply_screenshot
from ..progression import failure_status, process_exit, run_native_skip, settle
from ..bridge.client import BridgeClient, BridgeError, BridgeNotRunningError, act_payload, poll_command
from ..bridge.launcher import (
    BridgeSession,
    launch_with_bridge,
    normalize_language,
)
from ..captures import validate_capture_name, write_project_capture
from ..effect_wait import expected_events_for_action
from ..effect_wait import wait_for_effect as _wait_for_business_effect
from ..launch_env import LaunchError, display_none_error
from ..project import RenpyProject
from ..save_isolation import (
    apply_launch_isolation_defaults,
    agent_session_id,
    default_launch_value,
    HOME_COMPONENT,
    import_selected_slots,
    isolation_knobs_unset,
    isolation_report,
    launch_exposed_components,
    launch_state_mode_error,
    list_host_slots,
    path_in_session_root,
    reuse_keeps_isolation,
    SAVEDIR_COMPONENT,
    SAVES_DIRNAME,
    select_host_slots,
    selector_error,
    slot_name_error,
)
from ..sdk import get_or_install_sdk
from ..state_compact import (
    apply_serialization_limits,
    compact_state,
    normalize_state_profile,
    validate_limit_args,
)
from ..scene_diff import diff_scenes
from ..scene_measure import measure_geometry
from ..scene_wireframe import render_wireframe
from ..util import write_json_atomic

_SESSIONS: dict[str, BridgeSession] = {}
_LAUNCH_RESPONSE_WAIT_SECONDS = 20.0
_LAUNCH_CANCEL_WAIT_SECONDS = 5.0
_LAUNCH_RESULT_TTL_SECONDS = 300.0
_LAUNCHES: dict[str, "_LaunchTask"] = {}
_LAUNCH_LOCK = threading.Lock()
class _LaunchTask:
    """One project launch attempt with an explicit lifecycle.

    Lifecycles: ``starting`` → ``ready``|``failed``; ``ready`` → ``closing`` →
    ``closed``. Cancellation is ``failed`` with ``LAUNCH_CANCELLED``.
    """

    def __init__(
        self,
        project_root: Path,
        *,
        requested_editor: bool = True,
        requested_language: str | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        self.started = time.monotonic()
        self.requested_editor = requested_editor
        self.requested_language = requested_language
        self.finished: float | None = None
        self.cancel_event = threading.Event()
        self.done_event = threading.Event()
        self.result: dict[str, Any] | None = None
        self.session: BridgeSession | None = None
        self.cleanup_result: dict[str, Any] | None = None
        self.lifecycle: str = "starting"
        self._waiter: threading.Thread | None = None


def _prune_launches(now: float) -> None:
    """Drop only TTL-expired terminal failures — never ready/closing owners."""
    stale_keys = [
        key
        for key, task in _LAUNCHES.items()
        if task.lifecycle == "failed"
        and task.session is None
        and task.finished is not None
        and now - task.finished >= _LAUNCH_RESULT_TTL_SECONDS
    ]
    for key in stale_keys:
        _LAUNCHES.pop(key, None)


def cancelled_launch_result(*, phase: str = "waiting_for_bridge") -> dict[str, Any]:
    return {
        "ok": False,
        "ready": False,
        "code": "LAUNCH_CANCELLED",
        "phase": phase,
        "message": "Launch was cancelled.",
        "error": "Launch was cancelled.",
    }


def _attach_session_waiter(task: _LaunchTask, session: BridgeSession) -> None:
    key = _key(task.project_root)

    def _wait() -> None:
        process = getattr(session, "process", None)
        try:
            if process is not None and callable(getattr(process, "poll", None)):
                while process.poll() is None:
                    time.sleep(0.2)
        except Exception:
            pass
        with _LAUNCH_LOCK:
            if _LAUNCHES.get(key) is not task or task.session is not session:
                return
            task.lifecycle = "closing"
        try:
            cleanup = session.close()
        except Exception as exc:
            cleanup = {
                "ok": False,
                "closed": False,
                "deferred": True,
                "code": "SHUTDOWN_INCOMPLETE",
                "phase": "stopping_bridge",
                "cleaned": {},
                "failed": ["close"],
                "error": f"{type(exc).__name__}: {exc}",
            }
        with _LAUNCH_LOCK:
            if _LAUNCHES.get(key) is not task or task.session is not session:
                return
            task.cleanup_result = cleanup if isinstance(cleanup, dict) else {"cleaned": {}, "failed": ["close"]}
            if bool(getattr(session, "closed", False)):
                task.lifecycle = "closed"
                task.session = None
                task.finished = time.monotonic()
                if _SESSIONS.get(key) is session:
                    _SESSIONS.pop(key, None)
            else:
                task.lifecycle = "closing"
                task.finished = time.monotonic()

    waiter = threading.Thread(
        target=_wait,
        name=f"renforge-session-waiter-{key[-12:]}",
        daemon=True,
    )
    task._waiter = waiter
    waiter.start()


def _run_launch(
    task: _LaunchTask,
    launch: Callable[[Path, threading.Event], dict[str, Any]],
    *,
    editor: bool = True,
) -> None:
    try:
        if task.cancel_event.is_set():
            task.result = cancelled_launch_result(phase="detecting_environment")
            task.lifecycle = "failed"
            return
        task.result = launch(task.project_root, task.cancel_event)
        if not isinstance(task.result, dict):
            task.result = {
                "ok": False,
                "ready": False,
                "code": "LAUNCH_TASK_FAILED",
                "phase": "starting_renpy",
                "editor": editor,
                "message": "Launch callable returned a non-object result.",
                "error": "Launch callable returned a non-object result.",
            }
            task.lifecycle = "failed"
            return
        task.result.setdefault("editor", editor)
        task.result.setdefault("requested_language", task.requested_language)
        if task.cancel_event.is_set() and not task.result.get("ok"):
            task.result.setdefault("code", "LAUNCH_CANCELLED")
            task.lifecycle = "failed"
            return
        if not (task.result.get("ok") and task.result.get("ready", True)):
            task.lifecycle = "failed"
            return

        key = _key(task.project_root)
        with _LAUNCH_LOCK:
            session = _SESSIONS.get(key)
            if session is None:
                # Ready without a local session (reused external / unit stub).
                task.lifecycle = "ready"
                task.finished = time.monotonic()
                return
            task.session = session
            process = getattr(session, "process", None)
            alive = callable(getattr(process, "poll", None)) and process.poll() is None
            task.lifecycle = "ready" if alive else "closing"
            _attach_session_waiter(task, session)
    except Exception as exc:
        task.result = {
            "ok": False,
            "ready": False,
            "code": "LAUNCH_TASK_FAILED",
            "phase": "starting_renpy",
            "editor": editor,
            "message": f"{type(exc).__name__}: {exc}",
            "error": f"{type(exc).__name__}: {exc}",
        }
        task.lifecycle = "failed"
    finally:
        if task.lifecycle in {"failed", "closed"} or task.session is None:
            task.finished = time.monotonic()
        task.done_event.set()


def _language_verdict(language: str | None, active_language: Any) -> dict[str, Any]:
    """Report whether a requested language is already the active one.

    A reused session cannot switch language. Saying ``language_applied: false``
    when the requested language is in fact already active would be a false
    alarm, so the verdict distinguishes "already active" from "not applied".
    When the bridge does not report a language, ``None`` keeps the field present
    without guessing.
    """
    if language is None:
        return {}
    if active_language is None:
        return {"language_applied": None}
    if active_language == language:
        return {"language_applied": True, "already_active": True}
    return {"language_applied": False}


def _failed_language_verdict(language: str | None) -> dict[str, Any]:
    """A failed launch applied nothing, even if that language is already active."""
    return {"language_applied": False} if language is not None else {}


def language_persistence_warning(language: str | None, savedir: str | None) -> str | None:
    """Warn when a language override can reach the player's own preferences.

    Ren'Py stores the language in preferences, which live in the savedir. The
    default savedir is the player's real one; ``temporary`` and explicit custom
    directories contain the change instead. ``existing`` and ``default`` are
    sentinels for that real savedir, not isolated directories.
    """
    if language is None or (savedir and savedir not in {"existing", "default"}):
        return None
    return (
        "Ren'Py stores the language in preferences, so this launch changed the "
        "stored preference used by later launches. Use savedir='temporary' or a "
        "dedicated savedir to contain it."
    )


def _apply_ready_language(result: dict[str, Any], language: str | None) -> None:
    """Derive the verdict from the language the bridge actually reports."""
    if language is None:
        return
    active = result.get("active_language")
    if active is None:
        result.setdefault("language_applied", None)
    else:
        result["language_applied"] = active == language


def _launch_task_status(task: _LaunchTask) -> dict[str, Any]:
    elapsed_ms = int(((task.finished or time.monotonic()) - task.started) * 1000)
    if task.lifecycle == "starting" or not task.done_event.is_set():
        cancel_requested = task.cancel_event.is_set()
        return {
            "ok": True,
            "ready": False,
            "editor": task.requested_editor,
            "requested_language": task.requested_language,
            "status": "starting",
            "phase": "waiting_for_bridge",
            "lifecycle": task.lifecycle,
            "elapsed_ms": elapsed_ms,
            "cancel_requested": cancel_requested,
            "message": (
                "Cancellation requested; waiting for the launch task to stop."
                if cancel_requested
                else "Ren'Py is still starting; call renforge_launch_status."
            ),
        }

    if task.lifecycle in {"closing", "closed"}:
        cleanup = task.cleanup_result or {}
        return {
            "ok": True,
            "ready": False,
            "status": task.lifecycle,
            "lifecycle": task.lifecycle,
            "editor": task.requested_editor,
            "requested_language": task.requested_language,
            "elapsed_ms": elapsed_ms,
            "cleanup": cleanup,
            "message": "Owned session is closing." if task.lifecycle == "closing" else "Owned session closed.",
        }

    if task.lifecycle == "ready" and task.session is not None:
        session = task.session
        process = getattr(session, "process", None)
        process_alive = callable(getattr(process, "poll", None)) and process.poll() is None
        if not process_alive:
            # Natural exit: waiter will close; surface closing rather than cached ready.
            return {
                "ok": True,
                "ready": False,
                "status": "closing",
                "lifecycle": "closing",
                "editor": bool(getattr(session, "editor", task.requested_editor)),
                "requested_language": task.requested_language,
                "elapsed_ms": elapsed_ms,
                "message": "Owned process exited; waiting for owner cleanup.",
            }
        try:
            state = session.client.get_state()
            result = {
                "ok": True,
                "ready": True,
                "status": "ready",
                "lifecycle": "ready",
                "current_label": state.get("current_label"),
                "requested_language": task.requested_language,
                "active_language": state.get("language"),
                "editor": bool(getattr(session, "editor", task.requested_editor)),
                "elapsed_ms": elapsed_ms,
                **_isolation_result(session),
            }
            # A reused session answers through launch_game; keep its verdict
            # instead of rebuilding a silent ready payload from live state.
            launch_result = task.result or {}
            for key in ("already_running", "language_applied", "message", "warning"):
                if key in launch_result:
                    result[key] = launch_result[key]
            _apply_ready_language(result, task.requested_language)
            if launch_result.get("language_applied") is False and result.get("language_applied") is not False:
                # That launch's message was the language mismatch, which no longer holds.
                result.pop("message", None)
            return result
        except Exception:
            # Stale ready: initiate close and report closing/failure.
            try:
                session.close()
            except Exception:
                pass
            return {
                "ok": True,
                "ready": False,
                "status": "closing",
                "lifecycle": "closing",
                "editor": bool(getattr(session, "editor", task.requested_editor)),
                "requested_language": task.requested_language,
                "elapsed_ms": elapsed_ms,
                "message": "Owned bridge became unreachable; owner cleanup started.",
            }

    result = dict(task.result or {
        "ok": False,
        "code": "LAUNCH_TASK_FAILED",
        "error": "Launch task ended without a result.",
    })
    is_ready = bool(result.get("ok") and result.get("ready", True))
    result["ready"] = is_ready
    result["status"] = "ready" if is_ready else "failed"
    result["lifecycle"] = task.lifecycle
    result.setdefault("editor", task.requested_editor)
    result.setdefault("requested_language", task.requested_language)
    if is_ready:
        result.setdefault("active_language", None)
    if task.requested_language is not None:
        if is_ready:
            _apply_ready_language(result, task.requested_language)
        else:
            # A failed task applied nothing, whatever an inner result may claim.
            result["language_applied"] = False
    result["elapsed_ms"] = elapsed_ms
    return result


def start_launch(
    project_path: str | Path,
    launch: Callable[[Path, threading.Event], dict[str, Any]],
    *,
    wait_timeout: float = _LAUNCH_RESPONSE_WAIT_SECONDS,
    editor: bool = True,
    language: str | None = None,
) -> dict[str, Any]:
    try:
        language = normalize_language(language)
    except LaunchError as exc:
        return {**exc.to_dict(), "ready": False}
    project = RenpyProject(Path(project_path))
    key = _key(project.root)
    should_start = False
    with _LAUNCH_LOCK:
        _prune_launches(time.monotonic())
        task = _LAUNCHES.get(key)
        if task is None or task.done_event.is_set():
            task = _LaunchTask(
                project.root,
                requested_editor=editor,
                requested_language=language,
            )
            _LAUNCHES[key] = task
            should_start = True

    if not should_start:
        result = _launch_task_status(task)
        result.update(
            ok=False,
            code="LAUNCH_IN_PROGRESS",
            message="A launch is already starting; poll status or stop it first.",
            error="A launch is already starting; poll status or stop it first.",
        )
        if language is not None:
            result["requested_language"] = language
            result["language_applied"] = False
        return result

    threading.Thread(
        target=_run_launch,
        args=(task, launch),
        kwargs={"editor": editor},
        daemon=True,
    ).start()

    task.done_event.wait(max(0.0, wait_timeout))
    return _launch_task_status(task)


def launch_status(project_path: str) -> dict[str, Any]:
    key = _key(project_path)
    with _LAUNCH_LOCK:
        task = _LAUNCHES.get(key)
    if task is not None:
        return _launch_task_status(task)

    session = _SESSIONS.get(key)
    if session is not None:
        process = getattr(session, "process", None)
        process_alive = callable(getattr(process, "poll", None)) and process.poll() is None
        if process_alive:
            try:
                state = session.client.get_state()
                return {
                    "ok": True,
                    "ready": True,
                    "status": "ready",
                    "current_label": state.get("current_label"),
                    "active_language": state.get("language"),
                    "editor": bool(getattr(session, "editor", False)),
                    **_isolation_result(session),
                }
            except Exception:
                pass

    try:
        external = _client(project_path)
        state = external.get_state()
    except Exception:
        return {
            "ok": True,
            "ready": False,
            "status": "idle",
            "message": "No launch is active for this project.",
        }
    return {
        "ok": True,
        "ready": True,
        "status": "ready",
        "external": True,
        "current_label": state.get("current_label"),
        "active_language": state.get("language"),
        "editor": False,
        "isolation": _external_session_isolation(external),
    }


def _key(project_path: str | Path) -> str:
    canonical = Path(project_path).expanduser().resolve()
    return os.path.normcase(str(canonical))


def _owned_session(project_path: str | Path) -> BridgeSession | None:
    return _SESSIONS.get(_key(project_path))


def owns_session(project_path: str) -> bool:
    """True when this process holds the bridge session for the project."""
    return _owned_session(project_path) is not None


def _isolation_result(session: Any) -> dict[str, Any]:
    isolation = getattr(session, "isolation", None)
    artifact_id = getattr(session, "session_id", None)
    session_id = agent_session_id(artifact_id)
    result: dict[str, Any] = {}
    if isolation is not None:
        report = isolation_report(
            isolation,
            session_id=session_id,
            project_path=getattr(session, "project_root", None),
        )
        result.update(report)
        isolation_obj = report.get("isolation") or {}
        if isolation_obj.get("savedir"):
            result["savedir"] = isolation_obj["savedir"]
        if isolation_obj.get("home"):
            result["home"] = isolation_obj["home"]
        return result
    if session_id:
        result["session_id"] = session_id
    savedir = getattr(session, "temporary_savedir", None)
    home = getattr(session, "temporary_home", None)
    if savedir is not None:
        result["savedir"] = str(savedir)
    if home is not None:
        result["home"] = str(home)
    return result


def _project_relative_path(project_path: str | Path, path: str | Path) -> str:
    """Return a project-relative POSIX path, or an absolute POSIX path outside."""
    project_root = Path(project_path).expanduser().resolve()
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        # Receipts name files inside the project, so a relative path is
        # relative to the project root, never to the server's working
        # directory.
        candidate = project_root / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate.absolute()
    try:
        return resolved.relative_to(project_root).as_posix()
    except ValueError:
        return resolved.as_posix()


def _client(project_path: str | Path) -> BridgeClient:
    project = RenpyProject(Path(project_path))
    return BridgeClient.from_project(project.root)


def _with_client(project_path: str | Path, fn: Callable[[BridgeClient], dict]) -> dict:
    """Run ``fn`` with the project's bridge client; a missing or starting game is an ``ok: false`` reply with its code."""
    try:
        client = _client(project_path)
    except BridgeNotRunningError as exc:
        return {"ok": False, "code": exc.code, "error": str(exc)}
    except FileNotFoundError:
        return {"ok": False, "error": "no running game (bridge not found); call renforge_launch first"}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    try:
        return fn(client)
    except BridgeError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _session_mode_mismatch(
    *,
    requested_editor: bool,
    existing_editor: bool,
    message: str,
    requested_language: str | None = None,
    active_language: Any = None,
) -> dict[str, Any]:
    result = {
        "ok": False,
        "ready": False,
        "code": "SESSION_MODE_MISMATCH",
        "phase": "validating_session_mode",
        "message": message,
        "error": message,
        "requested_editor": requested_editor,
        "existing_editor": existing_editor,
        "requested_language": requested_language,
        "active_language": active_language,
    }
    result.update(_failed_language_verdict(requested_language))
    return result


def _external_session_isolation(client: Any) -> dict[str, Any]:
    """Where a game this process did not start keeps its saves and HOME.

    ``exposes_user_saves`` is false only when HOME and every active save
    location sit inside a RenForge session root. Ren'Py also reads
    ``game/saves`` and ``config.extra_savedirs`` unless an isolated launch
    removed them, and either may hold the player's saves wherever it points,
    so anything else, including a path that cannot be resolved or a bridge
    that cannot list its locations (an older one), counts as exposing: an
    isolated launch must never be handed a game it cannot vouch for.
    """
    try:
        info = client.session_info()
    except Exception:
        return {"exposes_user_saves": True}
    savedir, home = info.get("savedir"), info.get("home")
    locations = info.get("save_locations")
    report: dict[str, Any] = {
        "savedir": savedir if isinstance(savedir, str) and savedir else None,
        "home": home if isinstance(home, str) and home else None,
        "save_locations": locations if isinstance(locations, list) else None,
    }
    report["exposes_user_saves"] = bool(_external_exposed_components(report))
    return report


def _external_exposed_components(report: dict[str, Any]) -> frozenset[str]:
    """Components of an external game's storage it cannot vouch for.

    HOME is isolated only when the bridge reports one inside a session root;
    saves only when it lists save locations and every one is inside a session
    root. Anything unreported or unresolvable counts as the player's, and so
    does a relative path: the game resolves it against its own working
    directory, not the server's.
    """
    exposed: set[str] = set()
    home = report.get("home")
    if not _reported_in_session_root(home):
        exposed.add(HOME_COMPONENT)
    locations = report.get("save_locations")
    if not (
        isinstance(locations, list)
        and locations
        and all(_reported_in_session_root(item) for item in locations)
    ):
        exposed.add(SAVEDIR_COMPONENT)
    return frozenset(exposed)


def _reported_in_session_root(value: Any) -> bool:
    """Whether a path a running game reported is absolute and in a session root."""
    return isinstance(value, str) and bool(value) and Path(value).is_absolute() and path_in_session_root(value)


def _isolation_mismatch(
    *, requested_exposes: bool, requested_language: str | None = None
) -> dict[str, Any]:
    """A launch asked to reuse a game that exposes storage the launch isolates."""
    message = (
        "The running game uses the player's saves or HOME where this launch "
        "asked for isolated ones. Stop it before launching again."
    )
    return {
        "ok": False,
        "ready": False,
        "code": "SESSION_ISOLATION_MISMATCH",
        "phase": "validating_session_mode",
        "message": message,
        "error": message,
        "requested_exposes_user_saves": requested_exposes,
        "existing_exposes_user_saves": True,
        "requested_language": requested_language,
        **_failed_language_verdict(requested_language),
    }


def _session_exposed_components(session: Any) -> frozenset[str]:
    """Which of an owned session's savedir / HOME are the player's own."""
    isolation = getattr(session, "isolation", None)
    if isolation is None:
        # Without an isolation record the session's storage is unknown.
        return frozenset({SAVEDIR_COMPONENT, HOME_COMPONENT})
    return isolation.exposed_components(getattr(session, "project_root", None))


def launch_game(
    project_path: str,
    version: str = "stable",
    warp: str | None = None,
    *,
    editor: bool = True,
    display: str = "auto",
    audio: str = "auto",
    savedir: str | None = None,
    persistent: str | None = None,
    cleanup_on_stop: bool = True,
    timeout: float | None = None,
    session: dict[str, Any] | None = None,
    cancel_event: threading.Event | None = None,
    home: str | None = None,
    preferences: str | None = None,
    language: str | None = None,
) -> dict:
    """Launch the project with the bridge injected, or reuse a live session.

    ``display`` / ``audio`` default to ``auto`` (native when available, else
    Xvfb + dummy SDL audio). Saves and HOME default to the user's own; pass
    ``savedir='temporary'`` (or set ``RENFORGE_ISOLATION=temporary``
    server-wide) to isolate saves, persistent data, preferences, and HOME so
    the session cannot read or write the user's normal Ren'Py state.
    ``language`` sets ``RENPY_LANGUAGE`` for a fresh process only; Ren'Py persists it as
    ``preferences.language``, so it changes the stored preference rather than
    one session. For verification use ``savedir='temporary'`` (and
    ``persistent='empty'``, which requires an isolated savedir) or restore the
    language afterward. It cannot change a session that is already running.
    """
    try:
        language = normalize_language(language)
    except LaunchError as exc:
        return exc.to_dict()
    try:
        project = RenpyProject(Path(project_path))
    except Exception as exc:
        return {
            "ok": False,
            "code": "PROJECT_PATH_UNAVAILABLE",
            "phase": "detecting_environment",
            "error": f"{type(exc).__name__}: {exc}",
            "message": f"{type(exc).__name__}: {exc}",
        }

    session_cfg = dict(session or {})
    knobs = {
        "savedir": session_cfg.get("savedir", savedir),
        "home": session_cfg.get("home", home),
        "persistent": session_cfg.get("persistent", persistent),
        "preferences": session_cfg.get("preferences", preferences),
    }
    replaced = _SESSIONS.get(_key(project.root)) if warp is not None else None
    if replaced is not None and isolation_knobs_unset(*knobs.values()):
        # A jump/new_game/Warp relaunch with every knob auto keeps the
        # isolation of the game it replaces, component by component, instead
        # of falling back to the player's saves. An exposed component takes
        # the server default, so RENFORGE_ISOLATION=temporary still isolates
        # it. It still gets a fresh session: imported slots go with the old one.
        exposed = _session_exposed_components(replaced)
        if exposed != {SAVEDIR_COMPONENT, HOME_COMPONENT}:
            configured = default_launch_value(None)
            knobs["savedir"] = configured if SAVEDIR_COMPONENT in exposed else "temporary"
            knobs["home"] = configured if HOME_COMPONENT in exposed else "temporary"
    isolation_defaults = apply_launch_isolation_defaults(**knobs)
    savedir = isolation_defaults["savedir"]
    home = isolation_defaults["home"]
    persistent = isolation_defaults["persistent"]
    preferences = isolation_defaults["preferences"]
    if isinstance(session_cfg.get("cleanup_on_stop"), bool):
        cleanup_on_stop = session_cfg["cleanup_on_stop"]
    requested_editor = bool(editor)
    # Refuse an impossible combination before reuse can report success for it
    # (a fresh launch would reject it, so a reused one must too).
    state_error = launch_state_mode_error(
        savedir=savedir, home=home, persistent=persistent, preferences=preferences
    )
    if state_error is not None:
        return {
            "ok": False,
            "ready": False,
            "code": "LAUNCH_STATE_MODE_CONFLICT",
            "phase": "validating_session_mode",
            "message": state_error,
            "error": state_error,
        }
    # A fresh launch refuses display='none' in resolve_display_strategy; a
    # reused game must not report success for it either. Both use
    # display_none_error, so the two replies cannot drift.
    if isinstance(display, str) and display.strip().casefold() == "none":
        return {**display_none_error().to_dict(), "ready": False}

    key = _key(project.root)
    existing = _SESSIONS.get(key)
    if existing is not None:
        existing_editor = bool(getattr(existing, "editor", False))
        if existing_editor != requested_editor:
            active_language = None
            try:
                active_language = existing.client.get_state().get("language")
            except Exception:
                pass
            return _session_mode_mismatch(
                requested_editor=requested_editor,
                existing_editor=existing_editor,
                message=(
                    "The requested launch mode does not match the existing owned session. "
                    "Stop the running session before switching editor mode."
                ),
                requested_language=language,
                active_language=active_language,
            )
        # Reuse a live session only when no warp is requested and it still
        # answers; otherwise tear it down (a warp needs a fresh --warp launch,
        # and a dead process must be reaped so it does not linger as a zombie).
        if warp is None and existing.process.poll() is None:
            # A launch must not be handed a game that uses the player's saves
            # or HOME where the launch isolates them, checked per component:
            # isolated saves with the host HOME still need isolated saves.
            # Reusing a game that isolates more than asked is harmless.
            requested_exposed = launch_exposed_components(
                savedir=savedir,
                home=home,
                persistent=persistent,
                preferences=preferences,
                project_path=project.root,
            )
            if not reuse_keeps_isolation(requested_exposed, _session_exposed_components(existing)):
                return _isolation_mismatch(
                    requested_exposes=bool(requested_exposed), requested_language=language
                )
            try:
                state = existing.client.get_state()
                active_language = state.get("language")
                result = {
                    "ok": True,
                    "already_running": True,
                    "ready": True,
                    "current_label": state.get("current_label"),
                    "editor": existing_editor,
                    **_isolation_result(existing),
                    "requested_language": language,
                    "active_language": active_language,
                }
                verdict = _language_verdict(language, active_language)
                result.update(verdict)
                if verdict.get("language_applied") is False:
                    result["message"] = (
                        "The requested language cannot be applied to the already-running session. "
                        "Stop it and launch again to change language."
                    )
                return result
            except Exception:
                pass  # unreachable session; fall through and relaunch
        try:
            cleaned = existing.close()
        except Exception as exc:
            message = f"Could not stop the existing bridge session: {type(exc).__name__}: {exc}"
            return {
                "ok": False,
                "ready": False,
                "code": "BRIDGE_TEARDOWN_INCOMPLETE",
                "phase": "stopping_existing_session",
                "message": message,
                "error": message,
                "cleaned": {},
                "failed": ["close"],
            }
        if not existing.closed:
            message = "The existing bridge session did not stop completely; retry stop or launch."
            return {
                "ok": False,
                "ready": False,
                "code": "BRIDGE_TEARDOWN_INCOMPLETE",
                "phase": "stopping_existing_session",
                "message": message,
                "error": message,
                "cleaned": cleaned.get("cleaned", {}),
                "failed": cleaned.get("failed", []),
            }
        if _SESSIONS.get(key) is existing:
            _SESSIONS.pop(key, None)

    if warp is None:
        try:
            external = _client(project.root)
            state = external.get_state()
            active_language = state.get("language")
            if requested_editor:
                return _session_mode_mismatch(
                    requested_editor=True,
                    existing_editor=False,
                    message=(
                        "Editor mode cannot be proven for an external session. "
                        "Launch from this RenForge process with editor=true instead."
                    ),
                    requested_language=language,
                    active_language=active_language,
                )
            # Same rule as an owned session, against what the game (started
            # elsewhere) reports about its own storage.
            requested_exposed = launch_exposed_components(
                savedir=savedir,
                home=home,
                persistent=persistent,
                preferences=preferences,
                project_path=project.root,
            )
            external_isolation = _external_session_isolation(external)
            if not reuse_keeps_isolation(
                requested_exposed, _external_exposed_components(external_isolation)
            ):
                return _isolation_mismatch(
                    requested_exposes=bool(requested_exposed), requested_language=language
                )
            result = {
                "ok": True,
                "already_running": True,
                "external": True,
                "ready": True,
                "current_label": state.get("current_label"),
                "editor": False,
                # What the game itself reports; it has no session of this process.
                "isolation": external_isolation,
                "requested_language": language,
                "active_language": active_language,
            }
            verdict = _language_verdict(language, active_language)
            result.update(verdict)
            if verdict.get("language_applied") is False:
                result["message"] = (
                    "The requested language cannot be applied to the already-running "
                    "external session. Stop it and launch again to change language."
                )
            return result
        except Exception:
            pass
    else:
        try:
            state = _client(project.root).get_state()
        except Exception:
            pass
        else:
            message = (
                "Another RenForge bridge session is active for this project. "
                "Stop it from the owning RenForge session before launching with warp."
            )
            active_language = state.get("language")
            result = {
                "ok": False,
                "ready": False,
                "code": "BRIDGE_PROJECT_LOCKED",
                "phase": "acquiring_project_lock",
                "message": message,
                "error": message,
                "requested_language": language,
                "active_language": active_language,
            }
            result.update(_failed_language_verdict(language))
            if language is not None:
                note = " The requested language was not applied to the existing session."
                result["message"] = message + note
                result["error"] = message + note
            return result

    if cancel_event is not None and cancel_event.is_set():
        return cancelled_launch_result(phase="detecting_environment")

    try:
        sdk = get_or_install_sdk(version, project_root=project.abs_root)
        launch_kwargs: dict[str, object] = {
            "display": display,
            "audio": audio,
            "persistent": persistent,
            "cleanup_on_stop": cleanup_on_stop,
            "preferences": preferences,
            "home": home,
        }
        if warp is not None:
            launch_kwargs["warp"] = warp
        launch_kwargs["savedir"] = savedir
        if timeout is not None:
            launch_kwargs["startup_timeout"] = float(timeout)
        if language is not None:
            launch_kwargs["language"] = language
        launch_signature = inspect.signature(launch_with_bridge)
        supports_editor = "editor" in launch_signature.parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in launch_signature.parameters.values()
        )
        if supports_editor:
            launch_kwargs["editor"] = requested_editor
        session_obj = launch_with_bridge(sdk, project, cancel_event=cancel_event, **launch_kwargs)
    except LaunchError as exc:
        return exc.to_dict()
    except Exception as exc:
        return {
            "ok": False,
            "code": "RENPY_PROCESS_EXITED",
            "phase": "starting_renpy",
            "error": f"{type(exc).__name__}: {exc}",
            "message": f"{type(exc).__name__}: {exc}",
        }

    session_obj.editor = bool(getattr(session_obj, "editor", requested_editor))
    _SESSIONS[key] = session_obj
    label = None
    active_language = None
    try:
        state = session_obj.client.get_state()
        label = state.get("current_label")
        active_language = state.get("language")
    except Exception:
        pass
    result: dict[str, Any] = {
        "ok": True,
        "ready": True,
        "already_running": False,
        "current_label": label,
        "editor": bool(session_obj.editor),
        "requested_language": language,
        "active_language": active_language,
        "display": session_obj.display_mode,
        "startup_ms": session_obj.startup_ms,
        "phases": session_obj.phases,
        "environment": session_obj.environment,
    }
    try:
        result["bridge_port"] = session_obj.client._config.port
    except Exception:
        pass
    if language is not None:
        result["language_applied"] = (
            None if active_language is None else active_language == language
        )
        if active_language is not None and active_language != language:
            result["message"] = (
                "Ren'Py reports active language %r instead of the requested %r."
                % (active_language, language)
            )
        warning = language_persistence_warning(language, savedir)
        if warning is not None:
            result["warning"] = warning
    if session_obj.temporary_savedir is not None:
        result["savedir"] = str(session_obj.temporary_savedir)
    home_path = getattr(session_obj, "temporary_home", None)
    if home_path is not None:
        result["home"] = str(home_path)
    result.update(_isolation_result(session_obj))
    if session_obj.headless:
        # Running under xvfb-run: no visible window, but the bridge (state,
        # screenshots, input) works normally.
        result["headless"] = True
    return result


def stop_game(project_path: str) -> dict:
    key = _key(project_path)
    with _LAUNCH_LOCK:
        task = _LAUNCHES.get(key)

    was_starting = task is not None and task.lifecycle == "starting"
    if was_starting and task is not None:
        task.cancel_event.set()
        if not task.done_event.wait(_LAUNCH_CANCEL_WAIT_SECONDS):
            external = stop_external_game(project_path)
            if not external.get("ok"):
                return {**external, "was_running": True, "launch_cancel_requested": True}
            return {
                "ok": True,
                "was_running": True,
                "launch_cancel_requested": True,
                "external_stopped": bool(external.get("was_running")),
                "files_deleted": list(external.get("files_deleted") or []),
            }
        with _LAUNCH_LOCK:
            if task.lifecycle == "starting":
                task.lifecycle = "failed"
            if task.result is None:
                task.result = cancelled_launch_result()
            task.finished = time.monotonic()

    # Prefer the task-attached session when present (owner path).
    session = None
    if task is not None and task.session is not None:
        session = task.session
    else:
        session = _SESSIONS.get(key)

    if session is not None:
        try:
            cleaned = session.close()
        finally:
            with _LAUNCH_LOCK:
                if task is not None and task.session is session:
                    if bool(getattr(session, "closed", False)):
                        task.lifecycle = "closed"
                        task.session = None
                        task.cleanup_result = cleaned if isinstance(cleaned, dict) else None
                        task.finished = time.monotonic()
                    else:
                        task.lifecycle = "closing"
                        task.cleanup_result = cleaned if isinstance(cleaned, dict) else None
                if session.closed and _SESSIONS.get(key) is session:
                    _SESSIONS.pop(key, None)
                # Only drop finished failed tasks without an attached session.
                if (
                    task is not None
                    and _LAUNCHES.get(key) is task
                    and task.lifecycle == "failed"
                    and task.session is None
                ):
                    _LAUNCHES.pop(key, None)
        payload = cleaned if isinstance(cleaned, dict) else {"cleaned": {}, "failed": ["close"]}
        return {"ok": True, "was_running": True, **payload}

    if (
        was_starting
        and task is not None
        and task.result
        and task.result.get("code") == "LAUNCH_CANCELLED"
    ):
        with _LAUNCH_LOCK:
            if _LAUNCHES.get(key) is task and task.session is None:
                _LAUNCHES.pop(key, None)
        return {
            "ok": True,
            "was_running": True,
            "launch_cancelled": True,
        }

    # Failed terminal task with no session: drop it and try external stop.
    if task is not None and task.lifecycle == "failed" and task.session is None:
        with _LAUNCH_LOCK:
            if _LAUNCHES.get(key) is task:
                _LAUNCHES.pop(key, None)

    external = stop_external_game(project_path)
    if isinstance(external, dict) and "was_running" not in external:
        external = {**external, "was_running": bool(external.get("was_running", False))}
    return external


def stop_external_game(project_path: str, *, timeout: float = 5.0) -> dict:
    """Stop a game launched by another process via authenticated bridge control.

    Discovers the live bridge through private control-directory metadata and
    issues ``control("quit")`` without first acquiring the owner-held project
    lock. After quit, waits for the endpoint to die, then acquires the lock and
    removes only schema-3 artifacts owned by the stopped session. A replacement
    session observed during lock contention is left untouched.
    """
    from renforge.bridge.client import BridgeConfig
    from renforge.bridge.control import read_bridge_info
    from renforge.bridge.launcher import ProjectBridgeLock, remove_bridge_artifacts
    from renforge.launch_env import LaunchError

    try:
        project = RenpyProject(Path(project_path))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    deadline = time.monotonic() + max(0.1, float(timeout))

    try:
        info = read_bridge_info(project.root, require_ready=True)
    except Exception:
        return {"ok": True, "was_running": False, "files_deleted": []}

    old_session_id = info.session_id
    remaining = max(0.05, deadline - time.monotonic())
    client = BridgeClient(
        BridgeConfig(
            host=info.host,
            port=info.port,
            token=info.token,
            timeout=remaining,
        )
    )

    try:
        reply = client.control("quit")
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "was_running": False,
        }

    if not (
        isinstance(reply, dict)
        and reply.get("ok") is True
        and reply.get("action") == "quit"
    ):
        error_msg = "bridge quit failed"
        if isinstance(reply, dict) and reply.get("error"):
            error_msg = str(reply.get("error"))
        return {"ok": False, "error": error_msg, "was_running": False}

    # Wait for the old endpoint to stop answering / metadata to leave ready.
    endpoint_dead = False
    while time.monotonic() < deadline:
        try:
            still = read_bridge_info(
                project.root,
                require_ready=True,
                expected_session_id=old_session_id,
            )
        except Exception:
            endpoint_dead = True
            break
        try:
            probe = BridgeClient(
                BridgeConfig(
                    host=still.host,
                    port=still.port,
                    token=still.token,
                    timeout=max(0.05, min(0.25, deadline - time.monotonic())),
                )
            )
            probe.ping()
        except Exception:
            endpoint_dead = True
            break
        time.sleep(0.05)
    if not endpoint_dead:
        return {
            "ok": False,
            "code": "BRIDGE_STOP_TIMEOUT",
            "error": "BRIDGE_STOP_TIMEOUT",
            "was_running": True,
        }

    lock = ProjectBridgeLock(project.root)
    while time.monotonic() < deadline:
        try:
            lock.acquire()
            break
        except LaunchError as exc:
            if getattr(exc, "code", None) != "BRIDGE_PROJECT_LOCKED":
                return {
                    "ok": False,
                    "code": getattr(exc, "code", None),
                    "error": str(exc),
                    "was_running": True,
                }
            # Lock held: re-check whether a replacement session took over.
            try:
                current = read_bridge_info(project.root, require_ready=True)
            except Exception:
                time.sleep(0.05)
                continue
            if current.session_id != old_session_id:
                try:
                    BridgeClient(
                        BridgeConfig(
                            host=current.host,
                            port=current.port,
                            token=current.token,
                            timeout=max(0.05, min(0.5, deadline - time.monotonic())),
                        )
                    ).ping()
                except Exception:
                    time.sleep(0.05)
                    continue
                return {
                    "ok": True,
                    "was_running": True,
                    "replacement_running": True,
                }
            time.sleep(0.05)
    else:
        return {
            "ok": False,
            "code": "BRIDGE_PROJECT_LOCKED",
            "error": "BRIDGE_PROJECT_LOCKED",
            "was_running": True,
        }

    removed: list[str] = []
    try:
        remove_bridge_artifacts(
            project.root,
            expected_session_id=old_session_id,
            removed=removed,
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "was_running": True,
            # A partial removal still deleted these; a retry cannot name them.
            "files_deleted": removed,
        }
    finally:
        lock.release()

    return {"ok": True, "was_running": True, "files_deleted": removed}


def stop_all() -> dict[str, dict[str, Any]]:
    """Stop every known launch/session once and map canonical project → result."""
    with _LAUNCH_LOCK:
        keys = sorted(set(_LAUNCHES.keys()) | set(_SESSIONS.keys()))
    results: dict[str, dict[str, Any]] = {}
    for key in keys:
        try:
            results[key] = stop_game(key)
        except Exception as exc:
            results[key] = {
                "ok": False,
                "was_running": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
    return results


def game_state(
    project_path: str,
    include: list[str] | tuple[str, ...] | None = None,
    *,
    state_profile: str | None = None,
    max_depth: int = 3,
    max_items: int = 50,
    max_output_bytes: int = 8192,
) -> dict:
    """Return live state, optionally filtered by ``state_profile``.

    When ``state_profile`` is omitted the full bridge payload is returned
    (backward compatible). Pass ``minimal`` / ``interaction`` / ``debug`` to
    drop the bulk store; ``full`` keeps it with serialization limits applied.
    """
    profile = normalize_state_profile(state_profile, default="full")
    if isinstance(profile, dict):
        return profile
    limits = validate_limit_args(
        max_depth=max_depth,
        max_items=max_items,
        max_output_bytes=max_output_bytes,
    )
    if isinstance(limits, dict):
        return limits
    depth, items, budget = limits

    # Metrics/audio remain opt-in via include for the bridge wire format.
    bridge_include = None
    if include is not None:
        sections = [name for name in include if name in ("metrics", "audio")]
        if sections:
            bridge_include = sections

    def _handler(client: BridgeClient) -> dict:
        raw = client.get_state(include=bridge_include)
        if profile == "full" and not include:
            return {"ok": True, **raw}
        state = compact_state(
            raw,
            profile=profile,
            include=include,
            max_depth=depth,
            max_items=items,
            max_output_bytes=budget,
        )
        return {"ok": True, "state_profile": profile, **state}

    return _with_client(project_path, _handler)


def inspect_screen(project_path: str, name: str) -> dict:
    """Inspect an active screen's scope and passed arguments."""
    if not isinstance(name, str) or not name.strip():
        return {"ok": False, "error": "screen name is required"}
    return _with_client(project_path, lambda c: c.inspect_screen(name.strip()))


def advance(project_path: str) -> dict:
    return _with_client(project_path, lambda c: c.advance())


# Say and label events already queued when a progression starts belong to that
# call. The cursor is the event_seq of the last observe or progression for
# this bridge process, kept per (project, bridge process) so a late write for
# an older process never resets a newer one's. A new launch starts again at
# zero.
_crossed_after: dict[tuple[str, tuple[str, int, str]], int] = {}
_crossed_lock = threading.Lock()
# Bridge processes whose cursor is kept per project; older ones are retired.
_CROSSED_SESSIONS_KEPT = 4


def _bridge_session(client: BridgeClient) -> tuple[str, int, str]:
    """The identity of the bridge process a client talks to: host, port and token."""
    config = client.config
    return (config.host, int(config.port), config.token)


def _owned_process(project_path, client):
    """The game process this server launched, when *client* talks to its bridge; else None."""
    session = _owned_session(project_path)
    if session is None:
        return None
    owner_client = getattr(session, "client", None)
    try:
        same = owner_client is client or _bridge_session(owner_client) == _bridge_session(client)
    except (AttributeError, TypeError, ValueError):
        same = False
    return getattr(session, "process", None) if same else None


def _crossed_since(project_path: str, client: BridgeClient) -> int:
    """The event cursor the last observe or progression of this bridge process reached (0 for a new one)."""
    return _crossed_after.get((_key(project_path), _bridge_session(client)), 0)


def _mark_crossed(project_path: str, client: BridgeClient, seq: Any) -> None:
    """Record *seq* as the event cursor already reported for this bridge process.

    The cursor never moves back for the same process: an older observation
    that finishes after a newer one keeps the newer cursor. A new bridge
    process starts again from *seq*, and a write for another process leaves
    this one's cursor alone. Only the last ``_CROSSED_SESSIONS_KEPT``
    processes written for a project are kept.
    """
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        return
    project = _key(project_path)
    key = (project, _bridge_session(client))
    with _crossed_lock:
        if _crossed_after.get(key, -1) >= seq:
            return
        # Re-inserted, so the dict's order is the order of the last write.
        _crossed_after.pop(key, None)
        _crossed_after[key] = seq
        same_project = [item for item in _crossed_after if item[0] == project]
        for retired in same_project[:-_CROSSED_SESSIONS_KEPT]:
            del _crossed_after[retired]


# A screenshot that does not decode; PIL raises OSError for a corrupt image.
_INVALID_SCREENSHOT = (ValueError, TypeError, OSError)


def _fetch_observation(client: BridgeClient, process: Any, *, screenshot: bool, deadline: float,
                       png_box: dict[str, bytes]) -> dict:
    """One observe for a settle or progression loop.

    Returns the raw snapshot with ``ok`` true, or a failure with ``ok`` false,
    a ``status`` and an ``error``. A screenshot it carries is kept in
    ``png_box["png"]`` (see :func:`_attach_png`). The status of a request
    that failed is :func:`failure_status`'s (``transport_error`` for a lost
    connection); a bridge that answered with an error, an unusable reply,
    or a screenshot that does not decode or was requested and not captured
    is ``bridge_error``: the bridge and the game are still running.
    """
    try:
        reply = client.observe(screenshot=screenshot, deadline=deadline)
    except BridgeError as exc:
        return {"ok": False, "status": failure_status(exc, process), "error": str(exc)}
    if not isinstance(reply, dict):
        return {"ok": False, "status": "bridge_error", "error": "observe reply must be an object"}
    if reply.get("ok") is False or reply.get("error"):
        return {"status": "bridge_error", **reply, "ok": False}
    try:
        raw, png = apply_screenshot(reply)
    except _INVALID_SCREENSHOT as exc:
        return {"ok": False, "status": "bridge_error", "error": f"invalid screenshot: {exc}"}
    if screenshot and not isinstance(png, bytes):
        # As observe refuses it: the bridge answered without the image.
        return {"ok": False, "status": "bridge_error", "error": "screenshot capture failed"}
    if isinstance(png, bytes):
        png_box["png"] = png
    raw["ok"] = True
    return raw


def _attach_png(result: dict, png_box: Mapping[str, bytes], snapshot: Mapping[str, Any] | None) -> None:
    """Return the kept screenshot with *result* only when it shows *snapshot*'s frame."""
    png = png_box.get("png")
    if png is not None and snapshot is not None and hashlib.sha256(png).hexdigest() == snapshot.get("frame_hash"):
        result["_png"] = png


def _observation_from_reply(reply: dict) -> dict:
    """Classify a bridge ``observe`` reply; a delivered PNG is bounded and kept in ``_png``."""
    if not isinstance(reply, dict):
        return {"ok": False, "error": "observe reply must be an object"}
    if reply.get("ok") is False or reply.get("error"):
        result = dict(reply)
        result["ok"] = False
        return result
    try:
        raw, png = apply_screenshot(reply)
    except _INVALID_SCREENSHOT as exc:
        return {"ok": False, "error": f"invalid screenshot: {exc}"}
    snapshot = classify(raw)
    snapshot["ok"] = True
    if png is not None:
        snapshot["_png"] = png
    return snapshot


def observe(project_path: str, *, screenshot: bool = True, deadline: float | None = None) -> dict:
    """Read one interaction snapshot for the agent. ``stable`` false is still returned.

    ``deadline`` (a ``time.monotonic()`` value) bounds the bridge request.
    A requested screenshot the bridge could not capture is an error.
    What the snapshot shows counts as reported: a later progression's
    ``crossed`` transcript starts after it.
    """
    return _observe(project_path, screenshot=screenshot, deadline=deadline, mark=True)


def _observe(project_path: str, *, screenshot: bool, deadline: float | None, mark: bool) -> dict:
    """Read one interaction snapshot; with ``mark`` move the transcript cursor to it.

    Only an observation the agent receives is marked. ``play``'s own looks
    (before continuing, and while a clicked-past line ends) are not, so the
    lines they pass stay in the progression's ``crossed`` transcript. A
    request one of those looks lost carries ``status``, as progression's
    reads do (:func:`failure_status`).
    """

    def _handler(client: BridgeClient) -> dict:
        try:
            reply = client.observe(screenshot=bool(screenshot), deadline=deadline)
        except BridgeError as exc:
            if mark:
                raise
            return {"ok": False, "error": str(exc),
                    "status": failure_status(exc, _owned_process(project_path, client))}
        snapshot = _observation_from_reply(reply if isinstance(reply, dict) else {})
        if screenshot and snapshot.get("ok") is True and "_png" not in snapshot:
            return {"ok": False, "error": "screenshot capture failed; observe again, "
                                          "or pass screenshot=false for the snapshot alone"}
        if mark and isinstance(reply, dict) and snapshot.get("ok") is not False:
            _mark_crossed(project_path, client, reply.get("event_seq"))
        return snapshot

    return _with_client(project_path, _handler)


KEY_CONTROL_PREFIX = "key/"

# Below this, what is left of a step's budget cannot carry one observation.
_MIN_SETTLE_SECONDS = 0.01

# The play step bounds progression by time alone: it asks for the bridge's
# largest step budget.
_PLAY_MAX_STEPS = 200


def _act(
    project_path: str,
    interaction: int | None = None,
    control_id: str | None = None,
    text: str | None = None,
    key: str | None = None,
    hold: bool | None = None,
    value: int | float | None = None,
    x: int | float | None = None,
    y: int | float | None = None,
    drop: str | None = None,
    *,
    session_id: str | None = None,
    observation_id: str | None = None,
    input_value: Any = None,
    submit: bool = True,
    screenshot: bool = True,
    max_steps: int = 30,
    timeout: float = 5.0,
) -> dict:
    """Act once, then progress to the next decision within a budget.

    A refused or uncertain input returns at once with the bridge's current
    observation. Input success stays distinct from follow-up failure: callers
    must never retry a successful action simply because the progression after
    it timed out.
    """
    payload = act_payload(
        interaction=interaction, control_id=control_id, text=text, key=key, hold=hold, value=value,
        x=x, y=y, drop=drop, session_id=session_id, observation_id=observation_id,
        input_value=input_value, submit=submit,
    )
    refusal = validate_act_payload(payload)
    if refusal:
        return {"ok": False, "error": refusal}
    if not all(isinstance(flag, bool) for flag in (submit, screenshot)):
        return {"ok": False, "error": "observation and input options must be booleans"}
    if not is_real_number(timeout) or not 0.1 <= timeout <= 120:
        return {"ok": False, "error": "timeout must be a number from 0.1 to 120 seconds"}
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 1 <= max_steps <= 200:
        return {"ok": False, "error": "max_steps must be an integer from 1 to 200"}

    def _handler(client: BridgeClient) -> dict:
        process = _owned_process(project_path, client)
        deadline = time.monotonic() + timeout
        try:
            result = client.send_act(payload, deadline=deadline)
        except BridgeError as exc:
            return {"ok": False, "action_outcome": "unknown", "retry_safe": False,
                    "error": str(exc), "observation_status": failure_status(exc, process),
                    "hint": "Observe before deciding whether to retry; the input may have taken effect."}
        result.setdefault("action_outcome", "refused" if result.get("ok") is False else "succeeded")
        if result["action_outcome"] == "unknown":
            result["observation_status"] = failure_status(BridgeError(str(result.get("error"))), process)
            result["hint"] = "Observe before deciding whether to retry; the input may have taken effect."
        if isinstance(result.get("observation"), dict):
            if result["action_outcome"] == "refused":
                # Returned to the agent as the current state, so its lines
                # count as reported, as an observe's do.
                _mark_crossed(project_path, client, result["observation"].get("event_seq"))
            result["observation"] = _observation_from_reply(result["observation"])
            if result["action_outcome"] == "refused":
                # A refusal returns at once with the current state: nothing
                # timed out, even when that state is mid-pause.
                result["observation_status"] = "ready"
                if result.get("error") == "unstable":
                    result.setdefault("hint", "The game is in a pause or transition that ends by itself; "
                                              "observe again in a moment, or continue without an id.")
            else:
                result["observation_status"] = "ready" if result["observation"].get("stable") else "timeout"
        if result.get("ok") is False or result.get("error"):
            return result
        # The public minimum budget applies to the call, not to what is left
        # of it: a short remainder still settles the frame.
        remaining = deadline - time.monotonic()
        if remaining < _MIN_SETTLE_SECONDS:
            result.update({"observation": None, "observation_status": "timeout",
                           "progress": {"ok": True, "stop": "timeout", "steps": 0,
                                        "observation_status": "timeout"}})
            return result
        progress = _advance_with_client(project_path, client, max_steps=max_steps,
                                        timeout=remaining, screenshot=screenshot)
        result["observation"] = progress.pop("observation", None)
        png = progress.pop("_png", None)
        if png is not None:
            result["_png"] = png
        result["progress"] = progress
        result["observation_status"] = progress.get("observation_status", "timeout")
        return result

    return _with_client(project_path, _handler)


def play(
    project_path: str,
    observation_id: str,
    control_id: str | None = None,
    value: Any = None,
    *,
    screenshot: bool = True,
    timeout: float = 30.0,
) -> dict:
    """The one play step: act on a control (or on nothing), then continue.

    ``control_id`` is an observed control or a physical key written as
    ``key/<name>``. ``value`` is the control's input: text for an input, a
    number for a bar, ``{"x", "y"}`` for a viewport, a control id for a drag
    target, or true/false to hold/release a key. With no control the game
    continues from the observed state. Either way progression stops at the
    next decision or when the time budget runs out.
    """
    if not isinstance(observation_id, str) or not observation_id:
        return {"ok": False, "error": "observation_id from renforge_observe is required"}
    if not is_real_number(timeout) or not 0.1 <= timeout <= 120:
        return {"ok": False, "error": "timeout must be a number from 0.1 to 120 seconds"}
    if not isinstance(screenshot, bool):
        return {"ok": False, "error": "screenshot must be a boolean"}
    common = {"observation_id": observation_id, "max_steps": _PLAY_MAX_STEPS,
              "timeout": timeout, "screenshot": screenshot}
    if control_id is None:
        if value is not None:
            return {"ok": False, "error": "value needs a control id"}
        return _play_continue(project_path, observation_id, screenshot=screenshot, timeout=timeout)
    if not isinstance(control_id, str) or not control_id:
        return {"ok": False, "error": "id must be a control id or key/<name>"}
    if control_id.startswith(KEY_CONTROL_PREFIX):
        if value is not None and not isinstance(value, bool):
            return {"ok": False, "error": "a key takes value true (hold), false (release), or nothing (tap)"}
        return _act(project_path, key=control_id[len(KEY_CONTROL_PREFIX):], hold=value, **common)
    deadline = time.monotonic() + timeout
    result = _act(project_path, control_id=control_id, input_value=value, **common)
    if result.get("error") == "missing":
        # A mistyped or remembered id: say so, and show what is there now.
        result["message"] = (f"{control_id!r} is not a control on the current screen; use an id from "
                             "the observation's controls or chrome, or key/<name>")
        if not result.get("observation") and time.monotonic() < deadline:
            # Within the caller's budget. Returned to the agent, so it
            # counts as reported.
            current = _observe(project_path, screenshot=False, deadline=deadline, mark=True)
            if current.get("ok") is not False and current.get("observation_id"):
                current.pop("ok", None)
                result["observation"] = current
    return result


def _play_continue(project_path: str, observation_id: str, *, screenshot: bool, timeout: float) -> dict:
    """:func:`play` with no control: continue from the observed state to the next decision.

    A line with optional buttons beside it is clicked past first. The top-level
    ``ok`` stays true when only RenForge's own progression check faulted.
    """
    # One deadline for the whole step: the first observe, the click past
    # a line, the wait for it to end, and progression.
    deadline = time.monotonic() + timeout
    current = _observe(project_path, screenshot=False, deadline=deadline, mark=False)
    if current.get("ok") is False:
        current.pop("status", None)
        return current
    # Continuing never picks a choice: progression stops at the next
    # decision from wherever the game is, so a stale observation is safe
    # here (a line that moves on by itself often makes it stale).
    stale = current.get("observation_id") != observation_id
    clicked_past = None
    # A look after the click that lost the bridge or the game.
    lost = None
    if current.get("forward") == "choose" and current.get("say_dismiss") == "dismiss":
        # A line with optional buttons beside it: continuing clicks past
        # the line as a reader would. Menus and inputs never accept this.
        def _dismiss(client: BridgeClient) -> dict:
            """Click past the observed line, guarded by its observation."""
            return client.dismiss_if(interaction=current["interaction"],
                                     observation_id=current["observation_id"],
                                     past_optional_controls=True, deadline=deadline)
        clicked_past = _with_client(project_path, _dismiss)
        if clicked_past.get("ok"):
            # The dismiss is queued; let the line end before progressing.
            until = min(deadline, time.monotonic() + min(2.0, timeout / 2))
            while time.monotonic() < until:
                now = _observe(project_path, screenshot=False, deadline=deadline, mark=False)
                if now.get("ok") is False and now.get("status") in ("transport_error", "exited", "crash"):
                    lost = now
                if now.get("ok") is False or now.get("interaction") != current["interaction"]:
                    break
                time.sleep(0.02)
    # Progression gets what the observe and the dismiss left of the
    # budget, even less than the public minimum: it still settles.
    remaining = deadline - time.monotonic()
    if remaining < _MIN_SETTLE_SECONDS and lost is not None:
        # No time to look again, but the last look already lost the bridge
        # or the game: that is the outcome, not a budget timeout.
        progress = {"ok": False, "stop": lost["status"], "steps": 0, "observation": None,
                    "observation_status": lost["status"], "error": lost.get("error")}
    elif remaining < _MIN_SETTLE_SECONDS:
        progress = {"ok": True, "stop": "timeout", "steps": 0, "observation": None,
                    "observation_status": "timeout"}
    else:
        progress = _advance(project_path, max_steps=_PLAY_MAX_STEPS, timeout=remaining, screenshot=screenshot,
                            deadline=deadline)
    # Top-level ok is the action, progress.ok the progression. Continuing
    # takes no action, so a fault in RenForge's own progression check
    # (stop "error" with progress.error) leaves ok true; other progression
    # failures (a lost bridge, a crash) still fail the step.
    faulted = progress.get("stop") == "error" and bool(progress.get("error"))
    result = {"ok": True if faulted else progress.get("ok", True), "action_outcome": "none",
              **({"continued_from_newer_state": True} if stale else {}),
              **({"clicked_past_line": bool(clicked_past.get("ok"))} if clicked_past else {}),
              "observation": progress.pop("observation", None),
              "observation_status": progress.get("observation_status")}
    png = progress.pop("_png", None)
    if png is not None:
        result["_png"] = png
    result["progress"] = progress
    observed = result["observation"] or {}
    if observed.get("game_error"):
        result["hint"] = ("The game raised an exception (observation.game_error) and shows Ren'Py's "
                          "error screen: choose its Rollback, Ignore, or Quit control.")
    elif (progress.get("stop") == "choose" and not progress.get("steps")
          and not (clicked_past or {}).get("ok")):
        # A line that ends on a click, held only by a modal screen shown
        # over it (a stats page opened from a HUD), continues once that
        # screen closes.
        over = [screen.get("name") for screen in observed.get("screens") or ()
                if isinstance(screen, dict) and screen.get("modal") is True]
        if over and observed.get("dialogue") and observed.get("say_dismiss") == "dismiss":
            result["hint"] = (f"The line waits under the modal screen {', '.join(map(str, over))}: "
                              "close it with one of its controls, then continue.")
        else:
            result["hint"] = "Nothing to continue: the game is waiting for one of its controls."
    return result


def _advance_until(
    project_path: str,
    max_steps: int = 30,
    timeout: float = 30.0,
    *,
    screenshot: bool = True,
) -> dict:
    """Progress with one bounded native skip to the next decision; never select a control."""
    if (isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 1 <= max_steps <= 200
            or not is_real_number(timeout) or not 0.1 <= timeout <= 120
            or not isinstance(screenshot, bool)):
        return {"ok": False, "stop": "invalid_arguments", "steps": 0, "observation": None,
                "error": "Require max_steps 1..200, timeout 0.1..120, and boolean screenshot"}
    return _advance(project_path, max_steps=max_steps, timeout=timeout, screenshot=screenshot)


def _advance(project_path: str, *, max_steps: int, timeout: float, screenshot: bool,
             deadline: float | None = None) -> dict:
    """:func:`_advance_until` on checked arguments; *timeout* may be what is left of a checked budget.

    With *deadline* (the caller's absolute end), opening the bridge client
    is charged to it: progression gets only what is left, and none starts
    when too little is.
    """
    try:
        client = _client(project_path)
    except BridgeNotRunningError as exc:
        return {"ok": False, "stop": "not_running", "steps": 0, "observation": None,
                "code": exc.code, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "stop": "transport_error", "steps": 0, "observation": None,
                "error": f"{type(exc).__name__}: {exc}"}
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout < _MIN_SETTLE_SECONDS:
            return {"ok": True, "stop": "timeout", "steps": 0, "observation": None,
                    "observation_status": "timeout"}
    return _advance_with_client(project_path, client, max_steps=max_steps, timeout=timeout,
                                screenshot=screenshot)


def _advance_with_client(project_path: str, client: BridgeClient, *, max_steps: int,
                         timeout: float, screenshot: bool = True) -> dict:
    """Run bounded native skip on *client*, settle the final frame, and report what was crossed.

    Returns ``ok``, ``stop``, ``steps``, the settled ``observation`` with its
    ``observation_status``, ``ending``, ``crossed`` (labels and lines, with
    ``seen`` on repeats) and ``crossed_truncated``, plus ``process``,
    ``last_observation`` and ``observation_error`` when they apply.
    """
    process = _owned_process(project_path, client)
    started = time.monotonic()
    wall_end = started + float(timeout)
    # Cleanup, final render, and transcript drain have their own share of the
    # caller's budget instead of attempting RPCs after progression used it all.
    reserve = min(2.0, max(0.05, timeout * 0.25))
    progress_end = wall_end - reserve
    png_box: dict[str, bytes] = {}
    frames: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    guard: dict[str, Any] = {}
    since = _crossed_since(project_path, client)
    cursor = since
    truncated = False
    # A failed poll loses nothing while a later one resumes from the cursor;
    # the transcript is short only if events left the buffer first, or the
    # last poll failed.
    poll_failed = False

    def collect():
        """Poll new say and label events into ``events`` and move the cursor."""
        nonlocal cursor, truncated, poll_failed
        try:
            polled = client.poll_events(cursor, deadline=min(wall_end, time.monotonic() + 1.0))
        except BridgeError:
            poll_failed = True
            return
        if not isinstance(polled, dict) or polled.get("ok") is False:
            poll_failed = True
            return
        poll_failed = False
        events.extend(polled.get("events") or [])
        truncated = truncated or bool(polled.get("truncated"))
        next_cursor = polled.get("cursor")
        if isinstance(next_cursor, int) and not isinstance(next_cursor, bool):
            cursor = next_cursor

    def fetch(want_image):
        """Observe once for progression or settling, keeping each new stable frame for the transcript."""
        request_end = min(wall_end, time.monotonic() + 5.0)
        if time.monotonic() < progress_end:
            request_end = min(request_end, progress_end)
        raw = _fetch_observation(client, process, screenshot=want_image and screenshot,
                                 deadline=request_end, png_box=png_box)
        if raw.get("ok") is False:
            return raw
        guard.update({name: raw.get(name) for name in ("session_id", "observation_id") if raw.get(name) is not None})
        seq = raw.get("event_seq")
        already = isinstance(seq, int) and not isinstance(seq, bool) and seq <= since
        identity = (raw.get("interaction"), raw.get("say_id"), raw.get("label"), raw.get("dialogue"))
        previous = (frames[-1].get("interaction"), frames[-1].get("say_id"), frames[-1].get("label"), frames[-1].get("dialogue")) if frames else None
        if raw.get("stable") is True and not already and identity != previous:
            frames.append({key: raw.get(key)
                           for key in ("label", "dialogue", "event_seq", "say_id", "interaction", "plain_text",
                                       "seen")})
        collect()
        return raw

    def nudge(interaction):
        """Click a stuck pause once through a dismiss that accepts a pending pause."""
        # A line still a pause after any short pause: the plain guard refuses
        # every unstable frame, so the one click has to accept the pause.
        try:
            return client.dismiss_if(interaction=interaction, deadline=progress_end, allow_pause=True, **guard)
        except BridgeError as exc:
            return {"ok": False, "status": failure_status(exc, process), "error": str(exc)}

    result = run_native_skip(client, fetch, max_steps=max_steps, deadline=progress_end,
                             total_deadline=wall_end, between=collect, nudge=nudge)
    final, status, error = settle(fetch, wall_end, screenshot=screenshot)
    final = _apply_settled_frame(result, final, status, error, process)
    _attach_png(result, png_box, final)
    collect()
    result["crossed"] = crossed_transcript(events, frames)
    result["crossed_truncated"] = truncated or poll_failed
    _mark_crossed(project_path, client, cursor)
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


def _apply_settled_frame(result: dict, final: dict | None, status: str, error: Any, process: Any) -> dict | None:
    """Put the settled frame on progression's *result* and work out its final ``stop`` and ``ok``.

    Adds ``observation``, ``observation_status`` and ``ending``, plus
    ``process``, ``last_observation`` and ``observation_error`` when they
    apply. Returns the frame that stays current: None when settling lost the
    bridge or the game.
    """
    prior = result.get("observation")
    if final is not None and status in ("transport_error", "exited", "crash"):
        # Frames settled, then the screenshot request lost the bridge or the
        # game: that frame is history, not a state to continue from. (A
        # bridge_error reply leaves it current: the bridge still runs.)
        prior, final = final, None
    result.update(observation=final, observation_status=status)
    result["ending"] = final["lifecycle"]["ending"] if final is not None and status == "ready" else None
    if final is not None and result.get("ok") and status == "ready":
        phase = final["lifecycle"]["phase"]
        if phase in ("ended", "main_menu"):
            result["stop"] = "end" if phase == "ended" else "main_menu"
        elif result.get("stop") in ("choose", "none", "unsupported"):
            # Construction can briefly expose an empty interaction before its
            # screen draws. Report the boundary established by the settled
            # frame, while retaining actual budget/failure stop reasons.
            boundary = progression_boundary(final)
            if boundary is not None:
                result["stop"] = boundary
    elif result.get("stop") == "end":
        # An earlier observation is historical if the final frame was lost.
        result["stop"] = status if status != "ready" else "timeout"
    if final is None and status == "transport_error" and result.get("ok"):
        # The bridge connection was lost while settling: there is nothing to
        # continue on. A bridge that answered with an error (bridge_error)
        # is still running and leaves progression's own result alone. An
        # earlier progression failure keeps its own stop and error.
        result.update(ok=False, stop="transport_error", ending=None)
    exited = process_exit(process)
    if exited is not None:
        result["process"] = exited
        if final is None:
            result.update(ok=False, stop="exited" if exited["exit_code"] == 0 else "crash", ending=None)
    if final is None and prior is not None:
        result["last_observation"] = prior
    if error:
        result["observation_error"] = error
    return final


def _next_cursor(project_path: str) -> int:
    try:
        reply = _client(project_path).poll_events(0)
        return int(reply.get("cursor") or 0)
    except Exception:
        return 0


def control(
    project_path: str,
    action: str,
    *,
    interaction_id: str | None = None,
    wait_for_effect: bool = False,
    effect_timeout: float = 5.0,
) -> dict:
    """Run a runtime control action, optionally waiting for a business effect."""

    def _handler(client: BridgeClient) -> dict:
        cursor = 0
        if wait_for_effect:
            try:
                cursor = int(client.poll_events(0).get("cursor") or 0)
            except Exception:
                cursor = 0
        reply = client.control(action, interaction_id=interaction_id)
        if not isinstance(reply, dict):
            return {"ok": False, "error": "control reply must be an object"}
        if reply.get("error") is not None and reply.get("ok") is not False:
            reply = dict(reply)
            reply["ok"] = False
        if wait_for_effect and reply.get("ok", True) and reply.get("error") is None:
            # Prefer the effect already returned by the bridge when present.
            if isinstance(reply.get("effect"), dict):
                return reply
            iid = reply.get("interaction_id") or interaction_id
            expected = expected_events_for_action(action)
            effect = _wait_for_business_effect(
                lambda since: client.poll_events(since),
                since=cursor,
                interaction_id=str(iid) if iid is not None else None,
                expected_types=expected,
                timeout=effect_timeout,
            )
            result = dict(reply)
            if effect.get("ok"):
                result["effect"] = effect.get("effect") or {
                    "event": effect.get("event"),
                }
                result["interaction_id"] = iid
            else:
                result["effect_wait"] = effect
            return result
        return reply

    return _with_client(project_path, _handler)


def send_input(
    project_path: str,
    *,
    text: str | None = None,
    key: str | None = None,
    scroll: dict[str, Any] | None = None,
    submit: bool = False,
) -> dict:
    """Send exactly one text, named-key, or logical-coordinate scroll input."""
    selected = [value is not None for value in (text, key, scroll)]
    if sum(selected) != 1:
        return {"ok": False, "error": "exactly one of text, key, or scroll is required"}
    if not isinstance(submit, bool):
        return {"ok": False, "error": "submit must be a boolean"}
    if key is not None and submit:
        return {"ok": False, "error": "submit is only valid with text input"}
    if scroll is not None and submit:
        return {"ok": False, "error": "submit is only valid with text input"}
    if text is not None and not isinstance(text, str):
        return {"ok": False, "error": "text must be a string"}
    if key is not None and (not isinstance(key, str) or not key.strip()):
        return {"ok": False, "error": "key must be a non-empty string"}
    if scroll is not None and not isinstance(scroll, dict):
        return {"ok": False, "error": "scroll must be an object with x, y, and direction"}
    return _with_client(
        project_path,
        lambda client: client.send_input(
            text=text,
            key=key,
            scroll=scroll,
            submit=submit,
        ),
    )


def _known_savedir(project_path: str | Path) -> str | None:
    """Return the savedir of the in-process session, when one is known."""
    key = _key(project_path)
    with _LAUNCH_LOCK:
        task = _LAUNCHES.get(key)
        session = task.session if task is not None else None
        if session is None:
            session = _SESSIONS.get(key)
    savedir = getattr(session, "temporary_savedir", None)
    return str(savedir) if savedir is not None else None


def _save_slot_with_receipt(
    project_path: str,
    slot: str,
    extra_info: str,
    client: BridgeClient,
) -> dict:
    """Save a slot and attach the external savedir as the write receipt."""
    reply = client.save_slot(slot, extra_info=extra_info)
    reply["files_touched"] = []
    if reply.get("ok"):
        savedir = reply.get("savedir")
        if not isinstance(savedir, str) or not savedir:
            savedir = _known_savedir(project_path)
        if savedir:
            # This path is outside the project (Ren'Py savedir), so it stays
            # absolute and is labeled by the explicit ``savedir`` field.
            reply["savedir"] = savedir
            reply["files_touched"] = [savedir]
    return reply


def saves_argument_error(
    action: str,
    *,
    slot: str | None,
    extra_info: str | None,
    regexp: str | None,
    slots: list[str] | None,
    pattern: str | None,
) -> dict | None:
    """Return the error ``saves`` gives for bad arguments, or ``None``.

    Every error for ``import`` carries ``SAVE_IMPORT_INVALID``: a dashboard
    relays it, and without a code it would read as a transport failure.
    """
    error = _saves_argument_error(
        action, slot=slot, extra_info=extra_info, regexp=regexp, slots=slots, pattern=pattern
    )
    if error is not None and action == "import":
        error.setdefault("code", "SAVE_IMPORT_INVALID")
    return error


def _saves_argument_error(
    action: str,
    *,
    slot: str | None,
    extra_info: str | None,
    regexp: str | None,
    slots: list[str] | None,
    pattern: str | None,
) -> dict | None:
    if action not in {"save", "load", "list", "list_user", "import"}:
        return {
            "ok": False,
            "error": "action must be one of: save, load, list, list_user, import",
        }

    if action in {"save", "load"}:
        if not isinstance(slot, str) or not slot.strip():
            return {"ok": False, "error": "slot is required for action '%s'" % action}
        slot_error = slot_name_error(slot)
        if slot_error is not None:
            # Ren'Py joins the slot onto its save folder, so a path would
            # reach any folder (the player's saves included).
            return {"ok": False, "code": "SAVE_SLOT_INVALID", "error": slot_error}
        if slots is not None:
            return {"ok": False, "error": "slots is only valid for action 'import'"}
    elif action == "import":
        if slot is not None and (not isinstance(slot, str) or not slot.strip()):
            return {"ok": False, "error": "slot must be a non-empty string"}
    elif slot is not None:
        return {"ok": False, "error": "slot is only valid for save, load, or import"}

    if action != "import" and slots is not None:
        return {"ok": False, "error": "slots is only valid for action 'import'"}
    if action != "save" and extra_info is not None:
        return {"ok": False, "error": "extra_info is only valid for action 'save'"}

    if action in {"save", "load", "list"} and pattern is not None:
        return {"ok": False, "error": "pattern is only valid for list_user or import"}
    if action in {"list_user", "import"} and regexp is not None:
        return {
            "ok": False,
            "error": "list_user and import take pattern, a glob such as `1-*`, not regexp",
        }
    if action in {"list_user", "import"}:
        # Capped here so an oversized selector never reaches a listing, a
        # glob compile, or a dashboard.
        error = selector_error(slot=slot, slots=slots, pattern=pattern)
        if error is not None:
            return {"ok": False, "code": "SAVE_IMPORT_INVALID", "error": error}
    return None


def saves(
    project_path: str,
    action: str,
    *,
    slot: str | None = None,
    extra_info: str | None = None,
    regexp: str | None = None,
    slots: list[str] | None = None,
    pattern: str | None = None,
) -> dict:
    """Save, load, or list named save slots, or copy selected host slots in.

    ``list`` filters with ``regexp``, which Ren'Py's own ``list_slots``
    applies in the game. ``list_user`` and ``import`` read host folders in
    this process, so they filter with a glob ``pattern`` instead.
    """
    error = saves_argument_error(
        action,
        slot=slot,
        extra_info=extra_info,
        regexp=regexp,
        slots=slots,
        pattern=pattern,
    )
    if error is not None:
        if action == "import":
            # An import that wrote nothing still reports its (empty) receipt.
            error.setdefault("files_touched", [])
        return error

    if action == "save":
        if regexp is not None:
            return {"ok": False, "error": "regexp is only valid for action 'list'"}
        if extra_info is not None and not isinstance(extra_info, str):
            return {"ok": False, "error": "extra_info must be a string"}
        return _with_client(
            project_path,
            lambda client: _save_slot_with_receipt(
                project_path, slot, extra_info or "", client
            ),
        )

    if action == "load":
        if regexp is not None:
            return {"ok": False, "error": "regexp is only valid for action 'list'"}
        return _with_client(project_path, lambda client: client.load_slot(slot))

    if regexp is not None and not isinstance(regexp, str):
        return {"ok": False, "error": "regexp must be a string"}

    if action == "list":
        return _with_client(project_path, lambda client: client.list_slots(regexp=regexp))

    try:
        # list_user only reads, so it must not create the project's .renforge.
        project = RenpyProject(Path(project_path), create_cache=action != "list_user")
    except Exception as exc:
        failure = {
            "ok": False,
            "code": "PROJECT_PATH_UNAVAILABLE",
            "error": f"{type(exc).__name__}: {exc}",
        }
        if action == "import":
            failure["files_touched"] = []
        return failure

    if action == "list_user":
        return list_host_slots(project.root, pattern=pattern)

    result = _import_into_owned_session(project.root, slot=slot, slots=slots, pattern=pattern)
    # Every import outcome is a write receipt (#116); [] means nothing was written.
    result.setdefault("files_touched", [])
    return result


def _import_into_owned_session(
    project_root: Path,
    *,
    slot: str | None,
    slots: list[str] | None,
    pattern: str | None,
) -> dict:
    session = _owned_session(project_root)
    destination = getattr(session, "temporary_savedir", None) if session is not None else None
    isolation = getattr(session, "isolation", None) if session is not None else None
    savedir_mode = getattr(isolation, "savedir_mode", None)
    if session is None or destination is None:
        return {
            "ok": False,
            "code": "NO_ISOLATED_SESSION",
            "error": "import requires an isolated launch; call renforge_launch first",
        }
    # Only a temporary session's own savedir takes imports: a savedir=<path>
    # folder is the agent's choice and may hold anyone's saves.
    session_root = getattr(isolation, "session_root", None)
    if savedir_mode != "temporary" or session_root is None:
        return {
            "ok": False,
            "code": "SAVE_IMPORT_NOT_ISOLATED",
            "error": (
                "import copies only into the savedir of a session launched with "
                "savedir='temporary'"
            ),
        }
    # Resolve only the shared temp folder (macOS /var -> /private/var). The
    # session's own root and savedir are walked without following links, so
    # one swapped for a link since launch is refused, not followed.
    root = Path(session_root)
    destination = root.parent.resolve() / root.name / SAVES_DIRNAME
    # Listing reads the game's own folders, which may be slow or hostile, so
    # it runs before the session is held open: only the copy delays a stop.
    selection = select_host_slots(project_root, slot=slot, slots=slots, pattern=pattern)
    if not selection.get("ok"):
        return selection
    # A stop waits for the copy, and a copy never starts after a stop.
    with session.holding_open() as session_open:
        if not session_open:
            return {
                "ok": False,
                "code": "NO_ISOLATED_SESSION",
                "error": "the session's save folder is gone; the session has stopped",
            }
        return import_selected_slots(selection, destination, project_root=project_root)


def list_choices(project_path: str) -> dict:
    """List the choices of the menu the game is showing now.

    They are the visible controls backed by the active Ren'Py menu's
    ``items``, whatever the menu screen is called (custom and NVL included).
    ``observation_id`` names the frame they were listed from: sent to
    select_choice with a listed ``index``, it refuses that index as stale
    once the frame changed.
    """

    def _handler(client: BridgeClient) -> dict:
        info = client.list_menu_choices_info()
        result: dict[str, Any] = {"ok": True, "choices": info.get("choices") or []}
        observation_id = info.get("observation_id")
        if isinstance(observation_id, str) and observation_id:
            result["observation_id"] = observation_id
        return result

    return _with_client(project_path, _handler)


def _classified_observation(reply: Any) -> Any:
    """``reply`` with a bridge observation it carries classified, as renforge_observe returns it.

    A refused click or choice carries the bridge's raw records of the
    current interaction; agents read them in the observation's shape.
    """
    if isinstance(reply, dict) and isinstance(reply.get("observation"), dict):
        reply = dict(reply)
        reply["observation"] = _observation_from_reply(reply["observation"])
        reply["observation"].pop("_png", None)
    return reply


def select_choice(project_path: str, text: str | None = None, index: int | None = None,
                  *, interaction: int | None = None, session_id: str | None = None,
                  observation_id: str | None = None) -> dict:
    """Select one choice of the current menu by its ``text`` or listed ``index``.

    ``interaction``, ``session_id`` and ``observation_id`` (from an
    observation) make the selection refuse with ``stale`` when the game has
    moved on since. A caption that more than one control shares needs its
    ``index``. A refusal comes back as ``ok`` false with the bridge's reason.
    """
    guards = {key: value for key, value in dict(interaction=interaction, session_id=session_id,
              observation_id=observation_id).items() if value is not None}
    return _with_client(project_path, lambda c: _classified_observation(
        c.select_choice(text=text, index=index, **guards)))


def list_ui_elements(
    project_path: str,
    *,
    screen: str | None = None,
    text: str | None = None,
    element_type: str | None = None,
) -> dict:
    """List visible focusable Ren'Py controls and screen-space bounds."""

    def _handler(client: BridgeClient) -> dict:
        info_method = getattr(client, "list_ui_elements_info", None)
        if callable(info_method):
            info = info_method(
                screen=screen,
                text=text,
                element_type=element_type,
            )
        else:
            # Keep dashboard/older bridge fakes compatible while the frame
            # metadata remains available when supported by the bridge.
            info = {
                "elements": client.list_ui_elements(
                    screen=screen,
                    text=text,
                    element_type=element_type,
                )
            }
        return {
            "ok": True,
            **info,
        }

    return _with_client(project_path, _handler)


def click_element(
    project_path: str,
    text: str | None = None,
    id: str | None = None,
    *,
    screen: str | None = None,
    exact: bool = False,
    element_id: str | None = None,
    expected_frame_id: str | None = None,
    interaction_id: str | None = None,
    wait_for_effect: bool = False,
    effect_timeout: float = 5.0,
) -> dict:
    """Click a visible control by semantic text or an ID from list_ui_elements or observe.

    A refusal for an unsettled frame carries the current ``observation``.

    When ``wait_for_effect`` is true, poll business events correlated to this
    click (e.g. ``quick_save.completed``) for up to ``effect_timeout`` seconds.
    Without ``interaction_id``, the click gets its own, returned with the
    effect. Only an event carrying the click's id satisfies the wait, not
    another click's event or an uncorrelated one.
    """

    def _handler(client: BridgeClient) -> dict:
        cursor = 0
        own_id = interaction_id
        if wait_for_effect:
            try:
                cursor = int(client.poll_events(0).get("cursor") or 0)
            except Exception:
                cursor = 0
            if own_id is None:
                # The wait accepts only this click's events, not a matching
                # event from another click on the same game.
                own_id = f"click_element-{uuid.uuid4().hex}"
        kwargs: dict[str, Any] = {
            "text": text,
            "id": id,
            "screen": screen,
            "exact": exact,
            "element_id": element_id,
        }
        if expected_frame_id is not None:
            kwargs["expected_frame_id"] = expected_frame_id
        if own_id is not None:
            kwargs["interaction_id"] = own_id
        reply = client.click_element(**kwargs)
        if not wait_for_effect or not isinstance(reply, dict) or not reply.get("ok", True):
            return reply
        iid = reply.get("interaction_id") or own_id
        action_name = None
        element = reply.get("element") if isinstance(reply.get("element"), dict) else {}
        action_name = reply.get("action") or element.get("action")
        expected = expected_events_for_action(action_name)
        if not expected:
            return reply
        effect = _wait_for_business_effect(
            lambda since: client.poll_events(since),
            since=cursor,
            interaction_id=str(iid) if iid is not None else None,
            expected_types=expected,
            timeout=effect_timeout,
            # The bridge correlates every event a click emits; an uncorrelated
            # one (a skip the game started itself) is not this click's.
            require_correlation=iid is not None,
        )
        result = dict(reply)
        if effect.get("ok"):
            result["effect"] = effect.get("effect") or {"event": effect.get("event")}
            result["interaction_id"] = iid
        else:
            result["effect_wait"] = effect
        return result

    return _with_client(
        project_path,
        lambda client: _classified_observation(_handler(client)),
    )


_EDITOR_ACTIONS = frozenset({"status", "select", "save"})
_EDITOR_ANALYSIS_WAIT_SECONDS = 5.0
_EDITOR_SAVE_WAIT_SECONDS = 30.0
# Kept below the bridge's 35 s request budget so the tool always stops before
# the engine does, and reports a timeout instead of racing the socket.
_EDITOR_DRY_RUN_WAIT_SECONDS = 30.0
_EDITOR_STATUS_RPC = "editor_task0_status"
_EDITOR_SELECT_RPC = "editor_task0_select"
_EDITOR_SAVE_RPC = "editor_task0_save"


def _editor_lock_code(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        code = value.get("code")
        return str(code) if code else None
    return str(value)


def _editor_frame_guard(client: BridgeClient, expected_frame_id: str | None) -> dict | None:
    if expected_frame_id in (None, ""):
        return None
    digest = client.screenshot_hash()
    expected = str(expected_frame_id).strip()
    if expected.casefold().startswith("sha256:"):
        expected = expected.split(":", 1)[1].strip()
    if expected.casefold() == digest.casefold():
        return None
    return {
        "ok": False,
        "error": "expected_frame_id guard failed",
        "frame_id": digest,
    }


def _editor_logical_point(
    client: BridgeClient,
    x: int | float,
    y: int | float,
    coordinate_space: str,
) -> tuple[int, int] | dict:
    space = str(coordinate_space or "logical").casefold()
    if space not in {"logical", "screenshot"}:
        return {"ok": False, "error": "coordinate_space must be logical or screenshot"}
    try:
        px, py = int(round(float(x))), int(round(float(y)))
    except (TypeError, ValueError, OverflowError):
        return {"ok": False, "error": "x and y must be numbers"}
    if px < 0 or py < 0:
        return {"ok": False, "error": "coordinates must be non-negative"}
    if space == "logical":
        return px, py
    converted = client.eval_expr(
        f"list(_renforge_to_logical_coordinates({px}, {py}, 'screenshot')[:2])"
    )
    if (
        not isinstance(converted, (list, tuple))
        or len(converted) != 2
        or converted[0] is None
        or converted[1] is None
    ):
        return {"ok": False, "error": "screenshot coordinate space is unavailable"}
    return int(round(float(converted[0]))), int(round(float(converted[1])))


_EDITOR_DRY_RUN_FIELDS = (
    "state",
    "source_relative_path",
    "original_sha256",
    "staged_sha256",
    "changed",
    "diff",
    "diff_format",
    "diff_truncated",
    "diff_bytes",
    "diff_encoding",
)


def _editor_public_view(
    raw: dict[str, Any],
    *,
    action: str,
    frame_id: str | None = None,
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "ok": bool(raw.get("ok", True)) and raw.get("error") is None,
        "action": action,
        "active": bool(raw.get("active")),
        "selected_widget_id": raw.get("selected_widget_id"),
        "selected_source_position": raw.get("selected_source_position"),
        "preview_position": raw.get("preview_position"),
        "selected_source_size": raw.get("selected_source_size"),
        "preview_size": raw.get("preview_size"),
        "lock_reason": _editor_lock_code(raw.get("selected_lock_reason") or raw.get("lock_reason")),
        "capabilities": dict(raw.get("capabilities") or {}),
        "frame_id": frame_id,
        "save_enabled": bool(raw.get("save_enabled")),
        "status_code": raw.get("status_code"),
        "dirty_target_count": int(raw.get("dirty_target_count") or 0),
        "dry_run": False,
    }
    # A preview result belongs to the save call that asked for it. Status
    # stays a pure observation: it neither reports a stale diff nor turns
    # ok:false because an earlier preview failed.
    if action == "save":
        dry_run_result = raw.get("dry_run_result")
        if isinstance(dry_run_result, dict):
            view["ok"] = True
            view["dry_run"] = True
            for field_name in _EDITOR_DRY_RUN_FIELDS:
                view[field_name] = dry_run_result.get(field_name)
        dry_run_error = raw.get("dry_run_error")
        if dry_run_error:
            view["ok"] = False
            view["dry_run"] = True
            view["error"] = str(dry_run_error)
    if raw.get("error") is not None:
        view["ok"] = False
        view["error"] = raw["error"]
    return view


def _editor_saved_paths(raw: dict[str, Any]) -> list[str]:
    """Return the project-relative source path of the commit this save produced.

    Editor transaction records store ``source_relative_path`` relative to the
    ``game/`` directory (for example ``screens.rpy``). Every receipt is
    project-relative, so always add the ``game/`` base: ``game/hud.rpy`` is
    the file ``game/game/hud.rpy``.
    A record that is absolute or escapes its own base is not a shape this
    contract can describe, so no receipt is emitted rather than a guessed one.
    """
    commit = raw.get("last_commit_status")
    if not isinstance(commit, dict):
        return []
    if commit.get("state") not in {"published", "committed"}:
        return []
    source = commit.get("source_relative_path")
    if not isinstance(source, str) or not source:
        return []
    normalized = source.replace("\\", "/").removeprefix("./")
    parts = normalized.split("/")
    if not normalized or normalized.startswith("/") or ":" in parts[0] or ".." in parts:
        return []
    return ["game/" + normalized]


def _editor_read_status(client: BridgeClient) -> dict[str, Any]:
    reply = client.request(_EDITOR_STATUS_RPC, {})
    if not isinstance(reply, dict):
        return {"ok": False, "error": "editor status unavailable"}
    return reply


def _editor_ensure_active(client: BridgeClient) -> dict[str, Any] | None:
    status = _editor_read_status(client)
    if status.get("error"):
        return status
    if status.get("active"):
        return None
    activated = client.eval_expr("_renforge_editor_activate()")
    if isinstance(activated, dict) and activated.get("ok") is False:
        return activated
    return None


def _editor_wait_until_analyzed(client: BridgeClient) -> dict[str, Any]:
    deadline = time.monotonic() + _EDITOR_ANALYSIS_WAIT_SECONDS
    last = _editor_read_status(client)
    while time.monotonic() < deadline:
        if _editor_lock_code(last.get("selected_lock_reason")) != "ANALYZING":
            return last
        time.sleep(0.05)
        last = _editor_read_status(client)
    return last


def _save_settled(status: dict[str, Any]) -> bool:
    in_progress = bool(status.get("save_in_progress") or status.get("save_requested"))
    return bool(status.get("save_error")) or not in_progress


def _editor_wait_until_save_settled(client: BridgeClient) -> dict[str, Any]:
    # reload_script() resets the one-shot bridge socket while Save commits.
    # Status is idempotent, so ride out that reset instead of failing the save.
    return poll_command(
        client,
        _EDITOR_STATUS_RPC,
        _save_settled,
        timeout=_EDITOR_SAVE_WAIT_SECONDS,
        pause=0.1,
        payload={},
    )


def _editor_wait_until_dry_run_settled(client: BridgeClient) -> dict[str, Any]:
    """Poll until a preview result/error lands, never a real save outcome."""
    deadline = time.monotonic() + _EDITOR_DRY_RUN_WAIT_SECONDS
    last = _editor_read_status(client)
    while time.monotonic() < deadline:
        if last.get("dry_run_result") is not None or last.get("dry_run_error"):
            return last
        if not (last.get("save_in_progress") or last.get("save_requested")):
            return last
        time.sleep(0.1)
        last = _editor_read_status(client)
    return last


def editor(
    project_path: str,
    action: str,
    *,
    x: int | float | None = None,
    y: int | float | None = None,
    coordinate_space: str = "logical",
    expected_frame_id: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Public Live Editor host: status, overlay select, overlay Save."""

    def _handler(client: BridgeClient) -> dict:
        if action not in _EDITOR_ACTIONS:
            return {"ok": False, "error": "action must be status, select, or save"}
        if dry_run and action != "save":
            return {"ok": False, "error": "dry_run is only valid with action=save"}
        if dry_run and (x is not None or y is not None):
            return {
                "ok": False,
                "dry_run": True,
                "error": "dry_run cannot be combined with x/y; it applies nothing",
            }
        frame_id = client.screenshot_hash()
        if action == "status":
            return _editor_public_view(_editor_read_status(client), action=action, frame_id=frame_id)

        guard = _editor_frame_guard(client, expected_frame_id)
        if guard is not None:
            return guard

        if action == "select":
            if x is None or y is None:
                return {"ok": False, "error": "select requires x and y"}
            point = _editor_logical_point(client, x, y, coordinate_space)
            if isinstance(point, dict):
                return point
            activated = _editor_ensure_active(client)
            if activated is not None:
                return _editor_public_view(activated, action=action, frame_id=frame_id)
            select_reply = client.request(
                _EDITOR_SELECT_RPC,
                {"x": point[0], "y": point[1], "coordinate_space": "logical"},
            )
            if not isinstance(select_reply, dict):
                return {"ok": False, "error": "editor select unavailable"}
            if select_reply.get("ok") is False and select_reply.get("error"):
                view = _editor_public_view(select_reply, action=action, frame_id=frame_id)
                return view
            settled = _editor_wait_until_analyzed(client)
            return _editor_public_view(settled, action=action, frame_id=client.screenshot_hash())

        activated = _editor_ensure_active(client)
        if activated is not None:
            return _editor_public_view(activated, action=action, frame_id=frame_id)
        current = _editor_wait_until_analyzed(client)
        if dry_run and current.get("dry_run_supported") is not True:
            # An older bridge ignores the dry_run payload and performs a real
            # save. Refuse before sending anything: this session may be a
            # pre-upgrade process that renforge_launch reused.
            return {"ok": False, "dry_run": True, "error": "DRY_RUN_UNSUPPORTED"}
        lock = _editor_lock_code(current.get("selected_lock_reason"))
        if lock:
            view = _editor_public_view(current, action=action, frame_id=frame_id)
            view["ok"] = False
            view["error"] = lock
            return view
        if x is not None and y is not None:
            caps = dict(current.get("capabilities") or {})
            if caps.get("move") is not True:
                view = _editor_public_view(current, action=action, frame_id=frame_id)
                view["ok"] = False
                view["error"] = "MOVE_UNSUPPORTED"
                return view
            point = _editor_logical_point(client, x, y, coordinate_space)
            if isinstance(point, dict):
                return point
            client.eval_expr(
                f"_renforge_editor_apply_preview({point[0]}, {point[1]}, shift=False)"
            )
        save_reply = client.request(_EDITOR_SAVE_RPC, {"dry_run": True} if dry_run else {})
        if not isinstance(save_reply, dict):
            return {"ok": False, "error": "editor save unavailable"}
        if save_reply.get("ok") is False:
            view = _editor_public_view(current, action=action, frame_id=frame_id)
            view["ok"] = False
            view["dry_run"] = dry_run
            error = save_reply.get("error") or "SAVE_UNAVAILABLE"
            if error == "SAVE_UNAVAILABLE" and int(current.get("dirty_target_count") or 0) == 0:
                error = "NO_INTENTS"
            view["error"] = error
            return view
        if dry_run and save_reply.get("dry_run") is not True:
            # Defense in depth: a bridge that accepted the RPC but did not
            # acknowledge preview-only mode must not be reported as a preview.
            return {"ok": False, "dry_run": True, "error": "DRY_RUN_UNSUPPORTED"}
        if dry_run:
            settled = _editor_wait_until_dry_run_settled(client)
            view = _editor_public_view(settled, action=action, frame_id=client.screenshot_hash())
            if settled.get("dry_run_result") is None and not settled.get("dry_run_error"):
                view["ok"] = False
                view["dry_run"] = True
                view["error"] = "DRY_RUN_TIMEOUT"
            return view
        settled = _editor_wait_until_save_settled(client)
        view = _editor_public_view(settled, action=action, frame_id=client.screenshot_hash())
        if settled.get("save_error"):
            view["ok"] = False
            view["error"] = settled.get("save_error")
        elif settled.get("save_in_progress") or settled.get("save_requested"):
            view["ok"] = False
            view["error"] = "SAVE_TIMEOUT"
        else:
            saved_paths = _editor_saved_paths(settled)
            if saved_paths:
                view["files_touched"] = saved_paths
        return view

    return _with_client(project_path, _handler)


def click_at(
    project_path: str,
    x: int | float,
    y: int | float,
    *,
    expected_screenshot: str | dict[str, Any] | None = None,
    expected_state: dict[str, Any] | None = None,
    expected_screenshot_hash: str | None = None,
    expected_frame_id: str | dict[str, Any] | None = None,
    coordinate_space: str = "logical",
) -> dict:
    """Click screen coordinates with optional screenshot/state guards.

    ``expected_frame_id`` may be an observation's ``frame`` descriptor; see
    :meth:`BridgeClient.click_at`.
    """
    def _handler(client: BridgeClient) -> dict:
        kwargs: dict[str, Any] = {}
        if expected_screenshot is not None:
            kwargs["expected_screenshot"] = expected_screenshot
        if expected_state is not None:
            kwargs["expected_state"] = expected_state
        if expected_screenshot_hash is not None:
            kwargs["expected_screenshot_hash"] = expected_screenshot_hash
        if expected_frame_id is not None:
            kwargs["expected_frame_id"] = expected_frame_id
        kwargs["coordinate_space"] = coordinate_space
        return client.click_at(x, y, **kwargs)

    return _with_client(
        project_path,
        _handler,
    )


def hit_test(
    project_path: str,
    x: int | float,
    y: int | float,
    *,
    coordinate_space: str = "logical",
) -> dict:
    """Inspect the interactive focus stack at a logical (or screenshot) point."""

    def _handler(client: BridgeClient) -> dict:
        hit_method = getattr(client, "hit_test", None)
        if not callable(hit_method):
            return {"ok": False, "error": "bridge client does not support hit_test"}
        return hit_method(x, y, coordinate_space=coordinate_space)

    return _with_client(project_path, _handler)


def hover_element(
    project_path: str,
    text: str | None = None,
    id: str | None = None,
    *,
    screen: str | None = None,
    exact: bool = False,
    element_id: str | None = None,
    expected_frame_id: str | None = None,
) -> dict:
    """Move the pointer over a visible control without clicking it."""

    def _handler(client: BridgeClient) -> dict:
        return client.hover_element(
            text=text,
            id=id,
            screen=screen,
            exact=exact,
            element_id=element_id,
            expected_frame_id=expected_frame_id,
        )

    return _with_client(project_path, _handler)


def get_ui_element_bounds(
    project_path: str,
    text: str | None = None,
    id: str | None = None,
    *,
    screen: str | None = None,
    exact: bool = False,
    element_id: str | None = None,
    expected_frame_id: str | None = None,
) -> dict:
    """Return focus and painted bounds for a visible UI element."""
    return _with_client(
        project_path,
        lambda c: c.get_ui_element_bounds(
            text=text,
            id=id,
            screen=screen,
            exact=exact,
            element_id=element_id,
            expected_frame_id=expected_frame_id,
        ),
    )


def get_displayable_bounds(
    project_path: str,
    tag: str,
    *,
    layer: str | None = None,
) -> dict:
    """Return the rendered bounds of a shown image tag in logical coordinates."""
    return _with_client(
        project_path,
        lambda c: c.get_displayable_bounds(tag, layer=layer),
    )


def position_element(
    project_path: str,
    tag: str,
    *,
    layer: str | None = None,
    **placement: float,
) -> dict:
    """Reposition a shown image tag at runtime and return its new bounds."""
    return _with_client(
        project_path,
        lambda c: c.position_element(tag, layer=layer, **placement),
    )


def eval_expr(project_path: str, expr: str) -> dict:
    return _with_client(project_path, lambda c: {"ok": True, "value": c.eval_expr(expr)})


def get_var(project_path: str, name: str) -> dict:
    return _with_client(project_path, lambda c: {"ok": True, "value": c.get_var(name)})


def is_variable_name(name: Any) -> bool:
    """True for a name game code can read as a store variable.

    The bridge setattr()s any string on the store, so "a.b" or "class" would
    be written under that literal name and change nothing the game reads.
    """
    return isinstance(name, str) and name.isidentifier() and not keyword.iskeyword(name)


def set_var(project_path: str, name: str, value: Any) -> dict:
    if not is_variable_name(name):
        return {"ok": False, "error": "name must be a Python identifier that is not a keyword", "name": name}
    return _with_client(project_path, lambda c: c.set_var(name, value))


def poll_events(project_path: str, since: int = 0) -> dict:
    return _with_client(project_path, lambda c: {"ok": True, **c.poll_events(since)})


def _tail_project_file(project_root: Path, filename: str, max_lines: int = 100) -> dict | None:
    """Read a bounded tail from a project-root diagnostic file."""
    path = (project_root / filename).resolve()
    try:
        path.relative_to(project_root)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        mtime = path.stat().st_mtime
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            lines = deque(handle, maxlen=max_lines)
    except OSError:
        return None
    return {"name": filename, "tail": "".join(lines), "mtime": mtime}


def _error_files(project_path: str) -> dict:
    project_root = Path(project_path).expanduser().resolve()
    files = []
    for filename in ("traceback.txt", "errors.txt", "log.txt"):
        record = _tail_project_file(project_root, filename)
        if record is not None:
            files.append(record)

    result: dict[str, Any] = {"ok": True, "events": [], "files": files}
    session = _SESSIONS.get(_key(project_root))
    if session is not None:
        try:
            exit_code = session.process.poll()
        except Exception:
            exit_code = None
        if exit_code is not None:
            result["exit_code"] = exit_code
    if not files:
        result["message"] = "no errors found"
    return result


def get_errors(project_path: str, since: int = 0) -> dict:
    """Return recent bridge errors or bounded crash diagnostics from disk."""
    try:
        cursor = int(since)
    except (TypeError, ValueError):
        return {"ok": False, "error": "since must be an integer"}
    if cursor < 0:
        return {"ok": False, "error": "since must be non-negative"}

    try:
        reply = _client(project_path).poll_events(cursor)
        events = reply.get("events", [])
        if not isinstance(events, list):
            events = []
        errors = [
            event
            for event in events
            if isinstance(event, dict)
            # bridge.error: a bridge fault in an engine callback (the game ran on).
            and str(event.get("type", "")).lower() in {"error", "exception", "bridge.error"}
        ]
        return {"ok": True, "events": errors, "cursor": reply.get("cursor", cursor)}
    except Exception:
        return _error_files(project_path)


def wait_until(
    project_path: str,
    *,
    label: str | None = None,
    screen: str | None = None,
    expr: str | None = None,
    timeout: float = 30.0,
    interval: float = 0.5,
    state_profile: str = "interaction",
    include: list[str] | tuple[str, ...] | None = None,
    max_depth: int = 3,
    max_items: int = 50,
    max_output_bytes: int = 8192,
) -> dict:
    """Poll exactly one live-game condition until it matches or times out.

    Returns a compact ``state`` by default (``state_profile='interaction'``).
    Pass ``state_profile='full'`` only when the complete store is required.
    """
    conditions = [("label", label), ("screen", screen), ("expr", expr)]
    selected = [(name, value) for name, value in conditions if value is not None]
    if len(selected) != 1:
        return {"ok": False, "error": "exactly one of label, screen, expr is required"}
    condition, value = selected[0]
    if not isinstance(value, str) or not value.strip():
        return {"ok": False, "error": "%s must be a non-empty string" % condition}

    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return {"ok": False, "error": "timeout must be a finite non-negative number"}
    if not math.isfinite(float(timeout)) or timeout < 0 or timeout > 120:
        return {"ok": False, "error": "timeout must be between 0 and 120 seconds"}
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        return {"ok": False, "error": "interval must be a finite non-negative number"}
    if not math.isfinite(float(interval)) or interval < 0:
        return {"ok": False, "error": "interval must be a finite non-negative number"}

    profile = normalize_state_profile(state_profile, default="interaction")
    if isinstance(profile, dict):
        return profile
    limits = validate_limit_args(
        max_depth=max_depth,
        max_items=max_items,
        max_output_bytes=max_output_bytes,
    )
    if isinstance(limits, dict):
        return limits
    depth, items, budget = limits

    try:
        client = _client(project_path)
    except BridgeNotRunningError as exc:
        return {"ok": False, "code": exc.code, "error": str(exc)}
    except FileNotFoundError:
        return {"ok": False, "error": "no running game (bridge not found); call renforge_launch first"}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    started = time.monotonic()
    deadline = started + float(timeout)
    while True:
        try:
            state = client.get_state()
            if not isinstance(state, dict):
                return {"ok": False, "error": "bridge state must be an object"}
            if condition == "label":
                matched = state.get("current_label") == value
            elif condition == "screen":
                matched = bool(client.eval_expr("renpy.get_screen(%r) is not None" % value))
            else:
                matched = bool(client.eval_expr(value))
        except BridgeError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        elapsed = time.monotonic() - started
        compact = compact_state(
            state,
            profile=profile,
            include=include,
            max_depth=depth,
            max_items=items,
            max_output_bytes=budget,
        )
        matched_info: dict[str, Any] | str = {
            "type": condition,
            "value": value,
        }
        if matched:
            return {
                "ok": True,
                "matched": matched_info,
                "elapsed": elapsed,
                "elapsed_ms": int(elapsed * 1000),
                "state_profile": profile,
                "state": compact,
            }
        if elapsed >= float(timeout):
            return {
                "ok": False,
                "error": "timeout",
                "elapsed": elapsed,
                "elapsed_ms": int(elapsed * 1000),
                "state_profile": profile,
                "state": compact,
            }

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "ok": False,
                "error": "timeout",
                "elapsed": elapsed,
                "elapsed_ms": int(elapsed * 1000),
                "state_profile": profile,
                "state": compact,
            }
        sleep_interval = float(interval) if interval > 0 else 0.001
        time.sleep(min(sleep_interval, remaining))


def screenshot_png(project_path: str, width: int = 0, height: int = 0) -> bytes:
    """Return the current frame as PNG bytes (raises if no game is running)."""
    return _client(project_path).screenshot(width, height)


def run_autopilot(project_path: str, version: str = "stable", max_runs: int = 16, max_steps: int = 60) -> dict:
    """Explore the game's branches and return a coverage/crash report."""
    try:
        project = RenpyProject(Path(project_path))
        sdk = get_or_install_sdk(version, project_root=project.abs_root)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    # Autopilot launches its own throwaway sessions; free any manual one first.
    stop_game(project_path)
    try:
        return _autopilot(sdk, project, max_runs=max_runs, max_steps=max_steps)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _scenario_collect_failure(
    project_path: str,
    *,
    step_index: int,
    expected: Any,
    actual: Any,
    last_action: str | None,
) -> dict[str, Any]:
    """Gather a compact diagnostic payload when a scenario step fails."""
    diag: dict[str, Any] = {
        "failed_step": step_index,
        "expected": expected,
        "actual": actual,
        "last_action": last_action,
    }
    try:
        state = game_state(
            project_path,
            state_profile="interaction",
            max_output_bytes=4096,
        )
        if state.get("ok"):
            diag["state"] = {
                key: state.get(key)
                for key in (
                    "current_label",
                    "menu",
                    "showing_tags",
                    "dialogue",
                    "variables",
                )
                if key in state
            }
            diag["current_label"] = state.get("current_label")
    except Exception as exc:
        diag["state_error"] = f"{type(exc).__name__}: {exc}"
    try:
        choices = list_choices(project_path)
        if choices.get("ok"):
            diag["choices"] = choices.get("choices", [])
    except Exception:
        pass
    try:
        errors = get_errors(project_path)
        if errors.get("ok") and errors.get("events"):
            diag["errors"] = errors.get("events")[:5]
    except Exception:
        pass
    try:
        events = poll_events(project_path)
        if events.get("ok"):
            recent = events.get("events") or []
            if isinstance(recent, list):
                diag["recent_events"] = recent[-5:]
    except Exception:
        pass
    try:
        png = screenshot_png(project_path)
        _, path = write_project_capture(
            project_path,
            "scenario-failure-step-%s" % step_index,
            png,
        )
        diag["screenshot"] = str(path)
    except Exception as exc:
        diag["screenshot_error"] = f"{type(exc).__name__}: {exc}"
    return diag


def _scenario_step_timeout(step: dict[str, Any], default: float) -> float:
    for key in ("timeout", "step_timeout"):
        if key in step and step[key] is not None:
            try:
                return float(step[key])
            except (TypeError, ValueError):
                return default
    return default


def run_scenario(
    project_path: str,
    steps: list[dict[str, Any]] | None = None,
    *,
    name: str = "scenario",
    timeout: float = 30.0,
    stop_on_failure: bool = True,
    state_profile: str = "minimal",
    capture_on_failure: bool = True,
) -> dict:
    """Execute a bounded sequence of live interactions and assertions.

    Supported step keys (exactly one action per step): set, eval, click,
    click_at, advance, scroll, wait, assert, select_choice, capture, save, load,
    control, send_input.
    """
    if steps is None:
        steps = []
    if not isinstance(steps, list):
        return {"ok": False, "error": "steps must be a list"}
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return {"ok": False, "error": "timeout must be a finite non-negative number"}
    if not math.isfinite(float(timeout)) or timeout < 0 or timeout > 600:
        return {"ok": False, "error": "timeout must be between 0 and 600 seconds"}

    profile = normalize_state_profile(state_profile, default="minimal")
    if isinstance(profile, dict):
        return profile

    started = time.monotonic()
    deadline = started + float(timeout)
    results: list[dict[str, Any]] = []
    capture_paths: list[str] = []
    last_action: str | None = None
    overall_ok = True

    action_keys = (
        "set",
        "eval",
        "click",
        "click_at",
        "advance",
        "scroll",
        "wait",
        "assert",
        "select_choice",
        "capture",
        "save",
        "load",
        "control",
        "send_input",
    )

    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            return {"ok": False, "error": "each step must be an object", "steps": results}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            overall_ok = False
            results.append({"index": index, "status": "failed", "error": "global timeout"})
            break

        present = [key for key in action_keys if key in step]
        if len(present) != 1:
            overall_ok = False
            results.append(
                {
                    "index": index,
                    "status": "failed",
                    "error": "exactly one action key required: %s" % ", ".join(action_keys),
                }
            )
            if stop_on_failure:
                break
            continue

        action = present[0]
        payload = step[action]
        step_timeout = min(_scenario_step_timeout(step, min(15.0, remaining)), remaining)
        step_started = time.monotonic()
        step_result: dict[str, Any] = {"index": index, "action": action}
        try:
            if action == "set":
                if not isinstance(payload, dict):
                    raise ValueError("set payload must be an object of name→value")
                # Check every name first, so a refused name writes nothing.
                bad_names = [name for name in payload if not is_variable_name(name)]
                if bad_names:
                    raise ValueError(
                        "not a variable name (a Python identifier that is not a keyword): %s"
                        % ", ".join(map(repr, bad_names))
                    )
                for var_name, var_value in payload.items():
                    reply = set_var(project_path, var_name, var_value)
                    if not reply.get("ok"):
                        raise RuntimeError(reply.get("error") or "set %s failed" % var_name)
                last_action = "set(%s)" % ", ".join(str(k) for k in payload)
                step_result["status"] = "passed"
            elif action == "eval":
                expr = payload if isinstance(payload, str) else (payload or {}).get("expr")
                if not expr:
                    raise ValueError("eval requires an expression string")
                reply = eval_expr(project_path, str(expr))
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "eval failed")
                step_result["status"] = "passed"
                step_result["value"] = reply.get("value")
                last_action = "eval"
            elif action == "click":
                target = payload if isinstance(payload, dict) else {"text": payload}
                reply = click_element(
                    project_path,
                    text=target.get("text"),
                    id=target.get("id") or target.get("target"),
                    screen=target.get("screen"),
                    exact=bool(target.get("exact", False)),
                    element_id=target.get("element_id"),
                    expected_frame_id=target.get("expected_frame_id"),
                )
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "click failed")
                step_result["status"] = "passed"
                step_result["clicked"] = reply.get("id") or reply.get("text")
                if reply.get("nested_interaction"):
                    # As for select_choice: the control's action opened a
                    # nested interaction and is still running.
                    step_result["nested_interaction"] = True
                last_action = "click(%s)" % (step_result["clicked"],)
            elif action == "click_at":
                coords = payload if isinstance(payload, dict) else {}
                reply = click_at(
                    project_path,
                    coords.get("x"),
                    coords.get("y"),
                    coordinate_space=str(coords.get("coordinate_space") or "logical"),
                    expected_frame_id=coords.get("expected_frame_id"),
                )
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "click_at failed")
                step_result["status"] = "passed"
                if reply.get("nested_interaction"):
                    # As for click: the action under the point is still running.
                    step_result["nested_interaction"] = True
                last_action = "click_at(%s,%s)" % (coords.get("x"), coords.get("y"))
            elif action == "advance":
                # Schema: null, an integer >= 1, or {"count": integer >= 1}.
                if isinstance(payload, dict):
                    # A misspelt key would otherwise advance once, silently.
                    count = payload.get("count", 1) if set(payload) <= {"count"} else None
                else:
                    count = 1 if payload is None else payload
                if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                    raise ValueError('advance takes null, an integer >= 1, or {"count": integer >= 1}')
                for _ in range(count):
                    reply = advance(project_path)
                    if not reply.get("ok", True) and reply.get("error"):
                        raise RuntimeError(reply.get("error"))
                step_result["status"] = "passed"
                last_action = "advance(%s)" % count
            elif action == "scroll":
                scroll = payload if isinstance(payload, dict) else {}
                reply = send_input(project_path, scroll=scroll)
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "scroll failed")
                step_result["status"] = "passed"
                last_action = "scroll"
            elif action == "wait":
                wait_payload = payload if isinstance(payload, dict) else {}
                reply = wait_until(
                    project_path,
                    label=wait_payload.get("label"),
                    screen=wait_payload.get("screen"),
                    expr=wait_payload.get("expr"),
                    timeout=step_timeout,
                    interval=float(wait_payload.get("interval") or 0.25),
                    state_profile=str(wait_payload.get("state_profile") or profile),
                    include=wait_payload.get("include"),
                )
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "wait failed")
                step_result["status"] = "passed"
                step_result["matched"] = reply.get("matched")
                last_action = "wait"
            elif action == "assert":
                assertion = payload if isinstance(payload, dict) else {"expr": payload}
                expr = assertion.get("expr")
                if not expr:
                    raise ValueError("assert requires expr")
                reply = eval_expr(project_path, str(expr))
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "assert eval failed")
                actual = reply.get("value")
                expected = assertion.get("equals", True)
                message = assertion.get("message") or str(expr)
                if actual != expected and not (expected is True and bool(actual)):
                    raise AssertionError("%s (actual=%r expected=%r)" % (message, actual, expected))
                step_result["status"] = "passed"
                step_result["actual"] = actual
                last_action = "assert"
            elif action == "select_choice":
                choice = payload if isinstance(payload, dict) else {"text": payload}
                reply = select_choice(
                    project_path,
                    text=choice.get("text"),
                    index=choice.get("index"),
                )
                if not reply.get("ok", True) and reply.get("error"):
                    raise RuntimeError(reply.get("error"))
                step_result["status"] = "passed"
                if reply.get("nested_interaction"):
                    # The choice's action opened a nested interaction and is
                    # still running: the next steps act on that interaction,
                    # and the choice completes only when it ends.
                    step_result["nested_interaction"] = True
                last_action = "select_choice"
            elif action == "capture":
                label = "scenario-capture"
                if isinstance(payload, dict) and payload.get("name"):
                    label = str(payload["name"])
                elif isinstance(payload, str) and payload:
                    label = payload
                label = validate_capture_name(label)
                png = screenshot_png(project_path)
                _, path = write_project_capture(project_path, label, png)
                step_result["status"] = "passed"
                step_result["path"] = str(path)
                capture_paths.append(str(path))
                last_action = "capture"
            elif action == "save":
                slot = payload if isinstance(payload, str) else (payload or {}).get("slot")
                if not slot:
                    raise ValueError("save requires slot")
                reply = saves(project_path, "save", slot=str(slot))
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "save failed")
                step_result["status"] = "passed"
                last_action = "save(%s)" % slot
            elif action == "load":
                slot = payload if isinstance(payload, str) else (payload or {}).get("slot")
                if not slot:
                    raise ValueError("load requires slot")
                reply = saves(project_path, "load", slot=str(slot))
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "load failed")
                step_result["status"] = "passed"
                last_action = "load(%s)" % slot
            elif action == "control":
                act = payload if isinstance(payload, str) else (payload or {}).get("action")
                if not act:
                    raise ValueError("control requires action")
                reply = control(project_path, str(act))
                if not reply.get("ok", True) and reply.get("error"):
                    raise RuntimeError(reply.get("error"))
                step_result["status"] = "passed"
                last_action = "control(%s)" % act
            elif action == "send_input":
                data = payload if isinstance(payload, dict) else {"text": payload}
                reply = send_input(
                    project_path,
                    text=data.get("text"),
                    key=data.get("key"),
                    scroll=data.get("scroll"),
                    submit=bool(data.get("submit", False)),
                )
                if not reply.get("ok"):
                    raise RuntimeError(reply.get("error") or "send_input failed")
                step_result["status"] = "passed"
                last_action = "send_input"
            else:
                raise ValueError("unsupported action: %s" % action)
        except Exception as exc:
            overall_ok = False
            step_result["status"] = "failed"
            step_result["error"] = str(exc)
            if capture_on_failure:
                diagnostics = _scenario_collect_failure(
                    project_path,
                    step_index=index,
                    expected=payload if action == "assert" else action,
                    actual=str(exc),
                    last_action=last_action,
                )
                step_result["diagnostics"] = diagnostics
                screenshot = diagnostics.get("screenshot")
                if isinstance(screenshot, str) and screenshot:
                    capture_paths.append(screenshot)
            results.append(
                {
                    **step_result,
                    "duration_ms": int((time.monotonic() - step_started) * 1000),
                }
            )
            if stop_on_failure:
                break
            continue

        step_result["duration_ms"] = int((time.monotonic() - step_started) * 1000)
        results.append(step_result)

    duration_ms = int((time.monotonic() - started) * 1000)
    passed = sum(1 for item in results if item.get("status") == "passed")
    failed = sum(1 for item in results if item.get("status") == "failed")
    report: dict[str, Any] = {
        "ok": overall_ok and failed == 0,
        "scenario": name,
        "passed": passed,
        "failed": failed,
        "duration_ms": duration_ms,
        "files_touched": [
            _project_relative_path(project_path, path) for path in capture_paths
        ],
        "steps": results,
    }
    if not report["ok"]:
        for item in results:
            if item.get("status") == "failed":
                report["failed_step"] = item.get("index")
                if "diagnostics" in item:
                    report.update(
                        {
                            key: value
                            for key, value in item["diagnostics"].items()
                            if key not in report
                        }
                    )
                break
    return report


# --- Scene perception: full-scene tree, measurement, wireframe, diff -------
_SCENE_SNAPSHOT_MAX_BYTES = 2_000_000


def _scene_snapshot_dir(project_path: str) -> Path:
    project_root = Path(project_path).expanduser().resolve()
    directory = project_root
    for name in (".renforge", "scenes"):
        directory = directory / name
        if directory.is_symlink():
            raise ValueError("scene snapshot directory must not be a symlink: %s" % directory)
        directory.mkdir(exist_ok=True)
        if not directory.resolve().is_relative_to(project_root):
            raise ValueError("scene snapshot directory escapes the project: %s" % directory)
    return directory


def _scene_snapshot_name(name: str) -> str:
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 64
        or not name.isascii()
        or not name[0].isalnum()
        or any(not (ch.isalnum() or ch in ("-", "_")) for ch in name)
    ):
        raise ValueError("snapshot name must match [A-Za-z0-9][A-Za-z0-9_-]{0,63}")
    return name


def _save_scene_snapshot(project_path: str, name: str, reply: dict) -> str:
    directory = _scene_snapshot_dir(project_path)
    path = directory / (_scene_snapshot_name(name) + ".json")
    if path.is_symlink():
        raise ValueError("scene snapshot file must not be a symlink: %s" % path)
    snapshot = {
        "window": reply.get("window"),
        "coordinate_space": reply.get("coordinate_space"),
        "nodes": reply.get("nodes") or [],
    }
    write_json_atomic(
        path,
        snapshot,
        follow_symlinks=False,
        max_bytes=_SCENE_SNAPSHOT_MAX_BYTES,
    )
    return str(path)


def _load_scene_snapshot(
    project_path: str,
    name: str,
    *,
    max_nodes: int | None = None,
) -> dict | None:
    directory = _scene_snapshot_dir(project_path)
    path = directory / (_scene_snapshot_name(name) + ".json")
    if path.is_symlink():
        raise ValueError("scene snapshot file must not be a symlink: %s" % path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as snapshot_file:
            encoded = snapshot_file.read(_SCENE_SNAPSHOT_MAX_BYTES + 1)
        if len(encoded) > _SCENE_SNAPSHOT_MAX_BYTES:
            return None
        snapshot = json.loads(encoded.decode("utf-8"))
        if max_nodes is not None and isinstance(snapshot, dict):
            snapshot["nodes"] = (snapshot.get("nodes") or [])[:max_nodes]
        return snapshot
    except (OSError, UnicodeError, ValueError, TypeError):
        return None


def _clamp_box(box: dict, frame_width: int, frame_height: int) -> dict:
    x = max(0, min(int(box["x"]), frame_width - 1))
    y = max(0, min(int(box["y"]), frame_height - 1))
    w = max(1, min(int(box["width"]), frame_width - x))
    h = max(1, min(int(box["height"]), frame_height - y))
    return {"x": x, "y": y, "width": w, "height": h}


def _frame_and_scale(client: BridgeClient, window: dict):
    """Capture the live frame and the logical->screenshot scale factors."""
    import io

    from PIL import Image

    png = client.screenshot(0, 0)
    image = Image.open(io.BytesIO(png)).convert("RGBA")
    frame_width, frame_height = image.size
    logical_width = (window or {}).get("width") or frame_width
    logical_height = (window or {}).get("height") or frame_height
    scale_x = frame_width / logical_width if logical_width else 1.0
    scale_y = frame_height / logical_height if logical_height else 1.0
    return image, frame_width, frame_height, scale_x, scale_y


def _logical_box_to_frame(bounds: dict, scale_x: float, scale_y: float, fw: int, fh: int) -> dict:
    return _clamp_box(
        {
            "x": bounds["x"] * scale_x,
            "y": bounds["y"] * scale_y,
            "width": bounds["width"] * scale_x,
            "height": bounds["height"] * scale_y,
        },
        fw,
        fh,
    )


def _attach_colors(client: BridgeClient, nodes: list[dict], window: dict) -> None:
    from .. import scene_color

    try:
        image, fw, fh, sx, sy = _frame_and_scale(client, window)
    except Exception:
        return
    for node in nodes:
        bounds = node.get("bounds")
        if not bounds:
            continue
        try:
            node["color"] = scene_color.region_color(image, _logical_box_to_frame(bounds, sx, sy, fw, fh))
        except Exception:
            pass


def scene_tree(
    project_path: str,
    *,
    detail: str | None = None,
    layers: list[str] | None = None,
    types: list[str] | None = None,
    screen: str | None = None,
    ids: list[str] | None = None,
    include: list[str] | None = None,
    format: str = "json",
    save_as: str | None = None,
    diff_against: str | None = None,
    max_output_depth: int | None = None,
    max_items: int | None = None,
    max_output_bytes: int | None = None,
) -> dict:
    """Perceive the whole scene: every layer displayable and focusable control.

    Returns logical-coordinate nodes with an ``omitted`` completeness hint.
    ``include=["color"]`` samples composited pixels; ``format="wireframe"`` adds
    an ASCII map; ``save_as`` persists a snapshot and ``diff_against`` diffs the
    live scene against a saved one.
    """
    include_list = [str(x).lower() for x in (include or [])]
    limit_kwargs = {
        key: value
        for key, value in (
            ("max_depth", max_output_depth),
            ("max_items", max_items),
            ("max_output_bytes", max_output_bytes),
        )
        if value is not None
    }
    limits = validate_limit_args(**limit_kwargs)
    if isinstance(limits, dict):
        return limits
    limit_depth, max_nodes, max_bytes = limits

    def _handler(client: BridgeClient) -> dict:
        max_text_chars = (
            4096
            if max_output_bytes is None
            else max(16, min(4096, max_bytes // max_nodes))
        )
        reply = client.scene_tree(
            detail=detail,
            layers=layers,
            types=types,
            screen=screen,
            ids=ids,
            include=include,
            max_text_chars=max_text_chars,
        )
        if not reply.get("ok", True):
            return reply
        nodes = reply.get("nodes") or []
        node_limit_hit = len(nodes) > max_nodes
        if node_limit_hit:
            omitted_count = len(nodes) - max_nodes
            nodes = nodes[:max_nodes]
            reply["nodes"] = nodes
            counts = reply.setdefault("counts", {})
            counts["returned"] = max_nodes
            counts["returned_after_limit"] = max_nodes
            reasons = reply.setdefault("omitted", {}).setdefault("by_reason", {})
            reasons["max_items"] = reasons.get("max_items", 0) + omitted_count
            reply.setdefault("limits", {})["max_items"] = max_nodes
        reply["truncated"] = bool(reply.get("truncated")) or node_limit_hit
        reply["files_touched"] = []
        window = reply.get("window") or {}
        if "color" in include_list and nodes:
            _attach_colors(client, nodes, window)
        if save_as:
            saved_path = _save_scene_snapshot(project_path, save_as, reply)
            reply["saved_as"] = saved_path
            reply["files_touched"] = [_project_relative_path(project_path, saved_path)]
        if diff_against:
            before = _load_scene_snapshot(project_path, diff_against, max_nodes=max_nodes)
            if before is None:
                reply["diff_error"] = "no saved scene snapshot %r" % diff_against
            else:
                diff = diff_scenes(before, {"nodes": nodes})
                diff["against"] = diff_against
                reply["diff"] = diff
        if format == "wireframe":
            try:
                reply["wireframe"] = render_wireframe(nodes, window)
            except Exception as exc:
                reply["wireframe_error"] = "%s: %s" % (type(exc).__name__, exc)
        if max_output_depth is not None or max_output_bytes is not None:
            return apply_serialization_limits(
                reply,
                max_depth=limit_depth if max_output_depth is not None else 64,
                max_items=max(max_nodes, 64),
                max_output_bytes=max_bytes if max_output_bytes is not None else 2**31 - 1,
            )
        return reply

    return _with_client(project_path, _handler)


def _bounds_of(target, id_map: dict) -> tuple[dict | None, dict | None]:
    if isinstance(target, str):
        bounds = id_map.get(target)
        if not bounds:
            return None, {"ok": False, "error": "target id not found or unmeasurable: %s" % target}
        return bounds, None
    keys = ("x", "y", "width", "height")
    if isinstance(target, dict) and all(key in target for key in keys):
        bounds = {key: target[key] for key in keys}
        valid_numbers = all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            for value in bounds.values()
        )
        if valid_numbers and bounds["width"] >= 0 and bounds["height"] >= 0:
            return bounds, None
        return None, {"ok": False, "error": "invalid target bounds: %r" % (target,)}
    return None, {"ok": False, "error": "invalid target: %r" % (target,)}


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def _measure_contrast(client: BridgeClient, resolved: list[dict], window: dict, tolerance) -> dict:
    from .. import scene_color

    if len(resolved) not in (1, 2):
        return {"ok": False, "error": "contrast requires 1 or 2 targets"}
    try:
        image, fw, fh, sx, sy = _frame_and_scale(client, window)
    except Exception as exc:
        return {"ok": False, "error": "could not capture frame: %s" % exc}
    if len(resolved) == 1:
        result = scene_color.region_contrast(image, _logical_box_to_frame(resolved[0], sx, sy, fw, fh))
    else:
        c1 = scene_color.dominant_color(image, _logical_box_to_frame(resolved[0], sx, sy, fw, fh))
        c2 = scene_color.dominant_color(image, _logical_box_to_frame(resolved[1], sx, sy, fw, fh))
        ratio = round(scene_color.contrast_ratio(_hex_to_rgb(c1), _hex_to_rgb(c2)), 2)
        result = {"ratio": ratio, "fg": c1, "bg": c2, "aa": ratio >= 4.5, "aaa": ratio >= 7.0}
    out = {"ok": True, "action": "contrast", "space": "logical", "result": result}
    if tolerance is not None:
        out["pass"] = float(result.get("ratio", 0)) >= float(tolerance)
    return out


def measure(project_path: str, *, action: str, targets: list, within=None, tolerance=None) -> dict:
    """Measure pixel relationships between scene nodes (ids) or literal bounds.

    Actions: align, gap, distribute, center, overlap, fit, contrast. Returns
    deltas and, when ``tolerance`` is given, a ``pass`` verdict.
    """
    def _handler(client: BridgeClient) -> dict:
        tree = client.scene_tree(detail="raw")
        if not tree.get("ok", True):
            return tree
        window = tree.get("window") or {}
        id_map = {n.get("id"): n.get("bounds") for n in (tree.get("nodes") or [])}
        resolved: list[dict] = []
        for target in (targets or []):
            bounds, err = _bounds_of(target, id_map)
            if err:
                return err
            resolved.append(bounds)
        within_bounds = None
        if within is not None:
            within_bounds, werr = _bounds_of(within, id_map)
            if werr:
                return werr
        if str(action) == "contrast":
            return _measure_contrast(client, resolved, window, tolerance)
        try:
            return measure_geometry(str(action), resolved, within=within_bounds, tolerance=tolerance)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}

    return _with_client(project_path, _handler)


__all__ = [
    "launch_game",
    "stop_game",
    "stop_all",
    "game_state",
    "inspect_screen",
    "advance",
    "observe",
    "play",
    "control",
    "send_input",
    "saves",
    "list_choices",
    "select_choice",
    "list_ui_elements",
    "click_element",
    "click_at",
    "hit_test",
    "hover_element",
    "get_ui_element_bounds",
    "eval_expr",
    "get_var",
    "set_var",
    "poll_events",
    "get_errors",
    "wait_until",
    "screenshot_png",
    "run_autopilot",
    "run_scenario",
    "scene_tree",
    "measure",
]
