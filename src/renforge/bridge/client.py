"""RenForge TCP bridge client primitives."""

from __future__ import annotations

import base64
import hashlib
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from renforge.interaction import is_frame_descriptor
from renforge.util.frames import (
    BRIDGE_REQUEST_MAX_BYTES,
    BRIDGE_RESPONSE_MAX_BYTES,
    BRIDGE_WRITE_DEADLINE_SECONDS,
    FRAME_TOO_LARGE,
    FRAME_TIMEOUT,
    RESPONSE_TOO_LARGE,
    TRUNCATED_FRAME,
    FrameError,
    decode_json_object,
    encode_json_line,
    recv_until_newline,
    remaining_timeout,
    send_all_deadline,
)


class BridgeError(RuntimeError):
    """Base error for bridge client failures."""


class BridgeProtocolError(BridgeError):
    """Raised when the bridge response is malformed or invalid."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class BridgeNotRunningError(BridgeProtocolError):
    """No game is running for the project, or its bridge is still starting."""


# reload_script() keeps the listener alive but aborts the in-flight one-shot
# socket. Those reads look like a timeout or a truncated frame. A refused
# reconnect is a plain BridgeError / OSError. Oversized frames are not retries.
_TRANSIENT_PROTOCOL_CODES = frozenset({FRAME_TIMEOUT, TRUNCATED_FRAME})


def is_transient_bridge_failure(exc: BaseException) -> bool:
    """Return whether ``exc`` is a transport drop during script reload."""
    if isinstance(exc, BridgeProtocolError):
        return exc.code in _TRANSIENT_PROTOCOL_CODES
    return isinstance(exc, (BridgeError, OSError))


def poll_command(
    client: Any,
    command: str,
    predicate: Callable[[dict], bool],
    *,
    timeout: float,
    pause: float = 0.25,
    payload: dict[str, Any] | None = None,
) -> dict:
    """Poll an idempotent command until ``predicate`` matches or time runs out.

    Live Editor Save calls ``renpy.reload_script()`` on the main thread. The
    bridge listener survives, but the socket already accepted for a status
    read is reset ("Connection reset by peer") or the next connect is refused
    until ``accept()`` resumes. ``command`` must be safe to send again; this
    does not retry clicks, saves, or other mutating calls.
    """
    deadline = time.monotonic() + max(0.0, float(timeout))
    last: dict = {}
    last_error: BaseException | None = None
    while True:
        try:
            reply = client.request(command, payload)
        except (BridgeError, OSError) as exc:
            if not is_transient_bridge_failure(exc):
                raise
            last_error = exc
        else:
            last_error = None
            if not isinstance(reply, dict):
                raise BridgeProtocolError(f"bridge reply for {command!r} was not an object")
            last = reply
            if predicate(reply):
                return reply
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if last_error is not None and not last:
                raise last_error
            return last
        time.sleep(min(max(0.0, pause), remaining))


@dataclass
class BridgeConfig:
    host: str = "127.0.0.1"
    port: int = 0
    token: str = field(default="", repr=False)
    timeout: float = 5.0


def act_payload(
    *,
    interaction: int | None = None,
    control_id: str | None = None,
    text: str | None = None,
    key: str | None = None,
    hold: bool | None = None,
    value: int | float | None = None,
    x: int | float | None = None,
    y: int | float | None = None,
    drop: str | None = None,
    session_id: str | None = None,
    observation_id: str | None = None,
    input_value: Any = None,
    submit: Any = True,
) -> dict[str, Any]:
    """The bridge's ``act`` payload: every field given, under its wire name.

    Only ``None`` is left out: ``hold=False`` is a key-up and ``drop=""`` a
    release onto nothing, so both stay on the wire. A string
    ``input_value`` may become text on the bridge, so it carries ``submit``
    too.
    """
    payload = {name: item for name, item in {
        "interaction": interaction, "id": control_id, "text": text, "key": key,
        "hold": hold, "value": value, "x": x, "y": y, "drop": drop,
        "session_id": session_id, "observation_id": observation_id,
        "input": input_value,
    }.items() if item is not None}
    if text is not None or isinstance(input_value, str):
        payload["submit"] = submit
    return payload


class BridgeClient:
    """Client speaking one-request-per-connection newline-delimited JSON."""

    def __init__(self, config: BridgeConfig):
        self._config = config

    @property
    def config(self) -> BridgeConfig:
        """The bridge endpoint and token this client talks to."""
        return self._config

    @classmethod
    def from_project(cls, project_root: str | Path, *, timeout: float = 5.0) -> "BridgeClient":
        """Build a client from private control-directory bridge metadata.

        The running bridge publishes host/port/token under
        ``<project_root>/.renforge/control/bridge.json`` on startup.
        """
        # Local import avoids the cycle: control.py imports BridgeProtocolError.
        from renforge.bridge.control import read_bridge_info

        info = read_bridge_info(Path(project_root), require_ready=True)
        return cls(
            BridgeConfig(
                host=info.host,
                port=info.port,
                token=info.token,
                timeout=timeout,
            )
        )

    def request(
        self,
        command: str,
        payload: dict[str, Any] | None = None,
        *,
        deadline: float | None = None,
    ) -> dict:
        body = {
            "token": self._config.token,
            "command": command,
            "payload": payload,
        }
        absolute_deadline = (
            float(deadline)
            if deadline is not None
            else time.monotonic() + max(0.001, float(self._config.timeout))
        )
        try:
            payload_bytes = encode_json_line(body)
        except (TypeError, ValueError) as exc:
            raise BridgeProtocolError("bridge request is not JSON-serializable") from exc
        if len(payload_bytes) > BRIDGE_REQUEST_MAX_BYTES:
            raise BridgeProtocolError(
                f"bridge request exceeds {BRIDGE_REQUEST_MAX_BYTES} bytes",
                code=FRAME_TOO_LARGE,
            )

        try:
            connect_timeout = remaining_timeout(absolute_deadline)
            with socket.create_connection(
                (self._config.host, self._config.port),
                timeout=connect_timeout,
            ) as sock:
                write_deadline = min(
                    absolute_deadline,
                    time.monotonic() + BRIDGE_WRITE_DEADLINE_SECONDS,
                )
                send_all_deadline(sock, payload_bytes, deadline=write_deadline)
                line = recv_until_newline(
                    sock,
                    max_bytes=BRIDGE_RESPONSE_MAX_BYTES,
                    deadline=absolute_deadline,
                )
                response = decode_json_object(line)
        except FrameError as exc:
            code = exc.code
            if code == FRAME_TOO_LARGE:
                code = RESPONSE_TOO_LARGE if "response" in exc.message else FRAME_TOO_LARGE
            if code == FRAME_TOO_LARGE and len(payload_bytes) <= BRIDGE_REQUEST_MAX_BYTES:
                code = RESPONSE_TOO_LARGE
            raise BridgeProtocolError(exc.message, code=code) from exc
        except OSError as exc:
            raise BridgeError(f"bridge connection failed: {exc}") from exc

        return response

    def _checked(self, command: str, payload: dict[str, Any] | None = None, *, deadline: float | None = None) -> dict:
        """``request`` that raises :class:`BridgeError` when the reply carries an error."""
        reply = self.request(command, payload, deadline=deadline)
        if reply.get("error") is not None:
            raise BridgeError(f"bridge error on '{command}': {reply['error']}")
        return reply

    @staticmethod
    def _normalize_error_reply(reply: dict) -> dict:
        if reply.get("error") is None or reply.get("ok") is False:
            return reply
        result = dict(reply)
        result["ok"] = False
        return result

    def ping(self) -> dict:
        return self.request("ping")

    def _refuse_unchecked_guard(self, capability: str) -> dict | None:
        """A refusal when the running bridge does not name ``capability`` in its ping; else None.

        A game process that renforge_launch reused can run a bridge from
        before the guards: it ignores their fields and acts anyway, so a
        guarded request must not reach it.
        """
        capabilities = self.ping().get("capabilities")
        if isinstance(capabilities, list) and capability in capabilities:
            return None
        return {"ok": False, "error": "GUARD_UNSUPPORTED",
                "detail": "the running game's bridge cannot check this guard; restart the game "
                          "with renforge_launch to load the current bridge"}

    def session_info(self) -> dict:
        """``savedir``, ``home``, and every active ``save_locations`` entry of the running game."""
        reply = self._checked("session_info")
        return {
            "savedir": reply.get("savedir"),
            "home": reply.get("home"),
            "save_locations": reply.get("save_locations"),
        }

    def get_state(
        self,
        include: list[str] | tuple[str, ...] | None = None,
        *,
        state_profile: str | None = None,
        variables: list[str] | tuple[str, ...] | None = None,
    ) -> dict:
        """Return live state, with optional compact metrics/audio sections.

        ``state_profile`` may be ``minimal``, ``interaction``, ``debug``, or
        ``full`` (default on the bridge). ``variables`` selects additional store
        paths when the profile is not full.
        """
        payload: dict[str, Any] = {}
        if include is not None:
            payload["include"] = list(include)
        if state_profile is not None:
            payload["state_profile"] = state_profile
        if variables is not None:
            payload["variables"] = list(variables)
        return self._checked("get_state", payload or None)

    def get_metrics(self) -> dict:
        """Return render, image-cache, and logical/physical window metrics."""
        return self._checked("get_metrics")

    def get_audio_state(self) -> dict:
        """Return the current file, volume, and pause state for each channel."""
        return self._checked("get_audio_state")

    def inspect_screen(self, name: str) -> dict:
        """Inspect an active screen's layer, scope, and passed arguments."""
        reply = self.request("inspect_screen", {"name": name})
        if reply.get("error") is not None and reply.get("active") is not False:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def eval_expr(self, expr: str) -> Any:
        return self._checked("eval", {"expr": expr})["value"]

    def get_var(self, name: str) -> Any:
        return self._checked("get_var", {"name": name})["value"]

    def set_var(self, name: str, value: Any) -> dict:
        return self._checked("set_var", {"name": name, "value": value})

    def screenshot(self, width: int = 0, height: int = 0) -> bytes:
        """Return the current game frame as PNG bytes."""
        reply = self._checked("screenshot", {"width": width, "height": height})
        encoded = reply.get("base64")
        if not encoded:
            raise BridgeProtocolError("screenshot reply missing 'base64' data")
        return base64.b64decode(encoded)

    def screenshot_hash(self, width: int = 0, height: int = 0) -> str:
        """Return a SHA-256 fingerprint of the current game frame.

        The bridge includes the fingerprint in newer screenshot replies.  For
        older injected bridges (which only return ``base64``), it is computed
        locally so callers can still use it as a click guard.
        """
        reply = self._checked("screenshot", {"width": width, "height": height})
        encoded = reply.get("base64")
        if not encoded:
            raise BridgeProtocolError("screenshot reply missing 'base64' data")
        digest = reply.get("sha256")
        if isinstance(digest, str) and digest:
            return digest
        try:
            data = base64.b64decode(encoded)
        except (ValueError, TypeError) as exc:
            raise BridgeProtocolError("screenshot reply has invalid 'base64' data") from exc
        return hashlib.sha256(data).hexdigest()

    def advance(self) -> dict:
        """Advance the current dialogue (posts a 'dismiss' event)."""
        return self._checked("advance")

    def observe(self, *, screenshot: bool = False, deadline: float | None = None) -> dict:
        """Return raw interaction records. The host classifies them."""
        reply = self.request(
            "observe",
            {"screenshot": bool(screenshot)},
            deadline=deadline,
        )
        return self._normalize_error_reply(reply)

    def progression(self, action: str, operation_id: str, *, deadline: float | None = None, **options) -> dict:
        """Start or stop an owned, leased native-skip operation.

        ``options`` (``reason`` and the like) never replace the operation's
        ``id``.
        """
        return self._normalize_error_reply(self.request("progression", {
            **options, "action": action, "id": operation_id,
        }, deadline=deadline))

    def act(
        self,
        *,
        interaction: int | None = None,
        control_id: str | None = None,
        text: str | None = None,
        key: str | None = None,
        hold: bool | None = None,
        value: int | float | None = None,
        x: int | float | None = None,
        y: int | float | None = None,
        drop: str | None = None,
        session_id: str | None = None,
        observation_id: str | None = None,
        submit: bool = True,
        input_value: Any = None,
        deadline: float | None = None,
    ) -> dict:
        """Activate one control id, or post one physical key, on this interaction.

        ``input_value`` is the single value the bridge interprets by control
        type (text, bar value, viewport ``{"x", "y"}``, or drop target id).
        """
        payload = act_payload(
            interaction=interaction, control_id=control_id, text=text, key=key, hold=hold, value=value,
            x=x, y=y, drop=drop, session_id=session_id, observation_id=observation_id,
            input_value=input_value, submit=submit,
        )
        return self.send_act(payload, deadline=deadline)

    def send_act(self, payload: Mapping[str, Any], *, deadline: float | None = None) -> dict:
        """Send one act request with *payload* exactly as given.

        For a caller that built and validated the payload itself; the keys are
        the bridge's (``id``, ``input``, ``submit`` and so on, as :meth:`act`
        builds them). The reply follows :meth:`act`'s contract: an error the
        bridge did not mark ``ok: false`` leaves the outcome unknown.
        """
        reply = self.request("act", dict(payload), deadline=deadline)
        if reply.get("error") is not None and reply.get("ok") is not False:
            return {**reply, "ok": False, "action_outcome": "unknown", "retry_safe": False}
        return self._normalize_error_reply(reply)

    def dismiss_if(self, *, interaction: int, session_id: str | None = None, observation_id: str | None = None,
                   past_optional_controls: bool = False, allow_pause: bool = False,
                   deadline: float | None = None) -> dict:
        """Post dismiss only when this interaction still listens for it.

        ``past_optional_controls`` dismisses a line even when buttons are shown
        beside it, as a reader clicking the line would. ``allow_pause`` also
        accepts a frame that is unstable only because a pause is pending.
        """
        payload: dict[str, Any] = {"interaction": interaction}
        if past_optional_controls:
            payload["past_optional_controls"] = True
        if allow_pause:
            payload["allow_pause"] = True
        if session_id is not None:
            payload["session_id"] = session_id
        if observation_id is not None:
            payload["observation_id"] = observation_id
        return self._normalize_error_reply(self.request("dismiss_if", payload, deadline=deadline))

    def control(
        self,
        action: str,
        *,
        interaction_id: str | None = None,
    ) -> dict:
        """Run a named runtime control action inside the Ren'Py bridge."""
        payload: dict[str, Any] = {"action": action}
        if interaction_id is not None:
            payload["interaction_id"] = interaction_id
        reply = self.request("control", payload)
        if reply.get("error") is not None:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def send_input(
        self,
        *,
        text: str | None = None,
        key: str | None = None,
        scroll: dict[str, Any] | None = None,
        drag: dict[str, Any] | None = None,
        submit: bool = False,
    ) -> dict:
        """Send exactly one text, named-key, scroll, or drag input operation."""
        payload: dict[str, Any] = {
            "text": text,
            "key": key,
            "scroll": scroll,
            "drag": drag,
            "submit": bool(submit),
        }
        # Keep omitted optional modes out of the wire payload so callers can
        # distinguish an explicit empty text operation from a missing mode.
        payload = {name: value for name, value in payload.items() if value is not None}
        reply = self.request("send_input", payload)
        if reply.get("error") is not None:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def save_slot(self, slot: str, *, extra_info: str = "") -> dict:
        """Save the current game state under a named slot."""
        return self._normalize_error_reply(
            self.request("save_slot", {"slot": slot, "extra_info": extra_info})
        )

    def load_slot(self, slot: str) -> dict:
        """Schedule loading a named save slot inside the Ren'Py main loop."""
        return self._normalize_error_reply(self.request("load_slot", {"slot": slot}))

    def list_slots(self, *, regexp: str | None = None) -> dict:
        """Return named save slots with compact metadata and no screenshots."""
        return self._normalize_error_reply(self.request("list_slots", {"regexp": regexp}))

    def poll_events(self, since: int = 0, *, deadline: float | None = None) -> dict:
        """Return pushed events with ``seq > since`` plus the current cursor.

        Reply shape: ``{"events": [...], "cursor": <int>, "oldest_cursor":
        <int>, "truncated": <bool>}``; ``truncated`` is true when events after
        ``since`` already left the bridge's bounded buffer.
        """
        return self._checked("poll_events", {"since": since}, deadline=deadline)

    def list_choices(self) -> list[dict[str, Any]]:
        """Return textual focusables as ``index``, ``text``, and ``screen``."""
        return self._checked("list_choices")["choices"]

    def list_menu_choices(self) -> list[dict[str, Any]]:
        """Return visible controls backed by the active Ren'Py menu's ``items``."""
        return self._checked("list_menu_choices")["choices"]

    def list_menu_choices_info(self) -> dict[str, Any]:
        """Return the menu ``choices`` with the ``observation_id`` of the frame they were listed from.

        Passed to :meth:`select_choice` with a listed ``index``, that id makes
        the bridge refuse the index once the frame changed.
        """
        return self._checked("list_menu_choices")

    def select_choice(self, text: str | None = None, index: int | None = None,
                      *, interaction: int | None = None, session_id: str | None = None,
                      observation_id: str | None = None) -> dict:
        """Select a current choice, optionally guarded by an observation identity.

        A refusal (no match, an ambiguous caption, a disabled or covered
        choice, a stale guard) is returned as ``{"ok": False, "error": ...}``
        rather than raised, so callers must check ``ok``. A guarded selection
        to a bridge that cannot check its guards is refused with
        ``GUARD_UNSUPPORTED`` before anything is sent; an unguarded one works
        with any bridge.
        """
        guards = {key: value for key, value in dict(interaction=interaction,
                  session_id=session_id, observation_id=observation_id).items() if value is not None}
        if guards:
            refusal = self._refuse_unchecked_guard("select_choice_guards")
            if refusal is not None:
                return refusal
        payload = {"text": text, "index": index}
        payload.update(guards)
        return self._normalize_error_reply(self.request("select_choice", payload))

    def list_ui_elements(
        self,
        *,
        screen: str | None = None,
        text: str | None = None,
        element_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return visible focusable controls and their screen-space bounds.

        Each element has a stable-for-the-current-frame ``id``, optional
        ``text``, ``type``/``role``, ``screen``, ``enabled``, and a ``bounds``
        object containing integer ``x``, ``y``, ``width`` and ``height``.
        Optional filters are applied by the bridge before the response is
        returned.
        """
        return self.list_ui_elements_info(
            screen=screen,
            text=text,
            element_type=element_type,
        )["elements"]

    def list_ui_elements_info(
        self,
        *,
        screen: str | None = None,
        text: str | None = None,
        element_type: str | None = None,
    ) -> dict[str, Any]:
        """Return UI elements plus the frame id used to guard a click."""
        payload: dict[str, Any] = {}
        if screen is not None:
            payload["screen"] = screen
        if text is not None:
            payload["text"] = text
        if element_type is not None:
            payload["type"] = element_type
        reply = self._checked("list_ui_elements", payload or None)
        elements = reply.get("elements")
        if not isinstance(elements, list):
            raise BridgeProtocolError("list_ui_elements reply missing 'elements' list")
        return reply

    def click_element(
        self,
        text: str | None = None,
        id: str | None = None,
        *,
        screen: str | None = None,
        exact: bool = False,
        element_id: str | None = None,
        expected_frame_id: str | None = None,
        interaction_id: str | None = None,
    ) -> dict:
        """Click a visible focusable element by text or its returned ``id``.

        Text matching is case-insensitive and substring-based by default. Set
        ``exact=True`` when duplicate/partial labels should not be accepted.
        ``element_id`` is an alias for ``id`` for callers that avoid Python's
        built-in name.
        """
        if id is None:
            id = element_id
        payload: dict[str, Any] = {"text": text, "id": id, "exact": bool(exact)}
        if screen is not None:
            payload["screen"] = screen
        if expected_frame_id is not None:
            payload["expected_frame_id"] = expected_frame_id
        if interaction_id is not None:
            payload["interaction_id"] = interaction_id
        reply = self.request("click_element", payload)
        if reply.get("error") is not None:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def hover_element(
        self,
        text: str | None = None,
        id: str | None = None,
        *,
        screen: str | None = None,
        exact: bool = False,
        element_id: str | None = None,
        expected_frame_id: str | None = None,
    ) -> dict[str, Any]:
        """Move the pointer over a visible control without clicking it."""
        if id is None:
            id = element_id
        payload: dict[str, Any] = {"text": text, "id": id, "exact": bool(exact)}
        if screen is not None:
            payload["screen"] = screen
        if expected_frame_id is not None:
            payload["expected_frame_id"] = expected_frame_id
        reply = self.request("hover_element", payload)
        if reply.get("error") is not None:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def get_ui_element_bounds(
        self,
        text: str | None = None,
        id: str | None = None,
        *,
        screen: str | None = None,
        exact: bool = False,
        element_id: str | None = None,
        expected_frame_id: str | None = None,
    ) -> dict[str, Any]:
        """Return focus and painted bounds for a visible UI element."""
        if id is None:
            id = element_id
        payload: dict[str, Any] = {"text": text, "id": id, "exact": bool(exact)}
        if screen is not None:
            payload["screen"] = screen
        if expected_frame_id is not None:
            payload["expected_frame_id"] = expected_frame_id
        reply = self.request("get_ui_element_bounds", payload)
        if reply.get("error") is not None:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def get_displayable_bounds(
        self,
        tag: str,
        *,
        layer: str | None = None,
    ) -> dict[str, Any]:
        """Return where a shown image ``tag`` was rendered, in logical pixels.

        The reply carries ``bounds`` (integer ``x``/``y``/``width``/``height``),
        ``center``, and ``coordinate_space: "logical"``. When the tag is not
        showing, ``ok`` is ``False`` and ``showing_tags`` lists what is on the
        layer instead. A guard error is a normal control result here, so this
        does not raise on a missing tag.
        """
        payload: dict[str, Any] = {"tag": tag}
        if layer is not None:
            payload["layer"] = layer
        reply = self.request("get_displayable_bounds", payload)
        if reply.get("error") is not None:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def position_element(
        self,
        tag: str,
        *,
        layer: str | None = None,
        **placement: float,
    ) -> dict[str, Any]:
        """Reposition a showing image ``tag`` and return its new bounds.

        ``placement`` accepts any of ``xpos``, ``ypos``, ``xanchor``,
        ``yanchor``, ``xalign``, ``yalign``, ``xoffset``, ``yoffset``, ``zoom``
        and ``rotate``. At least one is required. The tag keeps its current
        attributes, and the reply mirrors :meth:`get_displayable_bounds` plus an
        ``applied`` echo of the placement that was set.
        """
        payload: dict[str, Any] = {"tag": tag}
        if layer is not None:
            payload["layer"] = layer
        for key, value in placement.items():
            if value is not None:
                payload[key] = value
        reply = self.request("show_displayable", payload)
        if reply.get("error") is not None:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def scene_tree(
        self,
        *,
        detail: str | None = None,
        layers: list[str] | tuple[str, ...] | None = None,
        types: list[str] | tuple[str, ...] | None = None,
        screen: str | None = None,
        ids: list[str] | tuple[str, ...] | None = None,
        include: list[str] | tuple[str, ...] | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
        max_text_chars: int | None = None,
    ) -> dict[str, Any]:
        """Return the full perceived scene in logical coordinates.

        Unlike :meth:`list_ui_elements` (focusables only), this walks every
        layer's scene list plus the focus list, reporting each node's ``id``,
        ``type``, ``layer``, ``screen``, ``bounds`` and ``zorder``. ``detail``
        is ``semantic`` (default), ``layout`` or ``raw``;
        ``layers``/``types``/``screen``/``ids`` scope the returned nodes;
        ``include`` opts into extra per-node fields. ``max_depth``,
        ``max_nodes``, and ``max_text_chars`` can lower bridge traversal and
        text-size caps for bounded callers.
        The reply always carries an ``omitted`` completeness hint and reports
        traversal caps through ``truncated`` and ``limits``.
        """
        payload: dict[str, Any] = {}
        if detail is not None:
            payload["detail"] = detail
        if layers is not None:
            payload["layers"] = list(layers)
        if types is not None:
            payload["types"] = list(types)
        if screen is not None:
            payload["screen"] = screen
        if ids is not None:
            payload["ids"] = list(ids)
        if include is not None:
            payload["include"] = list(include)
        if max_depth is not None:
            payload["max_depth"] = max_depth
        if max_nodes is not None:
            payload["max_nodes"] = max_nodes
        if max_text_chars is not None:
            payload["max_text_chars"] = max_text_chars
        reply = self.request("scene_tree", payload or None)
        if reply.get("error") is not None:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def hit_test(
        self,
        x: int | float,
        y: int | float,
        *,
        coordinate_space: str = "logical",
    ) -> dict:
        """Inspect the interactive focus stack at a point."""
        reply = self.request(
            "hit_test",
            {"x": x, "y": y, "coordinate_space": coordinate_space},
        )
        if reply.get("error") is not None:
            result = dict(reply)
            result["ok"] = False
            return result
        return reply

    def click_at(
        self,
        x: int | float,
        y: int | float,
        *,
        expected_screenshot: str | dict[str, Any] | None = None,
        expected_state: dict[str, Any] | None = None,
        expected_screenshot_hash: str | None = None,
        expected_frame_id: str | dict[str, Any] | None = None,
        coordinate_space: str = "logical",
    ) -> dict:
        """Click screen coordinates, optionally guarded by frame/state.

        ``expected_screenshot`` may be a SHA-256 digest (or a bridge screenshot
        guard object containing ``sha256``/``base64``). ``expected_frame_id``
        may also be an observation's ``frame`` descriptor, which the bridge
        checks against the session and capture size; screenshot coordinates
        then refer to the image observe delivered. ``expected_state`` is a subset of ``get_state()`` that must still
        match. A failed guard returns ``{"ok": False, "error": ...}`` and no
        click is sent to Ren'Py. A frame descriptor cannot be combined with
        ``expected_screenshot`` or ``expected_screenshot_hash``: it also sets
        the coordinate space, so the combination is refused rather than one
        guard silently dropped. A descriptor, in either field, sent to a
        bridge that cannot check it is refused with ``GUARD_UNSUPPORTED``.
        """
        is_descriptor = is_frame_descriptor(expected_frame_id)
        if is_descriptor and (expected_screenshot is not None or expected_screenshot_hash is not None):
            return {"ok": False, "error": "a frame descriptor in expected_frame_id cannot be combined "
                                          "with expected_screenshot or expected_screenshot_hash"}
        if is_descriptor or is_frame_descriptor(expected_screenshot):
            # The bridge takes a descriptor from either field.
            # An older bridge takes a descriptor for a hash guard: it checks
            # neither the session nor the delivered size.
            refusal = self._refuse_unchecked_guard("click_at_frame_descriptor")
            if refusal is not None:
                return refusal
        payload: dict[str, Any] = {
            "x": x,
            "y": y,
            "coordinate_space": coordinate_space,
        }
        if expected_screenshot is not None:
            payload["expected_screenshot"] = expected_screenshot
        elif expected_screenshot_hash is not None:
            payload["expected_screenshot"] = expected_screenshot_hash
        elif expected_frame_id is not None:
            payload["expected_frame_id"] = expected_frame_id
        if expected_state is not None:
            payload["expected_state"] = expected_state
        reply = self.request("click_at", payload)
        if reply.get("error") is not None:
            # A stale-frame/state guard is an expected control result, not a
            # transport failure. Keep it structured so an agent can refresh
            # the frame and retry safely.
            result = dict(reply)
            result["ok"] = False
            return result
        return reply
