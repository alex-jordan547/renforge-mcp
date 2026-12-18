"""Game lifecycle and launch MCP tools."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

TOOL_NAMES = (
    "renforge_launch",
    "renforge_launch_status",
    "renforge_jump",
    "renforge_new_game",
    "renforge_stop",
)

_LANGUAGE_RESULT_KEYS = ("requested_language", "active_language", "language_applied")


def _annotate_language_result(
    result: dict[str, Any],
    language: str | None,
    warning: str | None = None,
) -> dict[str, Any]:
    """Keep language fields honest for delegated dashboard launches.

    An older dashboard ignores the unknown ``language`` key and returns no
    language fields. Without this note the launch would look as if the language
    had been applied. A successful launch that used the default savedir also
    needs the persistence warning, because Ren'Py stores the language there.
    """
    annotated = dict(result)
    reported_language = any(key in annotated for key in _LANGUAGE_RESULT_KEYS)
    if language is not None and annotated.get("ok") and not reported_language:
        note = (
            "The dashboard did not report language support, so the requested "
            f"language {language!r} was not confirmed. Upgrade the dashboard or "
            "launch without a language."
        )
        annotated["requested_language"] = language
        annotated["language_applied"] = False
        message = annotated.get("message")
        annotated["message"] = f"{message} {note}" if isinstance(message, str) and message else note
    if language is not None and not annotated.get("ok"):
        annotated["language_applied"] = False
    if (
        warning is not None
        and annotated.get("ok")
        and not annotated.get("already_running")
        and reported_language
    ):
        annotated.setdefault("warning", warning)
    return annotated


def build_wrappers(context):
    live = context.live
    _log_tool_call = context.log_tool_call

    def _launch_game(
        project_path: str,
        *,
        version: str = "stable",
        warp: str | None = None,
        editor: bool = True,
        display: str = "auto",
        audio: str = "auto",
        savedir: str | None = None,
        persistent: str | None = None,
        cleanup_on_stop: bool = True,
        timeout: float | None = None,
        language: str | None = None,
        session: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
        home: str | None = None,
        preferences: str | None = None,
    ) -> dict:
        from ..dashboard_client import (
            launch_game as launch_via_dashboard,
            stop_game as stop_via_dashboard,
        )
        from ..save_isolation import (
            apply_launch_isolation_defaults,
            configured_isolation_mode,
            isolation_knobs_unset,
        )

        canonical_editor = bool(editor)
        session_cfg = dict(session or {})
        knobs = {
            "savedir": session_cfg.get("savedir", savedir),
            "home": session_cfg.get("home", home),
            "persistent": session_cfg.get("persistent", persistent),
            "preferences": session_cfg.get("preferences", preferences),
        }
        isolation_defaults = apply_launch_isolation_defaults(**knobs)
        effective_savedir = isolation_defaults["savedir"]
        effective_home = isolation_defaults["home"]
        effective_persistent = isolation_defaults["persistent"]
        effective_preferences = isolation_defaults["preferences"]
        # A relaunch (warp) with every knob auto is resolved by the process
        # that owns the running game, so an isolated game's jump stays
        # isolated there instead of being sent the player's saves from here.
        # When this server's RENFORGE_ISOLATION already isolates, resolve here
        # instead: the owner may strengthen isolation, never drop it.
        owner_resolves = (
            warp is not None
            and isolation_knobs_unset(*knobs.values())
            and configured_isolation_mode() != "temporary"
        )
        if owner_resolves:
            effective_savedir = effective_home = None
            effective_persistent = effective_preferences = None
        effective_cleanup = (
            session_cfg["cleanup_on_stop"]
            if isinstance(session_cfg.get("cleanup_on_stop"), bool)
            else cleanup_on_stop
        )
        if cancel_event is not None and cancel_event.is_set():
            return live.cancelled_launch_result(phase="detecting_environment")

        # The dashboard is another process with its own environment: send a
        # deadline only when this server has one to impose (the call's, or a
        # valid RENFORGE_STARTUP_TIMEOUT here); otherwise it uses its own default.
        from ..bridge.launcher import configured_startup_timeout

        startup_timeout = timeout if timeout is not None else configured_startup_timeout()
        # None = no matching dashboard. Any dict (including failure) is final:
        # never fall back to a local launch after a contacted dashboard errors.
        delegated = launch_via_dashboard(
            project_path,
            version=version,
            warp=warp,
            editor=canonical_editor,
            display=display,
            audio=audio,
            savedir=effective_savedir,
            persistent=effective_persistent,
            cleanup_on_stop=bool(effective_cleanup),
            timeout=startup_timeout,
            home=effective_home,
            preferences=effective_preferences,
            language=language,
        )
        if delegated is not None:
            if cancel_event is not None and cancel_event.is_set():
                stopped = stop_via_dashboard(project_path)
                if stopped is None:
                    message = (
                        "The dashboard launch was cancelled, but its owning "
                        "dashboard is unavailable to stop it."
                    )
                    return {
                        "ok": False,
                        "ready": False,
                        "code": "DASHBOARD_STOP_UNAVAILABLE",
                        "phase": "stopping_cancelled_dashboard_launch",
                        "message": message,
                        "error": message,
                        "launch_cancel_requested": True,
                    }
                if not stopped.get("ok"):
                    return {
                        **stopped,
                        "ready": False,
                        "launch_cancel_requested": True,
                    }
                return live.cancelled_launch_result(phase="starting_renpy")
            warning_savedir = effective_savedir
            if owner_resolves:
                # The dashboard chose; its isolation report says what it chose.
                reported = delegated.get("isolation")
                warning_savedir = (
                    reported.get("savedir_mode")
                    if isinstance(reported, dict) and reported.get("savedir_mode")
                    else isolation_defaults["savedir"]
                )
            warning = live.language_persistence_warning(
                language,
                warning_savedir if isinstance(warning_savedir, str) else None,
            )
            return _annotate_language_result(delegated, language, warning)
        if cancel_event is not None and cancel_event.is_set():
            stopped = live.stop_external_game(project_path)
            if not stopped.get("ok"):
                return {
                    **stopped,
                    "ready": False,
                    "launch_cancel_requested": True,
                }
            return live.cancelled_launch_result(phase="starting_renpy")
        return live.launch_game(
            project_path,
            version=version,
            warp=warp,
            editor=canonical_editor,
            display=display,
            audio=audio,
            savedir=effective_savedir,
            persistent=effective_persistent,
            cleanup_on_stop=bool(effective_cleanup),
            timeout=timeout,
            language=language,
            session=session,
            cancel_event=cancel_event,
            home=effective_home,
            preferences=effective_preferences,
        )


    def _stop_game(project_path: str) -> dict:
        from ..dashboard_client import stop_game as stop_via_dashboard

        delegated = stop_via_dashboard(project_path)
        # Contacted dashboard failure is final; None means no dashboard.
        return delegated if delegated is not None else live.stop_game(project_path)


    def _launch_status(project_path: str) -> dict:
        from ..dashboard_client import launch_status as status_via_dashboard

        delegated = status_via_dashboard(project_path)
        return delegated if delegated is not None else live.launch_status(project_path)


    def _start_launch(project_path: str, **kwargs: Any) -> dict:
        requested_editor = bool(kwargs.get("editor", True))
        kwargs["editor"] = requested_editor

        def _launch(project_root: Path, cancel_event: threading.Event) -> dict:
            return _launch_game(
                str(project_root),
                cancel_event=cancel_event,
                **kwargs,
            )

        return live.start_launch(
            project_path,
            _launch,
            editor=requested_editor,
            language=kwargs.get("language"),
        )


    def renforge_launch(
        project_path: str,
        warp: str = "",
        version: str = "stable",
        editor: bool = True,
        display: str = "auto",
        audio: str = "auto",
        savedir: str = "auto",
        persistent: str = "auto",
        cleanup_on_stop: bool = True,
        timeout: float = 0,
        home: str = "auto",
        preferences: str = "auto",
        language: str | None = None,
    ) -> dict:
        """Launch or reuse a game with the Live Editor enabled by default.

        Pass ``editor=False`` to launch intentionally without the visual editor.

        After launch, poll ``renforge_launch_status`` until ready, then observe
        with a fresh ``renforge_screenshot`` or ``renforge_scene_tree`` before
        any click. Use ``renforge_click_at`` or ``renforge_click_element`` with
        a current ``frame_id`` guard; verify the result, then ``renforge_stop``.
        See docs/LIVE_EDITOR.md. Optional ``warp`` is a Ren'Py file:line target.

        The call waits at most 20 seconds for readiness, then returns
        ``status="starting"`` while startup continues in the background. Poll
        ``renforge_launch_status`` until it reports ``ready`` or ``failed``.
        display/audio default to auto. Saves and HOME default to the user's own,
        as before; pass savedir='temporary' (or set RENFORGE_ISOLATION=temporary
        server-wide) to isolate saves, persistent data, preferences, and HOME in
        a disposable session folder. The ready payload includes ``session_id``
        and an ``isolation`` object. timeout controls the background startup
        deadline, not the MCP call; 0 uses RENFORGE_STARTUP_TIMEOUT, else 180 s.
        ``language`` sets ``RENPY_LANGUAGE`` for a fresh game process. Ren'Py
        persists it as ``preferences.language``, so this overrides the stored
        preference, not just one session; for verification use
        ``savedir="temporary"`` (and ``persistent="empty"``, which needs an
        isolated savedir) or restore the language afterward. It cannot change an
        already-running session. Only this tool accepts ``language``: a later
        ``renforge_jump``/``renforge_new_game`` or dashboard Warp relaunch
        starts without it and returns to the stored preference.
        """
        kwargs: dict[str, Any] = {
            "version": version,
            "warp": warp or None,
            "editor": editor,
            "display": display or "auto",
            "audio": audio or "auto",
            "persistent": persistent,
            "cleanup_on_stop": cleanup_on_stop,
            "savedir": savedir,
            "home": home,
            "preferences": preferences,
        }
        if timeout and timeout > 0:
            kwargs["timeout"] = float(timeout)
        if language is not None:
            kwargs["language"] = language
        return _log_tool_call(
            name="renforge_launch",
            params={
                "project_path": project_path,
                "warp": warp,
                "version": version,
                "editor": editor,
                "display": display,
                "audio": audio,
                "savedir": savedir,
                "persistent": persistent,
                "cleanup_on_stop": cleanup_on_stop,
                "timeout": timeout,
                "home": home,
                "preferences": preferences,
                "language": language,
            },
            project_root=project_path,
            fn=_start_launch,
            args=(project_path,),
            kwargs=kwargs,
        )


    def renforge_launch_status(project_path: str) -> dict:
        """Return starting, ready, failed, or idle for a background launch."""
        return _log_tool_call(
            name="renforge_launch_status",
            params={"project_path": project_path},
            project_root=project_path,
            fn=_launch_status,
            args=(project_path,),
            kwargs={},
        )


    def renforge_jump(
        project_path: str,
        target: str,
        version: str = "stable",
        savedir: str = "auto",
        persistent: str = "auto",
        home: str = "auto",
        preferences: str = "auto",
    ) -> dict:
        """Restart at a label or file:line; poll launch status when still starting.

        Isolation knobs match ``renforge_launch``.
        """
        from ..navigation import resolve_warp_target

        def _jump() -> dict:
            resolved = resolve_warp_target(project_path, target)
            if not resolved.get("ok"):
                return resolved
            return _start_launch(
                project_path,
                version=version,
                warp=str(resolved["target"]),
                savedir=savedir,
                persistent=persistent,
                home=home,
                preferences=preferences,
            )

        return _log_tool_call(
            name="renforge_jump",
            params={
                "project_path": project_path,
                "target": target,
                "version": version,
                "savedir": savedir,
                "persistent": persistent,
                "home": home,
                "preferences": preferences,
            },
            project_root=project_path,
            fn=_jump,
            args=(),
            kwargs={},
        )


    def renforge_new_game(
        project_path: str,
        version: str = "stable",
        savedir: str = "auto",
        persistent: str = "auto",
        home: str = "auto",
        preferences: str = "auto",
    ) -> dict:
        """Start at the ``start`` label; poll launch status when still starting.

        Isolation knobs match ``renforge_launch``.
        """
        from ..navigation import resolve_warp_target

        def _new_game() -> dict:
            resolved = resolve_warp_target(project_path, "start")
            if not resolved.get("ok"):
                return resolved
            return _start_launch(
                project_path,
                version=version,
                warp=str(resolved["target"]),
                savedir=savedir,
                persistent=persistent,
                home=home,
                preferences=preferences,
            )

        return _log_tool_call(
            name="renforge_new_game",
            params={
                "project_path": project_path,
                "version": version,
                "savedir": savedir,
                "persistent": persistent,
                "home": home,
                "preferences": preferences,
            },
            project_root=project_path,
            fn=_new_game,
            args=(),
            kwargs={},
        )


    def renforge_stop(project_path: str) -> dict:
        """Stop a running game or cancel its in-progress launch, then clean up."""
        return _log_tool_call(
            name="renforge_stop",
            params={"project_path": project_path},
            project_root=project_path,
            fn=_stop_game,
            args=(project_path,),
            kwargs={},
        )


    return {name: value for name, value in locals().items() if name in TOOL_NAMES}


def register(registrar, wrappers) -> None:
    registrar.register_many(wrappers, TOOL_NAMES)
