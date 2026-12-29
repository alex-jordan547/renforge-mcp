"""Runtime interaction and control MCP tools."""

from __future__ import annotations

from typing import Any

from ..compact import compact_observation

TOOL_NAMES = (
    "renforge_advance",
    "renforge_observe",
    "renforge_act",
    "renforge_control",
    "renforge_send_input",
    "renforge_saves",
    "renforge_list_choices",
    "renforge_select_choice",
    "renforge_list_ui_elements",
    "renforge_click_element",
    "renforge_hover_element",
    "renforge_get_ui_element_bounds",
    "renforge_editor",
    "renforge_click_at",
    "renforge_get_displayable_bounds",
    "renforge_position_element",
    "renforge_hit_test",
)


def build_wrappers(context):
    """Build the MCP wrappers for control, input, saves, choices, clicks, observe and act."""
    live = context.live
    _log_tool_call = context.log_tool_call
    _png_content = context.png_content

    def _image_result(result):
        """Move an observation's ``_png`` out of the reply into an MCP image."""
        if not isinstance(result, dict):
            return result
        png = result.pop("_png", None)
        return [result, _png_content(png)] if isinstance(png, bytes) and png else result

    def _compact(result):
        """Observations are always compact, a nested one included."""
        if not isinstance(result, dict):
            return result
        if "observation" not in result and "progress" not in result:
            return compact_observation(result)  # observe returns the snapshot itself
        out = dict(result)
        for key in ("observation", "last_observation"):
            if isinstance(out.get(key), dict):
                out[key] = compact_observation(out[key])
        progress = out.get("progress")
        if isinstance(progress, dict) and isinstance(progress.get("last_observation"), dict):
            out["progress"] = dict(progress, last_observation=compact_observation(progress["last_observation"]))
        return out

    def _with_compact_observation(fn):
        """``fn`` with an observation its reply carries made compact."""
        def call(*args, **kwargs):
            result = fn(*args, **kwargs)
            if isinstance(result, dict) and isinstance(result.get("observation"), dict):
                return _compact(result)
            return result
        return call

    def renforge_advance(project_path: str) -> dict:
        """Advance the current dialogue."""
        return _log_tool_call(
            name="renforge_advance",
            params={"project_path": project_path},
            project_root=project_path,
            fn=live.advance,
            args=(project_path,),
            kwargs={},
        )

    def renforge_observe(project_path: str, screenshot: bool = True):
        """Read the current interaction snapshot, optionally with its PNG."""

        def _tool() -> Any:
            return _image_result(_compact(live.observe(project_path, screenshot=screenshot)))

        return _log_tool_call(
            name="renforge_observe",
            params={"project_path": project_path, "screenshot": screenshot},
            project_root=project_path,
            fn=_tool,
            args=(),
            kwargs={},
        )

    def renforge_act(
        project_path: str,
        observation_id: str,
        id: str | None = None,
        value: str | float | bool | dict[str, float] | None = None,
        screenshot: bool = True,
        timeout: float = 30.0,
    ):
        """Act on one control, a key, or nothing, then continue to the next decision."""
        params = {"project_path": project_path, "observation_id": observation_id, "id": id,
                  "value": value, "screenshot": screenshot, "timeout": timeout}

        def _tool():
            """Run the play step and return its compact result, with the PNG as an image."""
            return _image_result(_compact(live.play(
                project_path, observation_id, id, value, screenshot=screenshot, timeout=timeout)))

        return _log_tool_call(
            name="renforge_act", params=params, project_root=project_path,
            fn=_tool, args=(), kwargs={},
        )


    def renforge_control(
        project_path: str,
        action: str,
        interaction_id: str = "",
        wait_for_effect: bool = False,
        effect_timeout: float = 5.0,
        authorize: bool = False,
    ) -> dict:
        """Run a runtime action: advance, rollback, toggle_skip, toggle_auto,
        toggle_afm, game_menu, hide_windows, quick_save, quick_load,
        reload_script, restart_interaction, or quit.

        Emits correlated business events (quick_save.completed, skip.stopped,
        …). Set wait_for_effect=true to block until the matching event appears.
        Destructive actions require authorize=true when RENFORGE_POLICY=enforce.
        """
        return _log_tool_call(
            name="renforge_control",
            params={
                "project_path": project_path,
                "action": action,
                "interaction_id": interaction_id,
                "wait_for_effect": wait_for_effect,
                "effect_timeout": effect_timeout,
                "authorize": authorize,
            },
            project_root=project_path,
            fn=live.control,
            args=(project_path, action),
            kwargs={
                "interaction_id": interaction_id or None,
                "wait_for_effect": wait_for_effect,
                "effect_timeout": effect_timeout,
            },
        )


    def renforge_send_input(
        project_path: str,
        text: str | None = None,
        key: str | None = None,
        scroll: dict[str, Any] | None = None,
        submit: bool = False,
    ) -> dict:
        """Send exactly one input mode: text, named key, or scroll object.

        ``text`` replaces the contents of a focused Ren'Py Input, then
        optionally presses Enter. A widget with no input value still receives
        one TEXTINPUT event per character. ``submit`` is only valid with text.
        ``key`` accepts readable names such as enter, esc, arrows, pageup,
        pagedown, backspace, delete, home, end, space, tab, and function keys.
        ``scroll`` is ``{"x": ..., "y": ..., "direction": "up"|"down"}``
        in logical game coordinates, with optional integer ``amount``.
        Exactly one of text, key, and scroll must be supplied.
        """
        return _log_tool_call(
            name="renforge_send_input",
            params={
                "project_path": project_path,
                "text": text,
                "key": key,
                "scroll": scroll,
                "submit": submit,
            },
            project_root=project_path,
            fn=live.send_input,
            args=(project_path,),
            kwargs={
                "text": text,
                "key": key,
                "scroll": scroll,
                "submit": submit,
            },
        )


    def _saves(project_path: str, action: str, **kwargs: Any) -> dict:
        if (
            action == "import"
            and live.saves_argument_error(action, **kwargs) is None
            and not live.owns_session(project_path)
        ):
            from ..dashboard_client import import_saves as import_via_dashboard

            delegated = import_via_dashboard(
                project_path,
                slot=kwargs["slot"],
                slots=kwargs["slots"],
                pattern=kwargs["pattern"],
            )
            # A contacted dashboard's answer is final; None means no dashboard.
            if delegated is not None:
                return delegated
        return live.saves(project_path, action, **kwargs)


    def renforge_saves(
        project_path: str,
        action: str,
        slot: str | None = None,
        extra_info: str | None = None,
        regexp: str | None = None,
        slots: list[str] | None = None,
        pattern: str | None = None,
        authorize: bool = False,
    ) -> dict:
        """Save, load, list, list host slots, or import selected host slots.

        ``list`` reads the running session. ``list_user`` observes host saves
        without a running game. ``import`` copies selected host slots into the
        isolated session savedir and refuses when the session exposes the user
        tree. ``load`` requires authorize=true when RENFORGE_POLICY=enforce.
        """
        return _log_tool_call(
            name="renforge_saves",
            params={
                "project_path": project_path,
                "action": action,
                "slot": slot,
                "extra_info": extra_info,
                "regexp": regexp,
                "slots": slots,
                "pattern": pattern,
                "authorize": authorize,
            },
            project_root=project_path,
            fn=_saves,
            args=(project_path, action),
            kwargs={
                "slot": slot,
                "extra_info": extra_info,
                "regexp": regexp,
                "slots": slots,
                "pattern": pattern,
            },
        )


    def renforge_list_choices(project_path: str) -> dict:
        """List the on-screen menu choices (text + index)."""
        return _log_tool_call(
            name="renforge_list_choices",
            params={"project_path": project_path},
            project_root=project_path,
            fn=live.list_choices,
            args=(project_path,),
            kwargs={},
        )


    def renforge_select_choice(
        project_path: str,
        text: str | None = None,
        index: int | None = None,
        interaction: int | None = None,
        session_id: str | None = None,
        observation_id: str | None = None,
    ) -> dict:
        """Select a menu choice by visible text (preferred) or by index, optionally guarded by an observation."""
        return _log_tool_call(
            name="renforge_select_choice",
            params={"project_path": project_path, "text": text, "index": index, "interaction": interaction,
                    "session_id": session_id, "observation_id": observation_id},
            project_root=project_path,
            fn=_with_compact_observation(live.select_choice),
            args=(project_path,),
            kwargs={
                "text": text or None,
                "index": index if isinstance(index, int) and index >= 0 else None,
                "interaction": interaction,
                "session_id": session_id,
                "observation_id": observation_id,
            },
        )


    def renforge_list_ui_elements(
        project_path: str,
        screen: str = "",
        text: str = "",
        element_type: str = "",
    ) -> dict:
        """List visible focusable Ren'Py controls with bounds and frame guard."""
        return _log_tool_call(
            name="renforge_list_ui_elements",
            params={
                "project_path": project_path,
                "screen": screen,
                "text": text,
                "element_type": element_type,
            },
            project_root=project_path,
            fn=live.list_ui_elements,
            args=(project_path,),
            kwargs={
                "screen": screen or None,
                "text": text or None,
                "element_type": element_type or None,
            },
        )


    def renforge_click_element(
        project_path: str,
        text: str = "",
        element_id: str = "",
        screen: str = "",
        exact: bool = False,
        expected_frame_id: str = "",
        interaction_id: str = "",
        wait_for_effect: bool = False,
        effect_timeout: float = 5.0,
    ) -> dict:
        """Click a visible control by text/id, guarded against a stale frame.

        Returns received_by when another control owns the hit point. With
        wait_for_effect=true, wait for a correlated business event such as
        quick_save.completed when the clicked action is recognizable.
        """
        return _log_tool_call(
            name="renforge_click_element",
            params={
                "project_path": project_path,
                "text": text,
                "element_id": element_id,
                "screen": screen,
                "exact": exact,
                "expected_frame_id": expected_frame_id,
                "interaction_id": interaction_id,
                "wait_for_effect": wait_for_effect,
                "effect_timeout": effect_timeout,
            },
            project_root=project_path,
            fn=_with_compact_observation(live.click_element),
            args=(project_path,),
            kwargs={
                "text": text or None,
                "element_id": element_id or None,
                "screen": screen or None,
                "exact": exact,
                "expected_frame_id": expected_frame_id or None,
                "interaction_id": interaction_id or None,
                "wait_for_effect": wait_for_effect,
                "effect_timeout": effect_timeout,
            },
        )


    def renforge_hover_element(
        project_path: str,
        text: str = "",
        element_id: str = "",
        screen: str = "",
        exact: bool = False,
        expected_frame_id: str = "",
    ) -> dict:
        """Move the pointer over a visible control without clicking it."""
        return _log_tool_call(
            name="renforge_hover_element",
            params={
                "project_path": project_path,
                "text": text,
                "element_id": element_id,
                "screen": screen,
                "exact": exact,
                "expected_frame_id": expected_frame_id,
            },
            project_root=project_path,
            fn=live.hover_element,
            args=(project_path,),
            kwargs={
                "text": text or None,
                "element_id": element_id or None,
                "screen": screen or None,
                "exact": exact,
                "expected_frame_id": expected_frame_id or None,
            },
        )


    def renforge_get_ui_element_bounds(
        project_path: str,
        text: str = "",
        element_id: str = "",
        screen: str = "",
        exact: bool = False,
        expected_frame_id: str = "",
    ) -> dict:
        """Report focus bounds and rendered painted bounds for a UI element."""
        return _log_tool_call(
            name="renforge_get_ui_element_bounds",
            params={
                "project_path": project_path,
                "text": text,
                "element_id": element_id,
                "screen": screen,
                "exact": exact,
                "expected_frame_id": expected_frame_id,
            },
            project_root=project_path,
            fn=live.get_ui_element_bounds,
            args=(project_path,),
            kwargs={
                "text": text or None,
                "element_id": element_id or None,
                "screen": screen or None,
                "exact": exact,
                "expected_frame_id": expected_frame_id or None,
            },
        )


    def renforge_editor(
        project_path: str,
        action: str,
        x: float | None = None,
        y: float | None = None,
        coordinate_space: str = "logical",
        expected_frame_id: str = "",
        dry_run: bool = False,
    ) -> dict:
        """Status, select, or Save through the public Live Editor tool."""
        return _log_tool_call(
            name="renforge_editor",
            params={
                "project_path": project_path,
                "action": action,
                "x": x,
                "y": y,
                "coordinate_space": coordinate_space,
                "expected_frame_id": expected_frame_id,
                "dry_run": dry_run,
            },
            project_root=project_path,
            fn=live.editor,
            args=(project_path, action),
            kwargs={
                "x": x,
                "y": y,
                "coordinate_space": coordinate_space,
                "expected_frame_id": expected_frame_id or None,
                "dry_run": dry_run,
            },
        )


    def renforge_click_at(
        project_path: str,
        x: float,
        y: float,
        expected_frame_id: str | dict[str, Any] = "",
        expected_state: dict[str, Any] | None = None,
        coordinate_space: str = "logical",
    ) -> dict:
        """Click screen coordinates with optional frame/state safety guards.

        ``expected_frame_id`` is a frame id or an observation's ``frame`` descriptor.
        """
        return _log_tool_call(
            name="renforge_click_at",
            params={
                "project_path": project_path,
                "x": x,
                "y": y,
                "expected_frame_id": expected_frame_id,
                "expected_state": expected_state,
                "coordinate_space": coordinate_space,
            },
            project_root=project_path,
            fn=live.click_at,
            args=(project_path, x, y),
            kwargs={
                # Only the default "" means no guard; an empty object is a
                # guard that names no frame, which the bridge refuses.
                "expected_frame_id": None if expected_frame_id == "" else expected_frame_id,
                "expected_state": expected_state,
                "coordinate_space": coordinate_space,
            },
        )


    def renforge_get_displayable_bounds(
        project_path: str,
        tag: str,
        layer: str = "",
    ) -> dict:
        """Report where a shown image tag was rendered, in logical coordinates."""
        return _log_tool_call(
            name="renforge_get_displayable_bounds",
            params={"project_path": project_path, "tag": tag, "layer": layer},
            project_root=project_path,
            fn=live.get_displayable_bounds,
            args=(project_path, tag),
            kwargs={"layer": layer or None},
        )


    def renforge_position_element(
        project_path: str,
        tag: str,
        xpos: int | float | None = None,
        ypos: int | float | None = None,
        xanchor: int | float | None = None,
        yanchor: int | float | None = None,
        xalign: int | float | None = None,
        yalign: int | float | None = None,
        xoffset: int | float | None = None,
        yoffset: int | float | None = None,
        zoom: float | None = None,
        rotate: float | None = None,
        layer: str = "",
    ) -> dict:
        """Reposition a shown image tag live and return its new logical bounds.

        Provide at least one placement field. The tag keeps its current
        attributes. Positions follow Ren'Py's rule: an integer is absolute
        pixels (``xpos=600`` is 600px), a float is a fraction of the screen
        (``xpos=0.5`` is the centre). Use this to converge on coordinates
        interactively, then write the final values into the ``.rpy`` script.
        """
        placement = {
            "xpos": xpos,
            "ypos": ypos,
            "xanchor": xanchor,
            "yanchor": yanchor,
            "xalign": xalign,
            "yalign": yalign,
            "xoffset": xoffset,
            "yoffset": yoffset,
            "zoom": zoom,
            "rotate": rotate,
        }
        placement = {key: value for key, value in placement.items() if value is not None}
        return _log_tool_call(
            name="renforge_position_element",
            params={"project_path": project_path, "tag": tag, "layer": layer, **placement},
            project_root=project_path,
            fn=live.position_element,
            args=(project_path, tag),
            kwargs={"layer": layer or None, **placement},
        )


    def renforge_hit_test(
        project_path: str,
        x: float,
        y: float,
        coordinate_space: str = "logical",
    ) -> dict:
        """Inspect the interactive focus stack at a coordinate.

        Returns topmost and underneath focusable controls so agents can detect
        transparent overlays that intercept clicks.
        """
        return _log_tool_call(
            name="renforge_hit_test",
            params={
                "project_path": project_path,
                "x": x,
                "y": y,
                "coordinate_space": coordinate_space,
            },
            project_root=project_path,
            fn=live.hit_test,
            args=(project_path, x, y),
            kwargs={"coordinate_space": coordinate_space},
        )


    return {name: value for name, value in locals().items() if name in TOOL_NAMES}


def register(registrar, wrappers) -> None:
    registrar.register_many(wrappers, TOOL_NAMES)
