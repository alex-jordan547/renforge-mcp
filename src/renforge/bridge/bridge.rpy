init python:
    # RenForge in-game bridge.
    #
    # Injected temporarily into <project>/game/ by the launcher and removed
    # afterwards. Opens a localhost TCP server (token-authenticated) so an
    # external client can inspect and drive the running game.
    #
    # Threading model: the socket listener runs on a background thread, but any
    # call into the Ren'Py API MUST happen on the main thread. Each request is
    # therefore handed to the main thread through a queue and executed inside a
    # `config.periodic_callbacks` drain; the listener thread blocks on a
    # per-request Event until the result is ready, then writes the reply.
    #
    # Configuration comes from the environment:
    #   RENFORGE_BRIDGE_TOKEN        required 64-lowercase-hex auth token
    #   RENFORGE_BRIDGE_SESSION_ID   required 32-lowercase-hex session id
    #   RENFORGE_BRIDGE_PROJECT_ROOT required canonical absolute project root
    #   RENFORGE_BRIDGE_PORT         default 0 (an ephemeral port is chosen)
    # The launcher reserves starting metadata at
    #   <project>/.renforge/control/bridge.json
    # Before serving, the bridge validates that record and publishes ready.

    import base64
    import builtins
    import collections
    import hashlib
    import hmac as _hmac
    import inspect
    import json
    import math
    import os
    import queue
    import re
    import socket
    import struct
    import sys
    import threading
    import time
    import types

    try:
        import pygame_sdl2 as pygame
    except Exception:
        # A real Ren'Py SDK always provides pygame_sdl2. Keeping the import
        # optional lets the bridge's non-engine RPC tests load this file with a
        # minimal fake runtime; input commands report a clear error if events
        # cannot be posted.
        pygame = None

    # Keep runtime state off renpy.store / rollback. `init python` top-level
    # names become store fields; a Queue/lock inside the bridge is not picklable
    # and would break QuickSave. A dedicated sys.modules entry is never saved.
    if "_renforge_runtime" not in sys.modules:
        sys.modules["_renforge_runtime"] = types.ModuleType("_renforge_runtime")
    _renforge_runtime = sys.modules["_renforge_runtime"]
    if not hasattr(_renforge_runtime, "bridge"):
        _renforge_runtime.bridge = None

    # Replaced with the canonical module source by launcher.bridge_payload().
    # Execute in a normal module: game store names and rollback cannot replace
    # its builtins, imports, or predicate globals.
    _renforge_runtime.interaction = types.ModuleType("_renforge_interaction")
    sys.modules["_renforge_interaction"] = _renforge_runtime.interaction
    exec(compile("__RENFORGE_INTERACTION_SOURCE__", "renforge/interaction.py", "exec"),
         _renforge_runtime.interaction.__dict__)

    # The plain object: `object` in init python is Ren'Py's RevertableObject,
    # whose changes go into the rollback log, and saving would then pickle the
    # bridge's queue and locks ("cannot pickle '_thread.lock' object").
    class _RenforgeRequest(builtins.object):
        # NB: no __slots__ — Ren'Py forbids slotted classes in init python
        # (they are incompatible with its rollback machinery).
        def __init__(self, command, payload):
            self.command = command
            self.payload = payload
            self.event = threading.Event()
            self.result = None
            self.error = None

    class _RenforgeBridge(builtins.object):
        def __init__(self, host, port, token, project_root, session_id):
            self.host = host
            self.port = port
            self.token = token
            self.project_root = project_root
            self.session_id = session_id
            self.requests = queue.Queue()
            self.stop = threading.Event()
            self.thread = None
            self.current_label = None
            # Pushed events buffer (main-thread only): dialogue lines, label
            # entries and exceptions. Clients retrieve them via `poll_events`.
            self.events = collections.deque(maxlen=1000)
            self.event_seq = 0
            self.last_say = None
            self.prev_exception_handler = None
            # Correlation id for the command currently executing on the main
            # thread; business events inherit it so agents can attribute effects.
            self.current_correlation_id = None
            self.prev_skipping = None
            self.prev_afm = None
            self.prev_history_index = None
            self.interaction_counter = 0
            # ui.interact generation: observe, control discovery caches and a
            # pending pointer click all key on it. This is not
            # interaction_counter, which is only a correlation id for business events.
            self.observe_generation = 0
            self.last_who = None
            # Keys renforge_act holds down, so a release is accepted after the interaction changed.
            self.held_keys = builtins.set()
            # Counts say statements; a line shown again by the same run of its statement keeps its id.
            self.say_id = 0
            self.say_recorded = False
            # The say callbacks saw a line they could not read; observe then
            # does not fall back to the previous statement's text.
            self.say_unknown = False
            self._skip_reason_hint = None
            # The native-skip operation the host started (see _renforge_h_progression), or None.
            self.progression = None
            self.pointer_click = None
            self.current_request = None
            self.nested_reply_request = None
            self.callback_faults = builtins.set()
            self.say_ended_generation = None
            self.pending_ending = None
            self.ending = None
            self.ending_counter = 0

        def push_event(self, kind, data):
            self.event_seq += 1
            record = {
                "seq": self.event_seq,
                "type": kind,
                "timestamp": time.time(),
            }
            if self.current_correlation_id is not None:
                record["correlation_id"] = self.current_correlation_id
            if data:
                record.update(data)
            self.events.append(record)
            return record

    def _renforge_type_label(value):
        try:
            name = type(value).__name__
        except Exception:
            return "object"
        if not isinstance(name, str) or not name:
            return "object"
        if len(name) > 80:
            return name[:80]
        return name

    def _renforge_jsonable(value):
        """Best-effort conversion of a Python value to something JSON-safe.

        Does not call user conversion hooks such as ``__repr__`` or ``__str__``.
        """
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, (list, tuple)):
            return [_renforge_jsonable(v) for v in value]
        if isinstance(value, builtins.dict):
            out = {}
            for k, v in value.items():
                if k is None or isinstance(k, (bool, int, float, str)):
                    key = str(k)
                else:
                    key = "<%s>" % _renforge_type_label(k)
                out[key] = _renforge_jsonable(v)
            return out
        return "<%s>" % _renforge_type_label(value)

    def _renforge_store_snapshot():
        snapshot = {}
        for name, value in list(vars(renpy.store).items()):
            if name.startswith("_"):
                continue
            if callable(value):
                continue
            try:
                json.dumps(value)
            except (TypeError, ValueError):
                continue
            snapshot[name] = value
        return snapshot

    _RENFORGE_STATE_INCLUDES = ("metrics", "audio")

    def _renforge_state_includes(payload):
        """Validate the optional, compact sections requested with get_state."""
        payload = payload or {}
        if "include" not in payload or payload.get("include") is None:
            return [], None
        include = payload.get("include")
        if isinstance(include, str) or not isinstance(include, (builtins.list, tuple)):
            return [], "include must be a list containing only: metrics, audio"
        unknown = [name for name in include if name not in _RENFORGE_STATE_INCLUDES]
        if unknown:
            return [], "include contains unsupported values: %s (supported: metrics, audio)" % ", ".join(str(name) for name in unknown)
        return list(builtins.dict.fromkeys(include)), None

    def _renforge_size(value):
        if not isinstance(value, (list, tuple)) or len(value) < 2:
            return None
        try:
            return {"width": int(value[0]), "height": int(value[1])}
        except (TypeError, ValueError, OverflowError):
            return None

    def _renforge_physical_size():
        get_size = getattr(renpy, "get_physical_size", None)
        if callable(get_size):
            try:
                size = _renforge_size(get_size())
                if size is not None:
                    return size
            except Exception:
                pass

        draw = getattr(getattr(renpy, "display", None), "draw", None)
        get_size = getattr(draw, "get_physical_size", None)
        if callable(get_size):
            try:
                size = _renforge_size(get_size())
                if size is not None:
                    return size
            except Exception:
                pass

        preferences = getattr(getattr(renpy, "game", None), "preferences", None)
        size = _renforge_size(getattr(preferences, "physical_size", None))
        if size is not None:
            return size

        config = getattr(renpy, "config", None)
        width = getattr(config, "physical_width", None)
        height = getattr(config, "physical_height", None)
        if width and height:
            return _renforge_size((width, height))
        return None

    def _renforge_h_get_metrics(payload):
        """Return inexpensive frame, image-cache, and window diagnostics."""
        interface = getattr(getattr(renpy, "display", None), "interface", None)
        frame_times = list(getattr(interface, "frame_times", None) or [])
        intervals = []
        for previous, current in zip(frame_times, frame_times[1:]):
            try:
                delta = float(current) - float(previous)
            except (TypeError, ValueError):
                continue
            if delta > 0:
                intervals.append(delta)

        fps = 0.0
        if intervals:
            recent = intervals[-10:]
            average = sum(recent) / len(recent)
            if average > 0:
                fps = 1.0 / average

        render_time_ms = None
        get_render_time = getattr(renpy, "get_render_time", None)
        if callable(get_render_time):
            try:
                render_time_ms = float(get_render_time()) * 1000.0
            except (TypeError, ValueError, OverflowError):
                render_time_ms = None
        if render_time_ms is None:
            render_time_ms = (intervals[-1] * 1000.0) if intervals else 0.0

        image_cache_size = 0
        image_cache_entries = 0
        image_cache_limit = None
        image_module = getattr(getattr(renpy, "display", None), "im", None)
        image_cache = getattr(image_module, "cache", None)
        if image_cache is not None:
            get_total_size = getattr(image_cache, "get_total_size", None)
            try:
                if callable(get_total_size):
                    image_cache_size = get_total_size()
                else:
                    image_cache_size = getattr(image_cache, "cache_size", 0)
                image_cache_entries = len(getattr(image_cache, "cache", {}) or {})
                image_cache_limit = getattr(image_cache, "cache_limit", None)
            except Exception:
                image_cache_size = 0

        config = getattr(renpy, "config", None)
        logical = _renforge_size((
            getattr(config, "screen_width", None),
            getattr(config, "screen_height", None),
        ))
        return {
            "render_time_ms": _renforge_jsonable(render_time_ms),
            "fps": _renforge_jsonable(fps),
            "image_cache_size": _renforge_jsonable(image_cache_size),
            "image_cache_entries": _renforge_jsonable(image_cache_entries),
            "image_cache_limit": _renforge_jsonable(image_cache_limit),
            "window": {
                "logical": logical,
                "physical": _renforge_physical_size(),
            },
        }

    def _renforge_audio_channel_names():
        names = []
        audio = getattr(getattr(renpy, "audio", None), "audio", None)
        for channel in list(getattr(audio, "all_channels", None) or []):
            name = getattr(channel, "name", channel)
            if name is not None and str(name) not in names:
                names.append(str(name))
        for name in list((getattr(audio, "channels", None) or {}).keys()):
            if str(name) not in names:
                names.append(str(name))
        if not names:
            names = ["music", "sound", "voice"]
        return names

    def _renforge_audio_value(music, channel, method_name):
        method = getattr(music, method_name, None)
        if not callable(method):
            return None
        try:
            return _renforge_jsonable(method(channel=channel))
        except TypeError:
            try:
                return _renforge_jsonable(method(channel))
            except Exception:
                return None
        except Exception:
            return None

    def _renforge_h_get_audio_state(payload):
        """Return one compact record for every registered audio channel."""
        music = getattr(renpy, "music", None)
        audio = getattr(getattr(renpy, "audio", None), "audio", None)
        channels = getattr(audio, "channels", None) or {}
        result = {}
        for name in _renforge_audio_channel_names():
            channel = channels.get(name)
            playing = _renforge_audio_value(music, name, "get_playing")
            volume = _renforge_audio_value(music, name, "get_volume")
            pause = _renforge_audio_value(music, name, "get_pause")
            if channel is not None:
                if volume is None:
                    volume = _renforge_jsonable(getattr(channel, "actual_volume", None))
                    if volume is None:
                        volume = _renforge_jsonable(getattr(channel, "chan_volume", None))
                if pause is None:
                    context = getattr(channel, "context", None)
                    pause = _renforge_jsonable(getattr(context, "pause", None))
            result[name] = {
                "playing": playing,
                "volume": volume,
                "pause": pause,
            }
        return result

    def _renforge_screen_display_name(displayable, fallback):
        raw_name = getattr(displayable, "screen_name", None)
        if isinstance(raw_name, (list, tuple)):
            raw_name = " ".join(str(part) for part in raw_name)
        if raw_name:
            return str(raw_name)
        return fallback

    def _renforge_h_inspect_screen(payload):
        payload = payload or {}
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip():
            return {"ok": False, "error": "screen name is required"}
        name = name.strip()
        get_screen = getattr(renpy, "get_screen", None)
        if not callable(get_screen):
            return {"ok": False, "error": "screen inspection is unavailable"}
        try:
            displayable = get_screen(name)
        except Exception as exc:
            return {"ok": False, "error": "could not inspect screen %s: %s" % (name, exc)}
        if displayable is None:
            return {
                "ok": True,
                "active": False,
                "name": name,
                "error": "screen not showing: %s" % name,
            }

        raw_scope = getattr(displayable, "scope", {}) or {}
        try:
            scope_items = raw_scope.items()
        except AttributeError:
            scope_items = []
        scope = {}
        for key, value in scope_items:
            if str(key) in ("_args", "_kwargs", "_scope", "_name", "_debug"):
                continue
            scope[str(key)] = _renforge_jsonable(value)

        raw_args = raw_scope.get("_args", ()) if hasattr(raw_scope, "get") else ()
        raw_kwargs = raw_scope.get("_kwargs", {}) if hasattr(raw_scope, "get") else {}
        if raw_args is None:
            raw_args = ()
        if not isinstance(raw_args, (list, tuple)):
            raw_args = (raw_args,)
        if not isinstance(raw_kwargs, builtins.dict):
            raw_kwargs = {}
        arguments = {
            "args": _renforge_jsonable(list(raw_args)),
            "kwargs": _renforge_jsonable(raw_kwargs),
        }
        return {
            "ok": True,
            "active": True,
            "name": _renforge_screen_display_name(displayable, name),
            "layer": _renforge_jsonable(getattr(displayable, "layer", None)),
            "scope": scope,
            "arguments": arguments,
        }

    def _renforge_selected_store_variables(names):
        """Return a compact map of selected store paths (supports dotted names)."""
        selected = {}
        if not names:
            return selected
        store = renpy.store
        for raw_name in names:
            try:
                name = str(raw_name)
            except Exception:
                continue
            if not name:
                continue
            if "." not in name:
                if hasattr(store, name):
                    try:
                        selected[name] = _renforge_jsonable(getattr(store, name))
                    except Exception:
                        pass
                continue
            # Dotted path: walk attributes from renpy.store / renpy modules.
            parts = name.split(".")
            current = store
            if parts[0] == "config":
                current = renpy.config
                parts = parts[1:]
            elif parts[0] == "_preferences":
                current = getattr(store, "_preferences", None)
                parts = parts[1:]
            ok = current is not None
            for part in parts:
                if not ok:
                    break
                try:
                    current = getattr(current, part)
                except Exception:
                    ok = False
            if ok:
                try:
                    selected[name] = _renforge_jsonable(current)
                except Exception:
                    pass
        return selected

    def _renforge_h_session_info(payload):
        """Where this game keeps its saves and HOME, for a server deciding whether to reuse it."""
        savedir = getattr(renpy.config, "savedir", None)
        home = os.environ.get("USERPROFILE" if os.name == "nt" else "HOME")
        # Ren'Py reads and writes every registered location (game/saves and
        # config.extra_savedirs too), so report them all, or None when the
        # list cannot be read.
        save_locations = None
        try:
            location = getattr(getattr(renpy, "loadsave", None), "location", None)
            directories = [getattr(item, "directory", None) for item in location.locations]
            if all(isinstance(item, str) and item for item in directories):
                save_locations = directories
        except Exception:
            save_locations = None
        return {
            "ok": True,
            "savedir": savedir if isinstance(savedir, str) and savedir else None,
            "home": home or None,
            "save_locations": save_locations,
        }

    def _renforge_h_get_state(payload):
        include, include_error = _renforge_state_includes(payload)
        if include_error is not None:
            return {"ok": False, "error": include_error}
        payload = payload or {}
        profile = payload.get("state_profile") or "full"
        try:
            profile = str(profile).strip().lower()
        except Exception:
            profile = "full"
        if profile not in ("minimal", "interaction", "debug", "full"):
            return {
                "ok": False,
                "error": "state_profile must be one of: minimal, interaction, debug, full",
            }
        try:
            showing = list(renpy.get_showing_tags())
        except Exception:
            showing = []
        try:
            menu_active = renpy.get_screen("choice") is not None
        except Exception:
            menu_active = False
        bridge = _renforge_runtime.bridge
        result = {
            "current_label": bridge.current_label if bridge is not None else None,
            "showing_tags": showing,
            "menu": menu_active,
            "state_profile": profile,
        }
        if bridge is not None and getattr(bridge, "last_say", None):
            result["dialogue"] = bridge.last_say
        try:
            result["skipping"] = _renforge_jsonable(getattr(renpy.config, "skipping", None))
        except Exception:
            pass
        try:
            prefs = getattr(renpy.store, "_preferences", None)
            if prefs is not None:
                result["auto"] = bool(getattr(prefs, "afm_enable", False))
        except Exception:
            pass
        try:
            prefs = getattr(renpy.store, "_preferences", None)
            language = getattr(prefs, "language", None) if prefs is not None else None
            if language is None:
                language = getattr(renpy.config, "language", None)
            result["language"] = _renforge_jsonable(language)
        except Exception:
            result["language"] = None

        extra_vars = payload.get("variables") or payload.get("variable_names") or []
        if isinstance(extra_vars, str):
            extra_vars = [extra_vars]
        if profile == "full":
            result["variables"] = _renforge_store_snapshot()
        elif profile in ("interaction", "debug"):
            names = [
                "config.skipping",
                "_preferences.skip_after_choices",
                "_preferences.skip_unseen",
                "_preferences.afm_enable",
            ]
            if extra_vars:
                names.extend(list(extra_vars))
            selected = _renforge_selected_store_variables(names)
            if selected:
                result["variables"] = selected
        elif extra_vars:
            selected = _renforge_selected_store_variables(list(extra_vars))
            if selected:
                result["variables"] = selected

        if "metrics" in include:
            result["metrics"] = _renforge_h_get_metrics({})
        if "audio" in include:
            result["audio"] = {"channels": _renforge_h_get_audio_state({})}
        return result

    # --- handlers: all run on the MAIN thread -----------------------------

    # Request guards this bridge enforces. A bridge from before them ignores
    # the guard fields and acts anyway, so the host sends a guarded request
    # only to a bridge whose ping names its guard here.
    _RENFORGE_CAPABILITIES = ("select_choice_guards", "click_at_frame_descriptor")

    def _renforge_h_ping(payload):
        return {"ok": True, "pong": True, "capabilities": builtins.list(_RENFORGE_CAPABILITIES)}

    def _renforge_h_get_metrics_handler(payload):
        return {"ok": True, "metrics": _renforge_h_get_metrics(payload)}

    def _renforge_h_get_audio_state_handler(payload):
        return {"ok": True, "channels": _renforge_h_get_audio_state(payload)}

    def _renforge_h_eval(payload):
        expr = (payload or {}).get("expr", "")
        value = eval(expr, {"__builtins__": __builtins__}, vars(renpy.store))
        return {"expr": expr, "value": _renforge_jsonable(value)}

    def _renforge_h_get_var(payload):
        name = (payload or {}).get("name")
        return {"name": name, "value": _renforge_jsonable(getattr(renpy.store, name))}

    def _renforge_h_set_var(payload):
        name = (payload or {}).get("name")
        value = (payload or {}).get("value")
        setattr(renpy.store, name, value)
        return {"name": name, "value": value, "ok": True}

    def _renforge_h_screenshot(payload):
        payload = payload or {}
        width = int(payload.get("width", 0) or 0)
        height = int(payload.get("height", 0) or 0)
        # A single dimension keeps the game's aspect ratio.
        note = None
        logical_width = getattr(renpy.config, "screen_width", None)
        logical_height = getattr(renpy.config, "screen_height", None)
        if logical_width and logical_height:
            if width and not height:
                height = max(1, int(round(width * logical_height / float(logical_width))))
            elif height and not width:
                width = max(1, int(round(height * logical_width / float(logical_height))))
        elif (width and not height) or (height and not width):
            # Never silently ignore the requested size: without the logical
            # ratio the frame comes back at native resolution, so say so.
            width = height = 0
            note = "aspect ratio unavailable; captured at native resolution"
        size = (width, height) if (width and height) else None
        data = renpy.screenshot_to_bytes(size)  # PNG bytes
        reply = {
            "format": "png",
            "base64": base64.b64encode(data).decode("ascii"),
            # The digest lets an external client use the exact frame it
            # inspected as an optimistic click guard, without storing image
            # data in the bridge process.
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        if note:
            reply["note"] = note
        return reply

    def _renforge_h_advance(payload):
        # Post a "dismiss" event (the keymap action that advances dialogue).
        # queue_event is documented as thread-safe; the interaction loop
        # consumes it on the next frame.
        renpy.exports.queue_event("dismiss")
        return {"ok": True}

    # Readable input names that are semantic Ren'Py keymap actions. Keeping
    # these as names (rather than SDK integer constants) means they continue
    # to respect a game's customized config.keymap.
    _RENFORGE_INPUT_KEYMAP = {
        "enter": ("input_enter", "dismiss", "button_select"),
        "return": ("input_enter", "dismiss", "button_select"),
        "esc": ("game_menu",),
        "escape": ("game_menu",),
        "up": ("focus_up", "input_up", "viewport_uparrow", "bar_up"),
        "down": ("focus_down", "input_down", "viewport_downarrow", "bar_down"),
        "left": ("focus_left", "input_left", "viewport_leftarrow", "bar_left"),
        "right": ("focus_right", "input_right", "viewport_rightarrow", "bar_right"),
        "pageup": ("rollback", "viewport_pageup"),
        "pagedown": ("rollforward", "viewport_pagedown"),
        "backspace": ("input_backspace",),
        "delete": ("input_delete", "save_delete"),
        "home": ("input_home",),
        "end": ("input_end",),
        "space": ("dismiss", "button_select"),
        "tab": ("toggle_skip",),
    }

    # A small explicit set of keys without a useful Ren'Py semantic action.
    # These are posted as real KEYDOWN/KEYUP pairs so custom screens can bind
    # them with a normal key statement.
    _RENFORGE_DIRECT_KEY_ATTRS = {
        "f1": "K_F1",
        "f2": "K_F2",
        "f3": "K_F3",
        "f4": "K_F4",
        "f5": "K_F5",
        "f6": "K_F6",
        "f7": "K_F7",
        "f8": "K_F8",
        "f9": "K_F9",
        "f10": "K_F10",
        "f11": "K_F11",
        "f12": "K_F12",
    }

    def _renforge_act_key_attrs():
        """The physical keys renforge_act can press: name to pygame key attribute.

        Semantic keymap names are the wrong events here: "left" would move
        focus, and "space" would dismiss.
        """
        attrs = {
            "up": "K_UP",
            "down": "K_DOWN",
            "left": "K_LEFT",
            "right": "K_RIGHT",
            "escape": "K_ESCAPE",
            "esc": "K_ESCAPE",
            "return": "K_RETURN",
            "enter": "K_RETURN",
            "space": "K_SPACE",
            "tab": "K_TAB",
        }
        for letter in _RENFORGE_ACT_KEY_LETTERS:
            attrs[letter] = "K_" + letter
        return attrs

    _RENFORGE_ACT_KEY_LETTERS = "abcdefghijklmnopqrstuvwxyz"
    _RENFORGE_ACT_KEY_ATTRS = _renforge_act_key_attrs()

    def _renforge_act_key_list():
        """The act keys an error lists, built from the key table so they never drift.

        Letters collapse to "a-z"; an alias of a listed key ("esc", "enter")
        is left out.
        """
        names = ["a-z"]
        listed = set()
        for name, attr in _RENFORGE_ACT_KEY_ATTRS.items():
            if (len(name) == 1 and name in _RENFORGE_ACT_KEY_LETTERS) or attr in listed:
                continue
            listed.add(attr)
            names.append(name)
        return ", ".join(names)

    _RENFORGE_ACT_KEY_LIST = _renforge_act_key_list()

    def _renforge_focused_input():
        """Return the focused Ren'Py Input, or an explicit diagnostic."""
        display = getattr(renpy, "display", None)
        focus = getattr(display, "focus", None)
        get_focused = getattr(focus, "get_focused", None)
        if not callable(get_focused):
            return None, "cannot verify focused Ren'Py Input (focus API unavailable)"
        try:
            widget = get_focused()
        except Exception as exc:
            return None, "cannot verify focused Ren'Py Input: %s" % exc

        behavior = getattr(display, "behavior", None)
        input_type = getattr(behavior, "Input", None)

        def _is_input(candidate):
            if candidate is None:
                return False
            if callable(input_type):
                try:
                    if isinstance(candidate, input_type):
                        return True
                except TypeError:
                    pass
            return getattr(getattr(candidate, "__class__", None), "__name__", "") == "Input"

        # Ren'Py can have an active Input screen without assigning keyboard
        # focus yet (notably after a warp under Xvfb). Select the visible Input
        # through the engine focus API before posting TEXTINPUT events.
        if widget is None:
            change_focus = getattr(focus, "change_focus", None)
            for candidate in list(getattr(focus, "focus_list", None) or []):
                candidate_widget = getattr(candidate, "widget", None)
                if not _is_input(candidate_widget) or not callable(change_focus):
                    continue
                try:
                    change_focus(candidate)
                    widget = get_focused()
                except Exception:
                    widget = None
                if _is_input(widget):
                    break

        if widget is None:
            get_screen = getattr(renpy, "get_screen", None)
            force_focus = getattr(focus, "force_focus", None)
            if callable(get_screen) and callable(force_focus):
                try:
                    input_screen = get_screen("input")
                    input_widget = getattr(input_screen, "widgets", {}).get("input")
                    if _is_input(input_widget):
                        force_focus(input_widget)
                        widget = get_focused()
                except Exception:
                    widget = None

        if widget is None:
            return None, "no focused Ren'Py Input; text was not sent"
        if _is_input(widget):
            return widget, None
        return None, "no focused Ren'Py Input; focused widget is %s" % (
            getattr(getattr(widget, "__class__", None), "__name__", "unknown"),
        )

    def _renforge_input_char_allowed(widget, character):
        """Whether the Input's ``allow`` and ``exclude`` (strings or regexes) let ``character`` in."""
        allow = getattr(widget, "allow", None)
        exclude = getattr(widget, "exclude", None)
        if allow:
            search = getattr(allow, "search", None)
            if callable(search):
                if search(character) is None:
                    return False
            elif character not in allow:
                return False
        if exclude:
            search = getattr(exclude, "search", None)
            if callable(search):
                if search(character) is not None:
                    return False
            elif character in exclude:
                return False
        return True

    def _renforge_input_filtered(widget, text):
        """``text`` as the Input would keep it when typed: allow, exclude, length."""
        # Input.event applies the limit with `if self.length:`, so 0 and None
        # both mean no limit.
        length = getattr(widget, "length", None)
        if isinstance(length, bool) or not isinstance(length, builtins.int) or length <= 0:
            length = None
        accepted = ""
        for character in text:
            if not _renforge_input_char_allowed(widget, character):
                continue
            accepted += character
            if length is not None and len(accepted) >= length:
                break
        return accepted

    def _renforge_replace_input_text(widget, text):
        """Put `text` in the field, dropping whatever was already there.

        Returns the stored string, False when the field rejects it (a field
        the game made not editable rejects any text), or None when this
        widget has no Ren'Py input value to replace. An error from the game's
        own callback (the InputValue's ``set_text``, which ``update_text``
        runs) propagates, so the reply names it.
        """
        # update_text(..., True) would make an inactive field editable.
        if not getattr(widget, "editable", True):
            return False
        filtered = _renforge_input_filtered(widget, text)
        if text and not filtered:
            return False
        update = getattr(widget, "update_text", None)
        if callable(update):
            previous_content = getattr(widget, "content", None)
            previous_caret = getattr(widget, "caret_pos", None)
            try:
                widget.caret_pos = len(filtered)
            except Exception:
                pass
            try:
                try:
                    update(filtered, True, True)
                except TypeError as exc:
                    # Retry without check_size only when the call itself was
                    # refused: that TypeError has no frame inside update_text.
                    # Ren'Py's Input takes check_size on every supported 8.x.
                    traceback = exc.__traceback__
                    if traceback is None or traceback.tb_next is not None:
                        raise
                    update(filtered, True)
            except Exception:
                # update_text shows and stores the new content before it runs
                # the game's setter, and skips the setter when content is
                # unchanged; put the old text back so a retry runs the setter
                # again. Content and caret go back first, so redrawing the old
                # text is no change and runs no setter.
                try:
                    widget.content = previous_content
                    widget.caret_pos = previous_caret
                except Exception:
                    pass
                else:
                    if isinstance(previous_content, builtins.str):
                        try:
                            update(previous_content, True)
                        except Exception:
                            pass
                raise
            current = getattr(widget, "content", None)
            if current != filtered:
                return False
            return filtered
        value = getattr(widget, "value", None)
        set_text = getattr(value, "set_text", None) if value is not None else None
        if not callable(set_text):
            return None
        set_text(filtered)
        try:
            widget.content = filtered
        except Exception:
            pass
        try:
            widget.caret_pos = len(filtered)
        except Exception:
            pass
        return filtered

    def _renforge_post_key(keycode, hold=None, text=""):
        """Post a physical key: down and up, or only down (``hold`` True) or up (False).

        Returns the phases posted, as "keydown"/"keyup".
        """
        # A keyboard's key-down carries the character it types, and Ren'Py
        # matches a bare `key "d"` binding on that character.
        phases = (pygame.KEYDOWN, pygame.KEYUP) if hold is None else ((pygame.KEYDOWN,) if hold else (pygame.KEYUP,))
        for phase in phases:
            pygame.event.post(pygame.event.Event(phase, {
                "key": keycode, "mod": getattr(pygame, "KMOD_NONE", 0),
                "unicode": text if phase == pygame.KEYDOWN else "", "repeat": 0,
            }))
        return ["keydown" if phase == pygame.KEYDOWN else "keyup" for phase in phases]


    def _renforge_type_input(widget, text, submit):
        """Type ``text`` into an input: replace its contents (filtered) or post the characters, then submit."""
        replaced = _renforge_replace_input_text(widget, text)
        if replaced is False:
            return {"ok": False, "error": "text_rejected"}
        if replaced is None:
            for character in text:
                pygame.event.post(pygame.event.Event(pygame.TEXTINPUT, {"text": character}))
            stored = text
        else:
            stored = replaced
        if submit:
            renpy.exports.queue_event("input_enter")
        result = {"ok": True, "characters": len(stored), "submitted": submit}
        if replaced is not None:
            result["replaced"] = True
        return result


    def _renforge_h_send_input(payload):
        """Send exactly one text, named key, scroll, or drag input to the running game."""
        payload = payload or {}
        supplied = [
            name
            for name in ("text", "key", "scroll", "drag")
            if name in payload and payload.get(name) is not None
        ]
        if len(supplied) != 1:
            return {
                "ok": False,
                "error": "exactly one of text, key, or scroll is required",
            }

        submit = payload.get("submit", False)
        if not isinstance(submit, bool):
            return {"ok": False, "error": "submit must be a boolean"}
        if supplied[0] != "text" and submit:
            return {"ok": False, "error": "submit is only valid with text input"}

        if supplied[0] == "text":
            text = payload.get("text")
            if not isinstance(text, str):
                return {"ok": False, "error": "text must be a string"}
            if pygame is None:
                return {"ok": False, "error": "pygame_sdl2 event API is unavailable"}
            focused, focus_error = _renforge_focused_input()
            if focus_error is not None:
                return {"ok": False, "error": focus_error}
            result = _renforge_type_input(focused, text, submit)
            result["mode"] = "text"
            return result

        if supplied[0] == "key":
            key = payload.get("key")
            if not isinstance(key, str) or not key.strip():
                return {"ok": False, "error": "key must be a non-empty string"}
            key = key.strip().casefold()
            semantic = _RENFORGE_INPUT_KEYMAP.get(key)
            if semantic is not None:
                renpy.exports.queue_event(list(semantic))
                return {"ok": True, "mode": "key", "key": key, "event": semantic[0]}

            attr_name = _RENFORGE_DIRECT_KEY_ATTRS.get(key)
            keycode = (
                getattr(pygame, attr_name, None)
                if pygame is not None and attr_name is not None
                else None
            )
            if keycode is None:
                supported = sorted(set(_RENFORGE_INPUT_KEYMAP) | set(_RENFORGE_DIRECT_KEY_ATTRS))
                return {
                    "ok": False,
                    "error": "unknown key %r; supported keys: %s" % (key, ", ".join(supported)),
                }
            if pygame is None:
                return {"ok": False, "error": "pygame_sdl2 event API is unavailable"}
            _renforge_post_key(keycode)
            return {"ok": True, "mode": "key", "key": key, "keycode": keycode}


        if supplied[0] == "drag":
            drag = payload.get("drag")
            if not isinstance(drag, builtins.dict):
                return {"ok": False, "error": "drag must be an object with points and button"}
            raw_points = drag.get("points")
            if not isinstance(raw_points, builtins.list) or not raw_points:
                return {"ok": False, "error": "drag points must be a non-empty list"}
            coordinate_space = str(drag.get("coordinate_space", "logical") or "logical").casefold()
            if coordinate_space not in ("logical", "screenshot"):
                return {"ok": False, "error": "coordinate_space must be logical or screenshot"}
            button = drag.get("button", 1)
            if isinstance(button, bool) or not isinstance(button, builtins.int):
                return {"ok": False, "error": "drag button must be an integer"}
            frame_data = None
            if coordinate_space == "screenshot":
                frame_data = renpy.screenshot_to_bytes(None)
            logical_points = []
            for raw_point in raw_points:
                if not isinstance(raw_point, builtins.list) or len(raw_point) != 2:
                    return {"ok": False, "error": "drag points must be coordinate pairs"}
                raw_x, raw_y = raw_point
                if (
                    isinstance(raw_x, bool)
                    or not isinstance(raw_x, (builtins.int, builtins.float))
                    or isinstance(raw_y, bool)
                    or not isinstance(raw_y, (builtins.int, builtins.float))
                ):
                    return {"ok": False, "error": "drag points must be numeric"}
                try:
                    exact_x, exact_y = float(raw_x), float(raw_y)
                    point_x, point_y = int(round(exact_x)), int(round(exact_y))
                except (TypeError, ValueError, OverflowError):
                    return {"ok": False, "error": "drag points must be numeric"}
                if point_x < 0 or point_y < 0:
                    return {"ok": False, "error": "drag coordinates must be non-negative"}
                # Screenshot bounds are checked on the exact point, before rounding.
                point_x, point_y, frame_data, coordinate_error = _renforge_to_logical_coordinates(
                    exact_x, exact_y, coordinate_space, frame_data
                )
                if coordinate_error is not None:
                    return {"ok": False, "error": coordinate_error}
                logical_points.append([int(round(point_x)), int(round(point_y))])
            if pygame is None:
                return {"ok": False, "error": "pygame_sdl2 event API is unavailable"}
            interface = getattr(getattr(renpy, "display", None), "interface", None)
            if interface is not None:
                try:
                    interface.mouse_focused = True
                except Exception:
                    pass
                try:
                    interface.ignore_touch = False
                except Exception:
                    pass
            event_factory = getattr(getattr(pygame, "event", None), "Event", None)
            post = getattr(getattr(pygame, "event", None), "post", None)
            down_type = getattr(pygame, "MOUSEBUTTONDOWN", None)
            motion_type = getattr(pygame, "MOUSEMOTION", None)
            up_type = getattr(pygame, "MOUSEBUTTONUP", None)
            if (
                not callable(event_factory)
                or not callable(post)
                or down_type is None
                or motion_type is None
                or up_type is None
            ):
                return {"ok": False, "error": "pygame_sdl2 event API is unavailable"}

            def make_event(event_type, attrs):
                try:
                    return event_factory(event_type, **attrs)
                except TypeError:
                    return event_factory(event_type, attrs)

            first_x, first_y = logical_points[0]
            button_payload = {
                "button": button,
                "pos": (first_x, first_y),
                "x": first_x,
                "y": first_y,
                "touch": False,
                "test": True,
                "mod": 0,
            }
            post(make_event(down_type, button_payload))
            previous_x, previous_y = first_x, first_y
            held_buttons = tuple(int(button == candidate) for candidate in (1, 2, 3))
            for point_x, point_y in logical_points[1:]:
                post(
                    make_event(
                        motion_type,
                        {
                            "pos": (point_x, point_y),
                            "rel": (point_x - previous_x, point_y - previous_y),
                            "buttons": held_buttons,
                        },
                    )
                )
                previous_x, previous_y = point_x, point_y
            last_x, last_y = logical_points[-1]
            button_payload = {
                "button": button,
                "pos": (last_x, last_y),
                "x": last_x,
                "y": last_y,
                "touch": False,
                "test": True,
                "mod": 0,
            }
            post(make_event(up_type, button_payload))
            return {
                "ok": True,
                "mode": "drag",
                "points": logical_points,
                "button": button,
            }

        scroll = payload.get("scroll")
        if not isinstance(scroll, builtins.dict):
            return {"ok": False, "error": "scroll must be an object with x, y, and direction"}
        try:
            raw_x, raw_y = scroll.get("x"), scroll.get("y")
            if isinstance(raw_x, bool) or isinstance(raw_y, bool):
                raise ValueError
            exact_x, exact_y = float(raw_x), float(raw_y)
            x, y = int(round(exact_x)), int(round(exact_y))
        except (TypeError, ValueError, OverflowError):
            return {"ok": False, "error": "scroll requires numeric x and y"}
        if x < 0 or y < 0:
            return {"ok": False, "error": "scroll coordinates must be non-negative"}

        direction = scroll.get("direction")
        if direction is not None:
            direction = str(direction).casefold()
            direction = {"wheelup": "up", "wheeldown": "down"}.get(direction, direction)
            if direction not in ("up", "down"):
                return {"ok": False, "error": "scroll direction must be up or down"}

        amount = scroll.get("amount", scroll.get("delta", 1))
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            return {"ok": False, "error": "scroll amount must be a non-zero integer"}
        if isinstance(amount, float) and not amount.is_integer():
            return {"ok": False, "error": "scroll amount must be a non-zero integer"}
        amount = int(amount)
        if amount == 0:
            return {"ok": False, "error": "scroll amount must be a non-zero integer"}
        if direction is None:
            direction = "up" if amount < 0 else "down"
        amount = abs(amount)

        coordinate_space = str(scroll.get("coordinate_space", "logical") or "logical").casefold()
        if coordinate_space not in ("logical", "screenshot"):
            return {"ok": False, "error": "coordinate_space must be logical or screenshot"}
        frame_data = None
        if coordinate_space == "screenshot":
            frame_data = renpy.screenshot_to_bytes(None)
        # Screenshot bounds are checked on the exact point, before rounding.
        x, y, frame_data, coordinate_error = _renforge_to_logical_coordinates(
            exact_x, exact_y, coordinate_space, frame_data
        )
        if coordinate_error is not None:
            return {"ok": False, "error": coordinate_error}
        x, y = int(round(x)), int(round(y))
        if pygame is None:
            return {"ok": False, "error": "pygame_sdl2 event API is unavailable"}
        interface = getattr(getattr(renpy, "display", None), "interface", None)
        if interface is not None:
            try:
                interface.mouse_focused = True
            except Exception:
                pass
            try:
                interface.ignore_touch = False
            except Exception:
                pass
        button = 4 if direction == "up" else 5
        for _ in range(amount):
            event = pygame.event.Event(
                pygame.MOUSEBUTTONDOWN,
                {"button": button, "pos": (x, y), "x": x, "y": y},
            )
            pygame.event.post(event)
        return {
            "ok": True,
            "mode": "scroll",
            "x": x,
            "y": y,
            "direction": direction,
            "amount": amount,
        }

    def _renforge_invoke(fn):
        # Schedule work for the interaction loop. Prefer invoke_in_main_thread
        # when already on the main thread would re-enter drain; callers that
        # already run inside renforge_drain_bridge should call fn() directly
        # unless the work must raise engine control-flow exceptions (load/quit).
        invoke = getattr(renpy, "invoke_in_main_thread", None)
        if callable(invoke):
            invoke(fn)
        else:
            fn()

    def _renforge_run_action(action):
        run = getattr(renpy, "run", None)
        if not callable(run):
            run = getattr(getattr(renpy, "exports", None), "run", None)
        if not callable(run):
            raise RuntimeError("renpy.run is unavailable")
        return run(action)

    def _renforge_history_index():
        """Best-effort length of the rollback log."""
        game = getattr(renpy, "game", None)
        log = getattr(game, "log", None)
        entries = getattr(log, "log", None)
        if entries is None:
            return None
        try:
            return len(entries)
        except Exception:
            return None

    def _renforge_newest_quick_slot():
        newest = getattr(renpy, "newest_slot", None)
        if callable(newest):
            try:
                slot = newest("quick")
                if slot:
                    return str(slot)
            except Exception:
                pass
        # Fallbacks used across Ren'Py versions / templates.
        for candidate in ("quick-1", "quick-2", "quick-3", "_reload-1"):
            can_load = getattr(renpy, "can_load", None)
            if callable(can_load):
                try:
                    if can_load(candidate):
                        return candidate
                except Exception:
                    continue
        return "quick-1"

    def _renforge_emit_business(event_name, **data):
        bridge = _renforge_runtime.bridge
        if bridge is None:
            return None
        payload = {"event": event_name}
        payload.update(data)
        # type matches the business event name for easy filtering; event is kept
        # for doc-compatible clients that look for the nested field.
        return bridge.push_event(event_name, payload)

    def _renforge_correlation_from_payload(payload):
        payload = payload or {}
        for key in ("interaction_id", "correlation_id"):
            value = payload.get(key)
            if value is None or value == "":
                continue
            try:
                return str(value)
            except Exception:
                continue
        return None

    def _renforge_h_control(payload):
        payload = payload or {}
        action = str(payload.get("action", ""))
        # Names that exist on config.keymap / the default Keymap underlay.
        # Note: there is no "toggle_auto" or "quick_save"/"quick_load" keymap
        # entry — those used to return ok while doing nothing.
        key_events = {
            "advance": "dismiss",
            "rollback": "rollback",
            "toggle_skip": "toggle_skip",
            "toggle_auto": "toggle_afm",
            "toggle_afm": "toggle_afm",
            "game_menu": "game_menu",
            "hide_windows": "hide_windows",
        }
        if action in key_events:
            event_name = key_events[action]
            bridge = _renforge_runtime.bridge
            before_history = _renforge_history_index()
            before_skip = getattr(renpy.config, "skipping", None)
            before_afm = None
            try:
                prefs = getattr(renpy.store, "_preferences", None)
                before_afm = bool(getattr(prefs, "afm_enable", False)) if prefs is not None else None
            except Exception:
                before_afm = None
            renpy.exports.queue_event(event_name)
            result = {"ok": True, "action": action, "event": event_name}
            if action == "rollback":
                after_history = before_history
                if before_history is not None:
                    after_history = max(0, before_history - 1)
                business = _renforge_emit_business(
                    "rollback.completed",
                    from_history_index=before_history,
                    to_history_index=after_history,
                )
                if business is not None:
                    result["effect"] = {
                        "event": "rollback.completed",
                        "from_history_index": before_history,
                        "to_history_index": after_history,
                    }
            elif action == "toggle_skip":
                if bridge is not None:
                    # Hint for the watcher: next skip transition was agent-driven.
                    bridge._skip_reason_hint = "user_click"
                business = _renforge_emit_business(
                    "skip.changed",
                    previous=before_skip,
                    requested=True,
                )
                if business is not None:
                    result["effect"] = {"event": "skip.changed", "previous": before_skip}
            elif action in ("toggle_auto", "toggle_afm"):
                business = _renforge_emit_business(
                    "auto.changed",
                    previous=before_afm,
                    requested=True,
                )
                if business is not None:
                    result["effect"] = {"event": "auto.changed", "previous": before_afm}
            return result
        if action == "quick_save":
            quick_save = getattr(renpy.store, "QuickSave", None)
            if not callable(quick_save):
                _renforge_emit_business("quick_save.failed", reason="unavailable")
                return {"ok": False, "error": "QuickSave is unavailable", "action": action}
            try:
                _renforge_run_action(quick_save())
            except Exception as exc:
                _renforge_emit_business("quick_save.failed", reason=str(exc))
                return {"ok": False, "error": "quick_save failed: %s" % exc, "action": action}
            slot = _renforge_newest_quick_slot()
            path = None
            try:
                savedir = getattr(renpy.config, "savedir", None)
                if savedir and slot:
                    path = os.path.join(str(savedir), "%s.save" % slot)
            except Exception:
                path = None
            business = _renforge_emit_business(
                "quick_save.completed",
                slot=slot,
                path=path,
            )
            result = {"ok": True, "action": action, "slot": slot}
            if path:
                result["path"] = path
            if business is not None:
                result["effect"] = {
                    "event": "quick_save.completed",
                    "slot": slot,
                    "path": path,
                }
            return result
        if action == "quick_load":
            quick_load = getattr(renpy.store, "QuickLoad", None)
            if not callable(quick_load):
                _renforge_emit_business("quick_load.failed", reason="unavailable")
                return {"ok": False, "error": "QuickLoad is unavailable", "action": action}
            # Load raises FullRestartException; schedule it so the interaction
            # loop can propagate engine control-flow instead of catching it here.
            load_action = quick_load(confirm=False)
            slot = _renforge_newest_quick_slot()
            bridge = _renforge_runtime.bridge
            restored_label = bridge.current_label if bridge is not None else None
            restored_dialogue = bridge.last_say if bridge is not None else None

            def _do_quick_load():
                _renforge_run_action(load_action)

            def _quick_load_result():
                business = _renforge_emit_business(
                    "quick_load.completed",
                    slot=slot,
                    restored_label=restored_label,
                    restored_dialogue=restored_dialogue,
                )
                result = {
                    "ok": True,
                    "action": action,
                    "slot": slot,
                    "restored_label": restored_label,
                }
                if business is not None:
                    result["effect"] = {
                        "event": "quick_load.completed",
                        "slot": slot,
                        "restored_label": restored_label,
                    }
                return result

            try:
                _renforge_invoke(_do_quick_load)
            except BaseException as exc:
                # On 8.0/8.1 the restart unwinds this request before invoke
                # returns. Reply and emit the correlated event before re-raising.
                if _renforge_is_script_control_flow(exc):
                    restart = _quick_load_result()
                    restart["restarting"] = True
                    setattr(exc, "renforge_result", restart)
                raise
            return _quick_load_result()
        if action == "reload_script":
            _renforge_progress_finish("cancelled")
            _renforge_invoke(renpy.reload_script)
            return {"ok": True, "action": action}
        if action == "restart_interaction":
            _renforge_invoke(renpy.restart_interaction)
            return {"ok": True, "action": action}
        if action == "quit":
            _renforge_progress_finish("cancelled")
            _renforge_invoke(renpy.quit)
            return {"ok": True, "action": action}
        return {"ok": False, "error": "unknown control action: %s" % action}

    def _renforge_slot_name_error(slot):
        """Why ``slot`` cannot name a save slot, as a reply, or None.

        Ren'Py builds a save file's path as ``os.path.join(savedir, slot +
        suffix)``, so a slot that is a path (absolute, with a drive, with
        either separator or NUL, or ``.``/``..``) would read or write outside
        the save folder, the player's own saves included. The host refuses
        these first (``save_isolation.slot_name_error``, the same rule); this
        is the second line for a caller that reaches the bridge directly. A
        colon is refused too: on Windows ``page:name`` is stream syntax,
        writing a stream of the file ``page`` rather than a save file.
        """
        # Every Windows drive ("C:", a UNC share) has a colon or a separator.
        if any(char in slot for char in ("/", "\\", "\x00", ":")) or slot.strip() in (".", ".."):
            return {"ok": False, "code": "SAVE_SLOT_INVALID",
                "error": "slot must be a save slot name such as 1-1 or quick-1, not a path"}
        return None

    def _renforge_h_save_slot(payload):
        payload = payload or {}
        slot = payload.get("slot")
        extra_info = payload.get("extra_info", "")
        if not isinstance(slot, str) or not slot.strip():
            return {"ok": False, "error": "save slot is required"}
        slot_error = _renforge_slot_name_error(slot)
        if slot_error is not None:
            return slot_error
        if extra_info is None:
            extra_info = ""
        if not isinstance(extra_info, str):
            return {"ok": False, "error": "extra_info must be a string"}

        can_save = getattr(renpy, "can_save", None)
        if callable(can_save):
            try:
                allowed = bool(can_save())
            except Exception as exc:
                return {
                    "ok": False,
                    "error": "cannot determine whether saving is available: %s" % exc,
                }
        else:
            config = getattr(renpy, "config", None)
            store = getattr(renpy, "store", None)
            allowed = bool(config and getattr(config, "save", True))
            allowed = allowed and not bool(store and getattr(store, "main_menu", False))
            allowed = allowed and not bool(store and getattr(store, "_in_replay", False))

        if not allowed:
            return {"ok": False, "error": "saving is unavailable in the current game state"}

        try:
            renpy.save(slot, extra_info=extra_info)
        except Exception as exc:
            _renforge_emit_business("save.failed", slot=slot, reason=str(exc))
            return {"ok": False, "error": "save failed: %s" % exc}

        _renforge_emit_business("save.completed", slot=slot, extra_info=extra_info)
        result = {"ok": True, "slot": slot, "extra_info": extra_info}
        savedir = getattr(getattr(renpy, "config", None), "savedir", None)
        if savedir:
            result["savedir"] = str(savedir)
        return result

    def _renforge_h_load_slot(payload):
        """Load a save slot; before Ren'Py 8.2 the reply says the engine is restarting into it."""
        payload = payload or {}
        slot = payload.get("slot")
        if not isinstance(slot, str) or not slot.strip():
            return {"ok": False, "error": "save slot is required"}
        slot_error = _renforge_slot_name_error(slot)
        if slot_error is not None:
            return slot_error

        rescan_error = _renforge_rescan_saves()
        can_load = getattr(renpy, "can_load", None)
        if callable(can_load):
            try:
                exists = bool(can_load(slot))
            except Exception as exc:
                return {"ok": False, "error": "cannot inspect save slot: %s" % exc}
        else:
            list_slots = getattr(renpy, "list_slots", None)
            if not callable(list_slots):
                return {"ok": False, "error": "save slot lookup is unavailable"}
            try:
                exists = slot in list_slots()
            except Exception as exc:
                return {"ok": False, "error": "cannot inspect save slot: %s" % exc}

        if not exists:
            result = {"ok": False, "error": "save slot not found: %s" % slot}
            if rescan_error is not None:
                # The slot list may be stale, so say why it could be missing.
                result["error"] += " (save rescan failed: %s)" % rescan_error
                result["rescan_error"] = rescan_error
            return result

        load = getattr(renpy, "load", None)
        if not callable(load):
            return {"ok": False, "error": "save loading is unavailable"}

        # From 8.2 invoke_in_main_thread queues the load and returns, so this
        # handler reports it below. Only an inline load (no queue, before 8.2)
        # ends this request with the engine's restart and must report it here.
        inline = not callable(getattr(renpy, "invoke_in_main_thread", None))

        def _do_load():
            try:
                load(slot)
            except Exception as exc:
                if inline and _renforge_is_script_control_flow(exc):
                    # The engine restarts into the loaded game after the reply.
                    _renforge_emit_business("load.completed", slot=slot, restored_label=None)
                    restart = {"ok": True, "slot": slot, "restored_label": None, "restarting": True}
                    if rescan_error is not None:
                        restart["rescan_error"] = rescan_error
                    setattr(exc, "renforge_result", restart)
                raise

        _renforge_invoke(_do_load)
        bridge = _renforge_runtime.bridge
        restored_label = bridge.current_label if bridge is not None else None
        _renforge_emit_business(
            "load.completed",
            slot=slot,
            restored_label=restored_label,
        )
        result = {"ok": True, "slot": slot, "restored_label": restored_label}
        if rescan_error is not None:
            result["rescan_error"] = rescan_error
        return result

    def _renforge_rescan_saves():
        """See save files copied in since Ren'Py's own scan, which runs every few seconds.

        Best effort: a failure leaves Ren'Py's previous slot list in place, so
        it is returned (as text) for the caller to report, never raised.
        """
        location = getattr(getattr(renpy, "loadsave", None), "location", None)
        scan = getattr(location, "scan", None)
        if not callable(scan):
            return None
        try:
            scan()
        except Exception as exc:
            return "%s: %s" % (type(exc).__name__, exc)
        return None

    def _renforge_h_list_slots(payload):
        payload = payload or {}
        regexp = payload.get("regexp")
        if regexp is not None and not isinstance(regexp, str):
            return {"ok": False, "error": "regexp must be a string"}

        list_slots = getattr(renpy, "list_slots", None)
        if not callable(list_slots):
            return {"ok": False, "error": "save slot listing is unavailable"}
        rescan_error = _renforge_rescan_saves()
        try:
            slot_names = list_slots(regexp=regexp)
        except Exception as exc:
            return {"ok": False, "error": "could not list save slots: %s" % exc}

        slot_json = getattr(renpy, "slot_json", None)
        slot_mtime = getattr(renpy, "slot_mtime", None)
        slots = []
        for name in slot_names:
            try:
                metadata = slot_json(name) if callable(slot_json) else None
            except Exception:
                metadata = None
            extra_info = ""
            if isinstance(metadata, builtins.dict):
                extra_info = metadata.get("_save_name", "")
            try:
                mtime = slot_mtime(name) if callable(slot_mtime) else None
            except Exception:
                mtime = None
            slots.append(
                {
                    "name": str(name),
                    "extra_info": _renforge_jsonable(extra_info),
                    "mtime": _renforge_jsonable(mtime),
                }
            )

        result = {"ok": True, "slots": slots}
        if rescan_error is not None:
            result["rescan_error"] = rescan_error
        return result

    def _renforge_h_poll_events(payload):
        payload = payload or {}
        since = int(payload.get("since", 0) or 0)
        bridge = _renforge_runtime.bridge
        if bridge is None:
            return {"events": [], "cursor": 0}
        events = [e for e in list(bridge.events) if e["seq"] > since]
        cursor = bridge.event_seq
        # The buffer is bounded: say so when events after ``since`` already left it.
        oldest = bridge.events[0]["seq"] if bridge.events else cursor + 1
        return {"events": events, "cursor": cursor, "oldest_cursor": oldest,
                "truncated": since < oldest - 1}

    def _renforge_screen_name(focus):
        scr = getattr(focus, "screen", None)
        name = getattr(scr, "screen_name", None)
        if name is None:
            name = getattr(focus, "screen_name", None)
        if not name:
            return None
        try:
            return name[0] if isinstance(name, (list, tuple)) else str(name)
        except Exception:
            return None

    def _renforge_transform_hides(node):
        """A transform that currently draws nothing (alpha or zoom at 0)."""
        if not isinstance(node, getattr(getattr(renpy.display, "transform", None), "Transform", ())):
            return False
        for name in ("alpha", "zoom", "xzoom", "yzoom"):
            try:
                value = getattr(node, name)
            except Exception:
                continue
            if isinstance(value, (builtins.int, builtins.float)) and not isinstance(value, bool) and value == 0:
                return True
        return False


    def _renforge_child_text(widget):
        """Visible label: the Text displayables inside a control, in order."""
        parts = []
        stack = [widget]
        seen = set()
        while stack and len(seen) < 64:
            node = stack.pop()
            if node is None or id(node) in seen:
                continue
            seen.add(id(node))
            # Like Ren'Py's self-voicing, nested controls keep their own text.
            if node is not widget and getattr(node, "focusable", None):
                continue
            # Text the game keeps hidden (a hover card at alpha 0) is not
            # part of the label.
            if _renforge_transform_hides(node):
                continue
            if node.__class__.__name__ == "Text":
                text = _renforge_control_text_string(node)
                if text:
                    parts.append(text)
                continue
            visit = getattr(node, "visit", None)
            try:
                children = visit() if callable(visit) else ()
            except Exception:
                children = ()
            stack.extend(reversed([child for child in children or () if child is not None]))
        return " ".join(parts)

    def _renforge_tts_marks_selected(widget):
        """Whether ``Button._tts_all`` added " selected" to this widget's label.

        Ren'Py 8.5+ adds it when the style prefix is ``selected_``; older
        engines when ``is_selected()``. From 8.2 only when the alt is the
        default hover alt. Any other " selected" belongs to the alt text.
        """
        style = getattr(widget, "style", None)
        hover_alt = getattr(style, "_hover_alt", None)
        if callable(hover_alt):
            try:
                if getattr(style, "alt", None) != hover_alt():
                    return False
            except Exception:
                pass
        prefix = getattr(style, "prefix", None)
        if isinstance(prefix, builtins.str):
            return prefix.startswith("selected_")
        is_selected = getattr(widget, "is_selected", None)
        if callable(is_selected):
            try:
                return bool(is_selected())
            except Exception:
                return False
        return False

    def _renforge_focus_text(widget):
        """Best-effort label for a Ren'Py focus widget.

        Prefer the control's own Text children. Self-voicing text
        (``_tts_all``) appends state words such as "selected" and "bar", so it
        is only the fallback, with those words removed. Ren'Py 8.5 requires
        ``_tts_all(raw)``; older engines take no argument.
        """
        if widget is None:
            return ""
        if widget.__class__.__name__ != "Text":
            text = _renforge_child_text(widget)
            if text:
                return text
        text = None
        for method_name in ("_tts_all", "get_text"):
            method = getattr(widget, method_name, None)
            if not callable(method):
                continue
            try:
                if method_name == "_tts_all":
                    try:
                        text = method(False)
                    except TypeError:
                        text = method()
                else:
                    text = method()
            except Exception:
                continue
            if text:
                break
        if isinstance(text, builtins.str):
            translate = getattr(getattr(renpy, "minstore", None), "__", None)

            def suffixes(word):
                words = {word}
                try:
                    words.add(str(translate(word)) if callable(translate) else word)
                except Exception:
                    pass
                return words

            if widget.__class__.__name__ == "Bar":
                for word in suffixes("bar"):
                    if word and text.endswith(word):
                        text = text[:-len(word)]
                        break
            elif _renforge_tts_marks_selected(widget):
                for word in suffixes("selected"):
                    if word and text.endswith(" " + word):
                        text = text[:-len(word) - 1]
                        break
        if text is None:
            for attr_name in ("text", "label", "caption", "value"):
                value = getattr(widget, attr_name, None)
                if value is not None and not callable(value):
                    text = value
                    if text:
                        break
        if isinstance(text, (list, tuple)):
            text = " ".join(str(part) for part in text if part is not None)
        if text is None:
            return ""
        try:
            return str(text).strip()
        except Exception:
            return ""

    def _renforge_focus_type(focus, widget):
        # Some Ren'Py displayables expose a semantic type; otherwise use the
        # displayable class name and normalize common controls to useful roles.
        raw = None
        # Prefer the concrete displayable. Ren'Py's Focus wrapper may expose a
        # generic ``kind='focus'`` marker which is less useful than the button
        # or input class that actually receives the click.
        for owner in (widget, focus):
            if owner is None:
                continue
            for attr_name in ("role", "kind", "widget_type", "displayable_type", "type"):
                value = getattr(owner, attr_name, None)
                if value is not None and not callable(value):
                    if str(value).casefold() in ("", "focus", "default"):
                        continue
                    raw = value
                    break
            if raw is not None:
                break
        if raw is None:
            raw = getattr(getattr(widget, "__class__", None), "__name__", "focus")
        try:
            name = str(raw)
        except Exception:
            name = "focus"
        lowered = name.casefold()
        for marker, role in (
            ("button", "button"),
            ("input", "input"),
            ("bar", "bar"),
            ("viewport", "viewport"),
            ("image", "image"),
            ("text", "text"),
        ):
            if marker in lowered:
                return role
        return name or "focus"

    def _renforge_focus_enabled(focus, widget):
        for owner in (focus, widget):
            if owner is None:
                continue
            for attr_name in ("enabled", "sensitive", "is_sensitive"):
                value = getattr(owner, attr_name, None)
                if value is None:
                    continue
                try:
                    value = value() if callable(value) else value
                except Exception:
                    continue
                return bool(value)
        return True

    def _renforge_explicit_focus_id(focus, widget):
        for owner in (focus, widget):
            if owner is None:
                continue
            for attr_name in ("mcp_id", "id", "widget_id", "focus_id", "name", "key"):
                value = getattr(owner, attr_name, None)
                if value is None or callable(value):
                    continue
                try:
                    value = str(value).strip()
                except Exception:
                    continue
                if value:
                    return value
        return None

    def _renforge_focus_action_name(focus, widget):
        """Action class name, as UI-element ids (``screen.Action``) use it."""
        for owner in (widget, focus):
            if owner is None:
                continue
            for attr_name in ("action", "clicked", "alternate", "hovered"):
                value = getattr(owner, attr_name, None)
                if value is None:
                    continue
                if isinstance(value, (builtins.list, tuple)) and len(value) == 1:
                    value = value[0]
                try:
                    name = getattr(value.__class__, "__name__", None)
                    if name and name not in ("list", "tuple", "object", "RevertableList"):
                        return str(name)
                    return str(value)
                except Exception:
                    continue
        return None

    def _renforge_ui_element_ids(pairs):
        """Give each control its UI-element id, keeping its canonical id in ``control_id``.

        list_ui_elements, click_element, hover_element, scene_tree, and
        hit_test name a control by an explicit id, else the screen's widget
        name, else screen.Action, else screen.text, else screen:role:text,
        with "#2", "#3" on repeats. The canonical screen/... id from
        ``assign_control_ids`` is kept in ``control_id``.
        """
        used = {}
        for ordinal, (focus, record) in enumerate(pairs):
            widget = getattr(focus, "widget", None)
            screen = record.get("screen")
            text = record.get("text")
            role = record.get("role") or record.get("type")
            element_id = _renforge_explicit_focus_id(focus, widget) or record.get("widget_id")
            if not element_id:
                action = _renforge_focus_action_name(focus, widget)
                if screen and action:
                    element_id = "%s.%s" % (screen, action)
                elif screen and text:
                    element_id = "%s.%s" % (screen, text)
                else:
                    element_id = "%s:%s:%s" % (screen or "screen", role, text or ordinal)
            element_id = _renforge_scene_string(element_id, _RENFORGE_SCENE_MAX_ID_CHARS)
            count = used.get(element_id, 0)
            used[element_id] = count + 1
            if count:
                element_id = "%s#%s" % (element_id, count + 1)
            record["control_id"] = record.get("id")
            record["id"] = element_id
        return pairs

    def _renforge_focus_zorder(focus, widget, ordinal):
        for owner in (widget, focus):
            if owner is None:
                continue
            for attr_name in ("zorder", "z", "layer_zorder"):
                value = getattr(owner, attr_name, None)
                if value is None or callable(value):
                    continue
                try:
                    return int(value)
                except (TypeError, ValueError, OverflowError):
                    continue
        # Focus list order is bottom→top in Ren'Py; higher index wins hits.
        return ordinal

    def _renforge_bounds_contain(bounds, x, y):
        try:
            left = int(bounds.get("x", 0))
            top = int(bounds.get("y", 0))
            width = int(bounds.get("width", 0))
            height = int(bounds.get("height", 0))
        except (TypeError, ValueError, OverflowError, AttributeError):
            return False
        return left <= x < left + width and top <= y < top + height

    def _renforge_engine_modal_blocked(owner, inventory, point=None):
        """Whether a modal screen hides ``owner``, by Ren'Py's own rule.

        ``Render.take_focuses`` walks renders in draw order; a modal render
        drops every focus collected before it (a ``"window"`` modal only those
        inside its rectangle). Apply that to where ``owner`` was drawn. A
        widget drawn in several places is hidden only if every copy is.
        With ``point`` (x, y), ask instead whether a later modal takes that
        point from ``owner``, judging only the copies drawn at that point.
        Returns None when there is no completed render to judge from, or no
        copy of ``owner`` was drawn at ``point``.
        """
        geometry = inventory["geometry"]
        if not geometry.get("available"):
            return None
        occurrences = geometry["occurrences"].get(id(owner)) or ()
        if point is not None:
            # A copy elsewhere, drawn after the modal, does not free this point.
            occurrences = [item for item in occurrences
                           if _renforge_bounds_contain(item.get("bounds") or {}, point[0], point[1])]
        if not occurrences:
            return None
        modals = geometry.get("modals") or ()

        def inside(inner, outer):
            return (inner is not None and outer is not None
                    and inner["x"] >= outer["x"] and inner["y"] >= outer["y"]
                    and inner["x"] + inner["width"] <= outer["x"] + outer["width"]
                    and inner["y"] + inner["height"] <= outer["y"] + outer["height"])

        def hidden(occurrence):
            path = tuple(occurrence.get("render_path") or ())
            for modal_path, kind, rect in modals:
                # Drawn before it, an ancestor of it, or inside it: no effect.
                if modal_path <= path or modal_path[:len(path)] == path:
                    continue
                if kind == "full":
                    return True
                if point is None and inside(occurrence.get("bounds"), rect):
                    return True
                if point is not None and rect is not None and (
                        rect["x"] <= point[0] < rect["x"] + rect["width"]
                        and rect["y"] <= point[1] < rect["y"] + rect["height"]):
                    return True
            return False

        return all(hidden(item) for item in occurrences)

    def _renforge_render_hit(x, y):
        """What a real click would focus at this point.

        Returns ``"unavailable"`` when the last screen render is missing,
        ``"none"`` when the point hits nothing, ``"modal"`` when a modal
        render grabs the point, or ``("displayable", widget)``.
        """
        render_mod = getattr(getattr(renpy, "display", None), "render", None)
        screen_render = getattr(render_mod, "screen_render", None)
        if screen_render is None:
            return "unavailable"
        method = getattr(screen_render, "focus_at_point", None)
        if not callable(method):
            return "unavailable"
        try:
            hit = method(int(x), int(y), None)
        except Exception as exc:
            if type(exc).__name__ == "IgnoreLayers":
                return "modal"
            return "unavailable"
        if hit is None:
            return "none"
        modal = getattr(render_mod, "Modal", None)
        if modal is not None and hit is modal:
            return "modal"
        if isinstance(hit, tuple) and hit:
            return ("displayable", hit[0])
        widget = getattr(hit, "widget", None)
        if widget is not None:
            return ("displayable", widget)
        return "none"

    # Where a click is tried on a control, in order: the center, then the
    # corners and edge midpoints, for a control partly behind another screen
    # or with a transparent middle. Probing stops at the first point that
    # reaches the control, so most controls cost one engine hit test.
    _RENFORGE_PROBE_POINTS = ((0.5, 0.5), (0.1, 0.1), (0.9, 0.1), (0.1, 0.9),
                              (0.9, 0.9), (0.5, 0.1), (0.5, 0.9), (0.1, 0.5), (0.9, 0.5))

    # Hit tests for one grid over the focus-masked buttons that no probe
    # reached (a full-screen button whose mask is one photo). It runs once per
    # completed render and is cached; on a 1920x1080 screen it tests a point about
    # every 55 px. One hit test costs about 50 microseconds.
    _RENFORGE_MASK_SCAN_POINTS = 700


    def _renforge_point_candidates(bounds):
        """The probe points inside ``bounds``, in ``_RENFORGE_PROBE_POINTS`` order."""
        if not bounds or bounds.get("width", 0) <= 0 or bounds.get("height", 0) <= 0:
            return []
        x, y, w, h = (bounds[key] for key in ("x", "y", "width", "height"))
        return [(int(x+min(w-1, w*px)), int(y+min(h-1, h*py))) for px, py in _RENFORGE_PROBE_POINTS]


    def _renforge_engine_focus_ids():
        """``id()`` of every widget in Ren'Py's own focus list."""
        focus_module = getattr(renpy.display, "focus", None)
        return {id(getattr(focus, "widget", None))
                for focus in getattr(focus_module, "focus_list", ()) or ()}


    def _renforge_has_focus_mask(widget):
        """Whether the widget's style sets a focus mask (only its opaque part is clickable)."""
        try:
            mask = getattr(getattr(widget, "style", None), "focus_mask", None)
        except Exception:
            return False
        return mask is not None and mask is not False


    def _renforge_scan_focus_masks(pending):
        """Find where focus-masked buttons can be clicked.

        A focus mask makes only the opaque part of a button clickable (a photo
        on a full-screen board), so the fixed probes can miss it. One grid of
        engine hit tests over their bounds finds each button's region.
        """
        # Scan once per completed render: listing again before Ren'Py draws
        # another frame reuses what the scan found. A mask can change shape
        # within one interaction, so a new frame scans again. The cache holds
        # the frame itself, so a later frame cannot reuse its id().
        bridge = _renforge_runtime.bridge
        generation = getattr(bridge, "observe_generation", None)
        frame = getattr(getattr(getattr(renpy, "display", None), "render", None), "screen_render", None)
        cache = getattr(_renforge_runtime, "mask_scan", None)
        if not cache or cache[0] != generation or cache[1] is not frame:
            cache = (generation, frame, {})
            _renforge_runtime.mask_scan = cache
        known = cache[2]
        fresh = []
        for widget, element in pending:
            key = (id(widget), tuple(element["bounds"][k] for k in ("x", "y", "width", "height")))
            if key in known:
                if known[key] is not None:
                    element.update(known[key])
                    element.pop("coverage_reason", None)
            else:
                fresh.append((widget, element, key))
        if not fresh:
            return
        pending = [(widget, element) for widget, element, _key in fresh]
        boxes = [element["bounds"] for _widget, element in pending]
        x0 = min(box["x"] for box in boxes)
        y0 = min(box["y"] for box in boxes)
        x1 = max(box["x"] + box["width"] for box in boxes)
        y1 = max(box["y"] + box["height"] for box in boxes)
        step = max(8, int(((x1 - x0) * (y1 - y0) / float(_RENFORGE_MASK_SCAN_POINTS)) ** 0.5) + 1)
        found = {id(widget): [] for widget, _element in pending}
        for y in range(y0 + step // 2, y1, step):
            for x in range(x0 + step // 2, x1, step):
                hit = _renforge_render_hit(x, y)
                if hit == "unavailable":
                    return
                if isinstance(hit, tuple) and id(hit[1]) in found:
                    found[id(hit[1])].append((x, y))
        for widget, element, key in fresh:
            points = found[id(widget)]
            known[key] = None
            if not points:
                continue
            cx = sum(x for x, _y in points) / float(len(points))
            cy = sum(y for _x, y in points) / float(len(points))
            px, py = min(points, key=lambda point: (point[0] - cx) ** 2 + (point[1] - cy) ** 2)
            # The region the mask leaves clickable, not the whole button. A
            # grid step out from the outermost hits encloses it.
            left = max(element["bounds"]["x"], min(x for x, _y in points) - step)
            top = max(element["bounds"]["y"], min(y for _x, y in points) - step)
            right = min(element["bounds"]["x"] + element["bounds"]["width"], max(x for x, _y in points) + step)
            bottom = min(element["bounds"]["y"] + element["bounds"]["height"], max(y for _x, y in points) + step)
            element["bounds"] = {"x": left, "y": top, "width": right - left, "height": bottom - top}
            element["click_point"] = {"x": px, "y": py}
            element["covered"] = False
            element["clickable"] = bool(element.get("enabled", True)) and element.get("visible") is not False
            element.pop("coverage_reason", None)
            known[key] = {name: element[name] for name in ("bounds", "click_point", "covered", "clickable")}


    # Hit tests over a focus-masked semantic control, whose opaque part the
    # fixed probes can miss.
    _RENFORGE_MASKED_PROBE_POINTS = 100


    def _renforge_subtree_ids(outer, limit=2000):
        """The ids of ``outer`` and the displayables drawn inside it, at most ``limit``."""
        stack = [outer]
        seen = builtins.set()
        while stack and len(seen) < limit:
            node = stack.pop()
            if node is None or id(node) in seen:
                continue
            seen.add(id(node))
            sequence = getattr(node, "children", None)
            if _renforge_control_is_sequence(sequence):
                stack.extend(sequence)
            for attr in ("child", "raw_child", "target"):
                child = getattr(node, attr, None)
                if child is not None:
                    stack.append(child)
        return seen


    def _renforge_holds(outer, inner, cache):
        """Whether ``inner`` is ``outer`` or drawn inside it, whatever order the scene lists them in.

        ``cache`` keeps each subtree for one coverage pass, so a control that
        takes many probe points is walked once; a later pass sees a redraw.
        """
        key = id(outer)
        ids = cache.get(key)
        if ids is None:
            ids = cache[key] = _renforge_subtree_ids(outer)
        return id(inner) in ids


    def _renforge_semantic_intercepted(widget, element, holds_cache):
        """Whether another control takes the pointer wherever a drawn semantic control is.

        Only a control drawn on screen (``visible`` with ``bounds``, the part
        a clip leaves) is probed. A hit on this control, a control inside it
        or one that holds it proves it reachable; no completed render proves
        nothing. Every probe point must hit an unrelated control: a point that
        hits nothing or a modal screen proves nothing. A focus-masked control is
        probed over a grid as well, since only its opaque part takes the
        pointer and a fixed point may fall in a gap; a sparse grid can still
        miss a small opaque patch, so a point that hits nothing keeps it
        reachable rather than counting as a gap.
        """
        bounds = element.get("bounds")
        if element.get("visible") is not True or not bounds:
            return False
        masked = _renforge_has_focus_mask(widget)
        if masked:
            x, y, w, h = (builtins.int(bounds[key]) for key in ("x", "y", "width", "height"))
            if w <= 0 or h <= 0:
                return False
            step = max(4, int((w * h / float(_RENFORGE_MASKED_PROBE_POINTS)) ** 0.5) + 1)
            points = [(px, py) for py in range(y + step // 2, y + h, step) for px in range(x + step // 2, x + w, step)]
            points = _renforge_point_candidates(bounds) + points
        else:
            points = _renforge_point_candidates(bounds)
        others = False
        for point in points:
            hit = _renforge_render_hit(*point)
            if hit == "unavailable":
                return False
            if not isinstance(hit, tuple):
                return False
            other = hit[1]
            if (other is widget or _renforge_holds(widget, other, holds_cache)
                    or _renforge_holds(other, widget, holds_cache)):
                return False
            others = True
        return others


    def _renforge_mark_coverage(elements, inventory=None):
        """Ask the engine's click hit test which controls a click would reach.

        ``focus_at_point`` applies layer order, modal screens, and focus masks.
        Without a completed render, the engine focus list, which already drops
        controls behind a full modal, is the remaining evidence.
        """
        focusable = _renforge_engine_focus_ids()
        masked = []
        holds_cache = {}
        for focus, element in elements:
            widget = getattr(focus, "widget", None)
            enabled = bool(element.get("enabled", True))
            if element.get("semantic"):
                # Semantic operations bypass the pointer, so a probe cannot
                # tell whether a modal screen above blocks them.
                owner = widget if widget is not None else getattr(focus, "screen", None)
                blocked = (_renforge_engine_modal_blocked(owner, inventory)
                           if inventory is not None and owner is not None else None)
                element["covered"] = bool(blocked)
                element["clickable"] = enabled and not blocked
                if (enabled and not blocked and widget is not None
                        and _renforge_semantic_intercepted(widget, element, holds_cache)):
                    # Drawn under another control that takes the pointer
                    # there: refused like a pointer click, which could not
                    # reach it. A clipped entry has no drawn region to probe.
                    element["covered"] = True
                    element["clickable"] = False
                    element["coverage_reason"] = "another control takes the pointer over this one"
                continue
            hits = []
            point = None
            for candidate in _renforge_point_candidates(element.get("bounds")):
                hit = _renforge_render_hit(*candidate)
                hits.append(hit)
                if isinstance(hit, tuple) and hit[1] is widget:
                    point = candidate
                    break
                if hit == "unavailable":
                    break
            if point is not None:
                element["click_point"] = {"x": point[0], "y": point[1]}
                covered = False
            elif "modal" in hits and not (
                    # A miss inside the widget's own modal screen: the screen
                    # grabbed a point the widget's focus mask left open
                    # (full-screen masked buttons).
                    widget is not None and inventory is not None
                    and _renforge_engine_modal_blocked(widget, inventory) is False):
                covered = True
            elif not hits or hits[0] == "unavailable":
                covered = False if widget is None or id(widget) in focusable else None
            elif not enabled:
                covered = False
            else:
                covered = None
                element["coverage_reason"] = "no eligible point proven by bounded focus probes"
                if _renforge_has_focus_mask(widget):
                    masked.append((widget, element))
            element["covered"] = covered
            element["clickable"] = enabled and element.get("visible") is not False and covered is False
        if masked:
            _renforge_scan_focus_masks(masked)
        return elements

    def _renforge_focusable_elements(max_items=None, max_text_chars=None, inventory=None):
        """``(focus, element)`` pairs for every current control, with UI-element ids.

        ``max_items`` keeps the first ones; ``max_text_chars`` truncates text
        fields (the raw type and screen stay in ``_raw_type`` and
        ``_raw_screen``). ``inventory`` reuses a scene inventory already built.
        """
        pairs, _truncated = _renforge_control_focus_pairs(inventory)
        _renforge_ui_element_ids(pairs)
        if max_items is not None:
            pairs = pairs[:max_items]
        if max_text_chars is not None:
            for _focus, record in pairs:
                record["_raw_type"] = record.get("type")
                record["_raw_screen"] = record.get("screen")
                for key in ("text", "screen", "type", "action"):
                    record[key] = _renforge_scene_string(record.get(key), max_text_chars)
        return pairs

    def _renforge_has_focus_rect(focus):
        """Whether ``focus`` has a positive focus rectangle the pointer can be aimed at."""
        try:
            int(focus.x)
            int(focus.y)
            return int(focus.w) > 0 and int(focus.h) > 0
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False

    def _renforge_has_pointer_target(focus, element):
        """Whether the pointer tools have a point for this control.

        A proven click point, its bounds, or a focus rectangle. A menu entry
        clipped out of view or a click-anywhere key binding has none; the
        click tools run a semantic control's action instead.
        """
        return bool(element.get("click_point") or element.get("bounds")) or _renforge_has_focus_rect(focus)

    def _renforge_text_pairs():
        """``(focus, element)`` for every listed control with text, as select_choice indexes them.

        The historical choices API (text + compact index). Disabled entries
        and entries clipped out of view are kept, so the indices of
        list_choices, list_menu_choices and select_choice agree;
        select_choice refuses the ones it cannot choose.
        """
        return [(focus, element) for focus, element in _renforge_focusable_elements()
                if element.get("text")]

    def _renforge_focusable_choices():
        """``(focus, text, screen)`` for each ``_renforge_text_pairs`` control."""
        return [(focus, element["text"], element.get("screen"))
                for focus, element in _renforge_text_pairs()]

    def _renforge_h_list_choices(payload):
        return {
            "choices": [
                {"index": index, "text": text, "screen": screen}
                for index, (_focus, text, screen) in enumerate(_renforge_focusable_choices())
            ]
        }


    def _renforge_h_list_menu_choices(payload):
        """The select_choice controls that are entries of an active menu, with their select_choice index.

        ``observation_id`` names the frame they were read from: select_choice
        given it with an index refuses that index once the frame changed (a
        control that went away shifts every later index).
        """
        raw, pairs = _renforge_observe_raw(False, with_pairs=True, include_readout=False)
        return {"choices": [
            {"index": index, "text": element["text"], "screen": element.get("screen")}
            for index, (_focus, element) in enumerate(
                [(focus, record) for focus, record in pairs if record.get("text")])
            if element.get("menu_index") is not None],
            "observation_id": raw.get("observation_id")}

    def _renforge_h_list_ui_elements(payload):
        payload = payload or {}
        requested_screen = payload.get("screen")
        requested_text = payload.get("text")
        requested_type = payload.get("type", payload.get("element_type"))
        if requested_screen is not None:
            requested_screen = str(requested_screen).casefold()
        if requested_text is not None:
            requested_text = str(requested_text).casefold()
        if requested_type is not None:
            requested_type = str(requested_type).casefold()

        elements = []
        for _focus, element in _renforge_focusable_elements():
            if requested_screen and str(element.get("screen") or "").casefold() != requested_screen:
                continue
            if requested_type:
                kind = str(element.get("type") or "").casefold()
                role = str(element.get("role") or "").casefold()
                if requested_type not in (kind, role):
                    continue
            if requested_text:
                text = str(element.get("text") or "").casefold()
                if requested_text not in text:
                    continue
            elements.append(element)
        result = {"elements": elements}
        try:
            frame = renpy.screenshot_to_bytes(None)
            result["frame_id"] = hashlib.sha256(frame).hexdigest()
            width = getattr(renpy.config, "screen_width", None)
            height = getattr(renpy.config, "screen_height", None)
            if width and height:
                result["screenshot"] = {"width": int(width), "height": int(height)}
        except Exception:
            pass
        return result

    def _renforge_is_end_interaction(exc):
        end_interaction = getattr(
            getattr(getattr(renpy, "display", None), "core", None),
            "EndInteraction",
            None,
        )
        return end_interaction is not None and isinstance(exc, end_interaction)


    def _renforge_is_script_control_flow(exc):
        """Is `exc` a screen action steering the script rather than failing?

        `Jump()` and `Call()` signal by raising, exactly like a button that
        returns a value raises EndInteraction. The drain runs on the main
        thread inside `ui.interact`, so these have to reach the context loop;
        caught there, a working button becomes a silent no-op reported as an
        error. `Start()` and End Replay leave their context the same way, and
        Ren'Py's restart and quit signals count too: a load, restart, or quit
        performed inside a request must reach the engine.
        """
        if _renforge_is_end_interaction(exc):
            return True
        # Loading, restarting, and quitting work by raising these. Before 8.2
        # there is no invoke_in_main_thread, so a load runs inside the drain.
        # Ren'Py 8.5 raises its restart, rollback and load signals from
        # renpy.execution and renpy.rollback instead, as BaseException. (The
        # store's renpy.rollback is the rollback() function, not the module.)
        modules = (getattr(renpy, "game", None), sys.modules.get("renpy.execution"),
                   sys.modules.get("renpy.rollback"))
        for name in ("JumpException", "CallException", "JumpOutException", "EndReplay",
                     "RestartContext", "RestartTopContext", "FullRestartException",
                     "UtterRestartException", "QuitException",
                     "RollbackException", "UnfreezeException"):
            for module in modules:
                signal = getattr(module, name, None)
                if isinstance(signal, type) and isinstance(exc, signal):
                    return True
        return False


    def _renforge_reset_testmouse_state():
        testmouse = getattr(getattr(renpy, "test", None), "testmouse", None)
        if testmouse is None:
            return
        try:
            setattr(testmouse, "mouse_pos", None)
        except Exception:
            pass
        mouse_buttons = getattr(testmouse, "mouse_buttons", None)
        if mouse_buttons is None:
            return
        if isinstance(mouse_buttons, dict):
            for key in list(mouse_buttons.keys()):
                mouse_buttons[key] = False
            return
        if isinstance(mouse_buttons, tuple):
            mouse_buttons = list(mouse_buttons)
            setattr(testmouse, "mouse_buttons", mouse_buttons)
        if isinstance(mouse_buttons, list):
            for index in range(len(mouse_buttons)):
                try:
                    mouse_buttons[index] = False
                except Exception:
                    mouse_buttons[index] = 0


    def _renforge_dispatch_mouse_motion(px, py):
        if pygame is None:
            return False
        event_type = getattr(pygame, "MOUSEMOTION", None)
        event_factory = getattr(getattr(pygame, "event", None), "Event", None)
        post = getattr(getattr(pygame, "event", None), "post", None)
        if event_type is None or not callable(event_factory):
            return False
        payload = {"pos": (px, py), "rel": (0, 0), "buttons": (0, 0, 0)}
        try:
            event = event_factory(event_type, **payload)
        except TypeError:
            event = event_factory(event_type, payload)
        if callable(post):
            post(event)
        mouse_handler = getattr(
            getattr(getattr(renpy, "display", None), "focus", None), "mouse_handler", None
        )
        if callable(mouse_handler):
            mouse_handler(event, px, py, False)
        return True

    def _renforge_dispatch_mouse_click(x, y, button=1):
        """Deliver a mouse down/up at (x, y) to the focused widget's own event handler, in its screen's context."""
        if pygame is None:
            return False
        event_factory = getattr(getattr(pygame, "event", None), "Event", None)
        if event_factory is None:
            return False
        event_type = getattr(pygame, "MOUSEBUTTONDOWN", None)
        up_type = getattr(pygame, "MOUSEBUTTONUP", None)
        if event_type is None or up_type is None:
            return False
        payload = {
            "button": button,
            "pos": (x, y),
            "x": x,
            "y": y,
            "touch": False,
            "test": True,
            "mod": 0,
        }
        try:
            down = event_factory(event_type, **payload)
            up = event_factory(up_type, **payload)
        except TypeError:
            down = event_factory(event_type, payload)
            up = event_factory(up_type, payload)
        focus_module = getattr(getattr(renpy, "display", None), "focus", None)
        mouse_handler = getattr(focus_module, "mouse_handler", None)
        get_focused = getattr(focus_module, "get_focused", None)
        if not callable(mouse_handler) or not callable(get_focused):
            return False
        mouse_handler(down, x, y, False)
        focused = get_focused()
        event_handler = getattr(focused, "event", None)
        if not callable(event_handler):
            return False
        local_x, local_y = x, y
        owner = None
        for focus in reversed(list(getattr(focus_module, "focus_list", []) or [])):
            if getattr(focus, "widget", None) is not focused:
                continue
            owner = focus
            focus_x = getattr(focus, "x", None)
            focus_y = getattr(focus, "y", None)
            if focus_x is not None and focus_y is not None:
                local_x, local_y = x - focus_x, y - focus_y
            break
        ignore_event = getattr(getattr(renpy, "display", None), "core", None)
        ignore_event = getattr(ignore_event, "IgnoreEvent", None)
        no_interaction_result = object()

        def _deliver():
            delivered = no_interaction_result
            for event in (down, up):
                try:
                    rv = event_handler(event, local_x, local_y, 0)
                    if rv is not None and delivered is no_interaction_result:
                        delivered = rv
                except Exception as exc:
                    if ignore_event is None or not isinstance(exc, ignore_event):
                        raise
            return delivered

        interaction_result = _renforge_with_focus_screen(owner, _deliver)
        if interaction_result is not no_interaction_result:
            end_interaction = getattr(renpy, "end_interaction", None)
            if callable(end_interaction):
                end_interaction(interaction_result)
        return True

    def _renforge_click_pointer(x, y):
        """Click (x, y) through Ren'Py's synthetic mouse; a click during a request is hovered first and finished by _renforge_pointer_tick."""
        interface = getattr(getattr(renpy, "display", None), "interface", None)
        if interface is not None:
            try:
                interface.mouse_focused = True
            except Exception:
                pass
            try:
                interface.ignore_touch = False
            except Exception:
                pass

        _renforge_reset_testmouse_state()
        try:
            _renforge_dispatch_mouse_motion(x, y)
            if _renforge_dispatch_mouse_click(x, y):
                return "renpy"

            testmouse = getattr(getattr(renpy, "test", None), "testmouse", None)
            click_mouse = getattr(testmouse, "click_mouse", None)
            if callable(click_mouse):
                bridge = _renforge_runtime.bridge
                move_mouse = getattr(testmouse, "move_mouse", None)
                request = getattr(bridge, "current_request", None)
                if pygame is not None and callable(move_mouse) and request is not None:
                    # Creator-defined displayables may calculate hover in render,
                    # then consult it on mouse-up. Keep the synthetic position
                    # through a frame before delivering the click. Defer the RPC
                    # reply until cleanup so a following request cannot race it.
                    move_mouse(x, y)
                    now = time.monotonic()
                    bridge.pointer_click = {
                        "request": request, "position": (x, y), "phase": "hover",
                        "due": now + 0.1, "deadline": now + 0.75,
                        "generation": bridge.observe_generation,
                    }
                else:
                    click_mouse(1, x, y)
                return "renpy-test"
            raise RuntimeError("Ren'Py synthetic mouse API is unavailable")
        finally:
            if getattr(_renforge_runtime.bridge, "pointer_click", None) is None:
                _renforge_reset_testmouse_state()

    def _renforge_pointer_tick(cancel=False):
        """Advance a pending pointer click by one main-thread tick.

        A click is hovered first, then pressed once its due time comes, and
        the waiting request is answered when it finishes, times out, the
        interaction changes, or ``cancel`` is set. Returns True while a click
        is still pending.
        """
        bridge = _renforge_runtime.bridge
        pending = getattr(bridge, "pointer_click", None)
        if pending is None:
            return False
        now = time.monotonic()
        request = pending["request"]
        finished = cancel or now >= pending["deadline"]
        try:
            if finished:
                if pending["phase"] == "hover":
                    request.error = "pointer click cancelled before delivery"
            elif now >= pending["due"]:
                # A hovered click is pressed now; a pressed one has had its frame.
                finished = pending["phase"] != "hover" or not _renforge_pointer_press(bridge, pending, now)
        except Exception as exc:
            request.error = "%s: %s" % (type(exc).__name__, exc)
            finished = True
        finally:
            if finished:
                _renforge_pointer_finish(bridge, pending)
        return not finished

    def _renforge_pointer_press(bridge, pending, now):
        """Press a hovered pointer click; False (with the request's error) if the interaction changed first."""
        if bridge.observe_generation != pending["generation"]:
            pending["request"].error = "pointer interaction changed before delivery"
            return False
        x, y = pending["position"]
        if pending.get("business_action"):
            # A redraw in the same interaction can put another control under
            # the point: the event then claims nothing about what the press
            # reaches.
            topmost = _renforge_hit_stack(x, y).get("topmost") or {}
            if topmost.get("action") != pending["business_action"]:
                pending["business_action"] = None
        renpy.test.testmouse.click_mouse(1, x, y)
        pending["phase"] = "clicked"
        pending["due"] = now + 0.1
        return True

    def _renforge_pointer_finish(bridge, pending):
        """End a pending pointer click and answer its waiting request."""
        request = pending["request"]
        try:
            if pending["phase"] == "clicked":
                # The press was delivered, whether this tick ends it on time,
                # late or by cancellation: a named click's business event,
                # once, under its own correlation id.
                _renforge_pointer_business_event(bridge, pending)
        except Exception as exc:
            request.error = "%s: %s" % (type(exc).__name__, exc)
        finally:
            bridge.pointer_click = None
            _renforge_reset_testmouse_state()
            request.event.set()

    def _renforge_pointer_business_event(bridge, pending):
        """Emit a delivered pointer click's business event, at most once."""
        business_action = pending.pop("business_action", None)
        if not business_action:
            return
        outer = bridge.current_correlation_id
        bridge.current_correlation_id = pending.get("correlation")
        try:
            _renforge_click_business_event(business_action)
        finally:
            bridge.current_correlation_id = outer

    def _renforge_custom_action_attr(widget):
        """The attribute a game's own displayable keeps its click action in.

        ``action`` when present, else the one attribute whose name mentions
        "click" (``click_action``, ``on_click``). Several such attributes are
        ambiguous, so none is chosen.
        """
        if hasattr(widget, "action"):
            return "action"
        try:
            names = builtins.sorted(key for key in vars(widget)
                                    if isinstance(key, builtins.str) and "click" in key.lower())
        except TypeError:
            return None
        return names[0] if len(names) == 1 else None

    def _renforge_custom_actions(widget):
        """``(value, actions)`` from a game's own displayable's click attribute, or None.

        The attribute (see ``_renforge_custom_action_attr``) counts only when
        everything it holds is an action: a Ren'Py Action when
        ``renpy.ui.Action`` exists, else a callable. A counter or flag such
        as ``click_count = 0`` is not an action, so this returns None. An
        attribute holding nothing (``action = None``) gives ``(value, [])``:
        control discovery lists that widget as a disabled button, as Ren'Py
        does a button with no action, while a click has nothing to run.
        """
        attr = _renforge_custom_action_attr(widget)
        if attr is None:
            return None
        value = getattr(widget, attr, None)
        actions = _renforge_action_list(value)
        action_type = getattr(getattr(renpy, "ui", None), "Action", None)
        if isinstance(action_type, type):
            is_action = lambda item: isinstance(item, action_type)
        else:
            is_action = callable
        return (value, actions) if all(is_action(item) for item in actions) else None

    def _renforge_custom_action_value(widget):
        """The click action a game's own displayable keeps, or None.

        Only an attribute that holds one or more actions counts (see
        ``_renforge_custom_actions``); otherwise the caller clicks the pointer
        instead of running it.
        """
        found = _renforge_custom_actions(widget)
        return found[0] if found is not None and found[1] else None

    def _renforge_focus_action_value(focus):
        """The action a click on this focus would run: a menu item's action, a game widget's validated action, else ``clicked`` or ``action``."""
        # Button.per_interact copies a sensitive action onto clicked, and
        # Button.event runs clicked. Prefer that, then the declared action.
        menu_action = getattr(focus, "menu_action", None)
        if menu_action is not None:
            return menu_action
        # A game's own displayable listed by discovery carries the action
        # discovery validated; its ``clicked`` may be a press flag, not one.
        if hasattr(focus, "custom_action"):
            return focus.custom_action
        widget = getattr(focus, "widget", None)
        for owner in (widget, focus):
            if owner is None:
                continue
            clicked = getattr(owner, "clicked", None)
            if clicked is not None:
                return clicked
            action = getattr(owner, "action", None)
            if action is not None:
                return action
        # A game's own displayable may keep it under a click attribute.
        if widget is not None and not type(widget).__module__.startswith("renpy."):
            return _renforge_custom_action_value(widget)
        return None

    def _renforge_focus_identity_action(focus):
        """The action that identifies a control: a matched menu item's own action, else what a click runs."""
        item_action = getattr(focus, "menu_item_action", None)
        if item_action is not None:
            return item_action
        return _renforge_focus_action_value(focus)

    def _renforge_is(value, kinds):
        """Whether ``value``'s real type is one of ``kinds``.

        Unlike isinstance(), it never reads ``value.__class__``, which a
        game class may make a property.
        """
        return builtins.issubclass(builtins.type(value), kinds)

    _RENFORGE_PLAIN_KEYS = (builtins.str, builtins.int, builtins.float, builtins.bool, builtins.type(None))

    def _renforge_dotted_name(module, qualname):
        """``module.qualname``, with ``?`` for a part that is not an exact str."""
        return (module if builtins.type(module) is builtins.str else "?") + "." + (
            qualname if builtins.type(qualname) is builtins.str else "?")

    def _renforge_type_name(kind):
        """``module.qualname`` of a class, read through type's own descriptors (no metaclass hook runs)."""
        if builtins.type(kind) is not builtins.type:
            return "?"
        try:
            module = builtins.type.__dict__["__module__"].__get__(kind, builtins.type)
            qualname = builtins.type.__dict__["__qualname__"].__get__(kind, builtins.type)
        except Exception:
            return "?"
        return _renforge_dotted_name(module, qualname)

    def _renforge_action_fingerprint(value, item, depth=0):
        """A JSON-ready summary of what an action does, equal for an equal rebuilt action.

        Plain values (``SetVariable("picked", 1)``'s name and value) are kept;
        ``item`` (the menu item's own action, identified by itself) is
        ``"item"``; any other object is its class and its fields, a few
        levels deep, then only its class. A list's object identity never
        counts, so a redraw that rebuilds an equal list keeps the same
        fingerprint.
        """
        if value is item:
            return "item"
        # Classified by the value's real type: isinstance() could read a
        # game class's __class__ property.
        if value is None or _renforge_is(value, (bool, builtins.int, builtins.float, builtins.str)):
            return value
        kind = _renforge_type_name(builtins.type(value))
        if depth >= 3:
            return kind
        # dict's, list's and tuple's own methods, and fields read only from
        # a plain __dict__: a game class's overrides or properties could run
        # game code while observing.
        if _renforge_is(value, builtins.dict):
            # Plain keys only: str() of any other key could run game code.
            entries = builtins.sorted(
                [pair for pair in builtins.dict.items(value)
                 # Identity: ``in`` would call a metaclass's __eq__.
                 if builtins.any(builtins.type(pair[0]) is plain for plain in _RENFORGE_PLAIN_KEYS)],
                key=lambda pair: builtins.str(pair[0]))[:32]
            return [kind, [[builtins.str(key), _renforge_action_fingerprint(entry, item, depth + 1)]
                           for key, entry in entries]]
        for sequence in (builtins.list, builtins.tuple):
            if _renforge_is(value, sequence):
                return [kind, [_renforge_action_fingerprint(entry, item, depth + 1)
                               for entry in sequence.__getitem__(value, builtins.slice(0, 32))]]
        if _renforge_is(value, (types.FunctionType, types.MethodType)):
            # A function (Function(on_choice)): which one, not its globals.
            # Its own fields, read through the function's own descriptors.
            func = value.__func__ if _renforge_is(value, types.MethodType) else value
            module = qualname = None
            if _renforge_is(func, types.FunctionType):
                module = types.FunctionType.__dict__["__module__"].__get__(func)
                qualname = types.FunctionType.__dict__["__qualname__"].__get__(func)
            return kind + ":" + _renforge_dotted_name(module, qualname)
        fields = _renforge_plain_vars(value)
        if fields is None:
            return kind
        return [kind, _renforge_action_fingerprint(builtins.dict(fields), item, depth + 1)]

    def _renforge_focus_identity_effects(focus):
        """What a menu entry's click runs beside its item's action, fingerprinted; None otherwise.

        A clipped entry has no widget whose identity changes on a redraw, so
        a changed action list (``SetVariable("picked", 1)`` become ``2``)
        must change the observation itself.
        """
        run = getattr(focus, "menu_action", None)
        item = getattr(focus, "menu_item_action", None)
        if run is None or item is None or run is item:
            return None
        try:
            return _renforge_action_fingerprint(run, item)
        except Exception:
            return None

    def _renforge_with_focus_screen(focus, fn):
        """Run ``fn`` with the focus's screen pushed, then pop it.

        ``ScreenDisplayable.event`` does this before a button sees the click.
        ``Hide()`` and other actions read ``renpy.current_screen()``, which is
        empty when the widget event or ``behavior.run`` is called directly.
        """
        screen_mod = getattr(getattr(renpy, "display", None), "screen", None)
        screen = getattr(focus, "screen", None) if focus is not None else None
        push = getattr(screen_mod, "push_current_screen", None) if screen_mod is not None else None
        pop = getattr(screen_mod, "pop_current_screen", None) if screen_mod is not None else None
        if screen is None or not callable(push) or not callable(pop):
            return fn()
        push(screen)
        try:
            return fn()
        finally:
            pop()

    def _renforge_invoke_focus_action(focus):
        """Run the focus action the way Button.handle_click does.

        Returns True when an action object was run. Returns False when there
        is nothing to run, so the caller can click the rectangle instead.
        A returned value ends the interaction. Jump and EndInteraction
        propagate. The action runs with the focus's screen pushed.
        """
        action = _renforge_focus_action_value(focus)
        if action is None:
            return False
        behavior = getattr(getattr(renpy, "display", None), "behavior", None)
        run = getattr(behavior, "run", None)
        if not callable(run):
            run = getattr(renpy, "run", None)
        if not callable(run):
            return False

        def _run():
            rv = run(action)
            if rv is not None:
                end_interaction = getattr(renpy, "end_interaction", None)
                if callable(end_interaction):
                    end_interaction(rv)
            return True

        return _renforge_with_focus_screen(focus, _run)

    def _renforge_focus_point(focus, element=None):
        """Where the pointer goes for a control, for a click or a hover.

        The point the coverage probes or mask scan proved reaches it, else
        the centre of its bounds, else of its focus rectangle, else Ren'Py's
        test position for the focus.
        """
        if element is not None and element.get("click_point"):
            return element["click_point"]["x"], element["click_point"]["y"]
        if element is not None and element.get("bounds"):
            bounds = element["bounds"]
            return int(bounds["x"] + bounds["width"] // 2), int(bounds["y"] + bounds["height"] // 2)
        fx = getattr(focus, "x", None)
        fy = getattr(focus, "y", None)
        fw = getattr(focus, "w", None)
        fh = getattr(focus, "h", None)
        if fx is not None and fy is not None and fw and fh:
            return int(fx + fw // 2), int(fy + fh // 2)
        find_position = getattr(getattr(renpy, "test", None), "testfocus", None)
        find_position = getattr(find_position, "find_position", None)
        if not callable(find_position):
            raise RuntimeError("Ren'Py focus position API is unavailable")
        px, py = find_position(focus, (None, None))
        return int(px), int(py)

    def _renforge_click_focus(focus, element=None):
        """Click a control at ``_renforge_focus_point`` through the shared pointer path."""
        x, y = _renforge_focus_point(focus, element)
        try:
            _renforge_click_pointer(x, y)
        except Exception as exc:
            if not _renforge_is_end_interaction(exc):
                raise
            setattr(exc, "renforge_pointer", (x, y))
            raise
        return x, y

    def _renforge_resolve_ui_element(payload, action, elements=None):
        """Find the one UI element ``payload`` names by id and/or text.

        Returns ``(focus, element, None)``, or ``(None, None, error reply)``.
        ``elements`` are ``_renforge_focusable_elements()`` pairs a caller
        already built for this request; None builds them.
        """
        payload = payload or {}
        wanted_id = payload.get("id") or payload.get("element_id")
        wanted_text = payload.get("text")
        if wanted_text == "":
            wanted_text = None
        exact = bool(payload.get("exact", False))
        wanted_screen = payload.get("screen")
        if wanted_id is None and wanted_text is None:
            return None, None, {"ok": False, "error": "%s requires text or id" % action}
        if wanted_id is not None:
            wanted_id = str(wanted_id)
        if wanted_text is not None:
            wanted_text = str(wanted_text)
        if wanted_screen is not None:
            wanted_screen = str(wanted_screen).casefold()

        if elements is None:
            elements = _renforge_focusable_elements()

        def matching(key):
            """The elements whose ``key`` is the wanted id and whose screen and text match."""
            found = []
            for focus, element in elements:
                if wanted_screen and str(element.get("screen") or "").casefold() != wanted_screen:
                    continue
                if wanted_id is not None and (element.get(key) is None or str(element.get(key)) != wanted_id):
                    continue
                if wanted_text is not None:
                    actual_text = str(element.get("text") or "")
                    matches = actual_text.casefold() == wanted_text.casefold() if exact else wanted_text.casefold() in actual_text.casefold()
                    if not matches:
                        continue
                found.append((focus, element))
            return found

        # A published UI-element id first, then a canonical control id, then
        # a widget name: each resolves only when no earlier kind matches.
        candidates = matching("id")
        for alias in ("control_id", "widget_id"):
            if candidates or wanted_id is None:
                break
            candidates = matching(alias)
        if not candidates:
            return None, None, {"ok": False, "error": "no UI element matching %r/%r" % (wanted_text, wanted_id)}
        if len(candidates) > 1:
            return None, None, {
                "ok": False,
                "error": "ambiguous UI element; provide an id or exact text",
                "matches": [item[1] for item in candidates],
            }
        return candidates[0][0], candidates[0][1], None

    def _renforge_click_business_event(action_name):
        """Emit the business event a click_element on a recognizable interface action implies.

        Native quick-menu actions (quick save and load, rollback, skip, auto)
        run as a result of the click, by pointer or by running the action;
        the correlated event lets wait_for_effect resolve without inspecting
        files.
        """
        if not action_name:
            return
        lowered = str(action_name).casefold()
        if "quicksave" in lowered or lowered == "quick_save":
            slot = _renforge_newest_quick_slot()
            _renforge_emit_business("quick_save.completed", slot=slot, source="click_element")
        elif "quickload" in lowered or lowered == "quick_load":
            slot = _renforge_newest_quick_slot()
            bridge = _renforge_runtime.bridge
            _renforge_emit_business(
                "quick_load.completed",
                slot=slot,
                restored_label=bridge.current_label if bridge is not None else None,
                source="click_element",
            )
        elif "rollback" in lowered or lowered == "back":
            history = _renforge_history_index()
            _renforge_emit_business(
                "rollback.completed",
                from_history_index=history,
                to_history_index=(history - 1) if history is not None else None,
                source="click_element",
            )
        elif "skip" in lowered:
            bridge = _renforge_runtime.bridge
            if bridge is not None:
                bridge._skip_reason_hint = "user_click"
            _renforge_emit_business("skip.changed", requested=True, source="click_element")
        elif "auto" in lowered or "afm" in lowered:
            _renforge_emit_business("auto.changed", requested=True, source="click_element")

    def _renforge_click_by_action(focus, element):
        """click_element for a semantic control: run its action once the frame is settled.

        Script control flow the action raises (rollback, load, restart)
        propagates with the reply attached as ``renforge_result``.
        """
        # Only a refusal pays for a second scene walk: its reply carries the
        # observation.
        stable, _reason = _renforge_observe_stability()
        if stable is not True:
            return {"ok": False, "error": "unstable",
                    "observation": _renforge_observe_raw(False, include_readout=False)}
        result = {"ok": True, "id": element["id"], "text": element.get("text"),
                  "screen": element.get("screen"), "action": element.get("action"),
                  "bounds": element.get("bounds"), "via": "action"}
        try:
            if not _renforge_invoke_focus_action(focus):
                return {"ok": False, "error": "unsupported"}
            _renforge_click_business_event(element.get("action"))
        except BaseException as exc:
            # Ren'Py 8.5's rollback, load and restart signals are BaseException.
            if not _renforge_is_script_control_flow(exc):
                raise
            # Rollback and QuickLoad end the interaction by raising: emit
            # their event as the pointer path does, or wait_for_effect waits
            # out its timeout for it.
            try:
                _renforge_click_business_event(element.get("action"))
            except Exception:
                pass
            setattr(exc, "renforge_result", result)
            raise
        return result

    def _renforge_h_click_element(payload):
        """Click one listed control by id or text.

        A semantic control with a click operation (a menu entry, a known
        action) runs its action once the frame is settled, so an entry
        clipped out of view still works. Anything else is clicked through the
        pointer at the point a hover would use; a control with no such point
        is refused with ``UI element has no pointer target``.
        """
        payload = payload or {}
        expected_frame_id = payload.get("expected_frame_id") or payload.get("expected_screenshot")
        # One scene walk serves the lookup and the hit stack after the click.
        elements = _renforge_focusable_elements()
        focus, element, error = _renforge_resolve_ui_element(payload, "click_element", elements)
        if error is not None:
            return error

        screenshot_digest = None
        if expected_frame_id not in (None, ""):
            data = renpy.screenshot_to_bytes(None)
            matches, screenshot_digest = _renforge_screenshot_guard_matches(expected_frame_id, data)
            if not matches:
                return {
                    "ok": False,
                    "error": "expected_frame_id guard failed",
                    "sha256": screenshot_digest,
                }
        if not element.get("enabled", True):
            return {"ok": False, "error": "UI element is disabled", "element": element}
        if element.get("covered") or element.get("clickable") is False:
            return {"ok": False, "error": "UI element has no eligible click", "element": element}
        if element.get("semantic") and "click" in element.get("operations", ()):
            return _renforge_click_by_action(focus, element)
        if not _renforge_has_pointer_target(focus, element):
            return {"ok": False, "error": "UI element has no pointer target", "element": element}
        pending_end_interaction = None
        try:
            x, y = _renforge_click_focus(focus, element)
        except Exception as exc:
            if not _renforge_is_end_interaction(exc):
                raise
            pending_end_interaction = exc
            x, y = getattr(exc, "renforge_pointer")
        # Report which focusable actually owns this coordinate (coverage).
        hit = _renforge_hit_stack(x, y, elements)
        topmost = hit.get("topmost")
        action_name = element.get("action")
        bridge = _renforge_runtime.bridge
        pending = getattr(bridge, "pointer_click", None)
        if pending is not None and pending.get("request") is getattr(bridge, "current_request", None):
            # Only queued: the event follows the press, which a new
            # interaction or the lease can still cancel (_renforge_pointer_tick).
            pending["business_action"] = action_name
            pending["correlation"] = getattr(bridge, "current_correlation_id", None)
        else:
            _renforge_click_business_event(action_name)
        result = {
            "ok": True,
            "id": element.get("id"),
            "text": element.get("text"),
            "type": element.get("type"),
            "screen": element.get("screen"),
            "action": action_name,
            "bounds": element.get("bounds"),
            "x": x,
            "y": y,
            "coordinate_space": "logical",
            "element": element,
            "received_by": topmost,
        }
        if hit.get("unlisted_receiver"):
            result["unlisted_receiver"] = True
            result["warning"] = (
                "The click point hits a displayable the control list does not describe."
            )
        elif topmost is not None and topmost.get("id") != element.get("id"):
            result["warning"] = (
                "The intended button may be covered by another interactive displayable."
            )
        if screenshot_digest is not None:
            result["sha256"] = screenshot_digest
        if pending_end_interaction is not None:
            setattr(pending_end_interaction, "renforge_result", result)
            raise pending_end_interaction
        return result

    def _renforge_hit_stack(x, y, elements=None):
        """Return the focus a click would hit, plus other rectangles at the point.

        ``topmost`` is what Ren'Py's own hit test names. When the engine says
        the point hits nothing (a transparent part of a masked button), there
        is no receiver and the rectangles there are all ``underneath``. When
        it names a widget the control list does not describe (beyond the
        control cap), the receiver is unknown: ``topmost`` is None and
        ``unlisted_receiver`` is True. Only without a completed render does
        the topmost rectangle stand in. ``elements`` are focusable-element
        pairs already built for this request; None builds them.
        """
        if elements is None:
            elements = _renforge_focusable_elements()
        hit = _renforge_render_hit(x, y)
        hits = [(focus, element) for focus, element in elements
                if element.get("covered") is not True
                and _renforge_bounds_contain(element.get("bounds") or {}, x, y)]
        topmost = hits[-1][1] if hits and hit == "unavailable" else None
        unlisted = False
        if hit == "modal":
            hits = []
        elif isinstance(hit, tuple) and hit[0] == "displayable":
            topmost = next((element for focus, element in elements
                            if getattr(focus, "widget", None) is hit[1]), None)
            unlisted = topmost is None
        underneath = [element for _focus, element in reversed(hits) if element is not topmost]
        result = {
            "ok": True,
            "x": x,
            "y": y,
            "coordinate_space": "logical",
            "topmost": topmost,
            "underneath": underneath,
        }
        if unlisted:
            result["unlisted_receiver"] = True
            result["warning"] = "The point hits a displayable the control list does not describe."
        if topmost is not None and underneath:
            result["warning"] = "Multiple interactive displayables overlap this point."
        return result

    def _renforge_h_hit_test(payload):
        payload = payload or {}
        try:
            raw_x, raw_y = payload.get("x"), payload.get("y")
            if isinstance(raw_x, bool) or isinstance(raw_y, bool):
                raise ValueError
            exact_x, exact_y = float(raw_x), float(raw_y)
            x, y = int(round(exact_x)), int(round(exact_y))
        except (TypeError, ValueError, OverflowError):
            return {"ok": False, "error": "hit_test requires numeric x and y"}
        if x < 0 or y < 0:
            return {"ok": False, "error": "hit_test coordinates must be non-negative"}

        coordinate_space = str(payload.get("coordinate_space", "logical") or "logical").casefold()
        if coordinate_space not in ("logical", "screenshot"):
            return {"ok": False, "error": "coordinate_space must be logical or screenshot"}

        frame_data = None
        # Screenshot bounds are checked on the exact point, before rounding.
        x, y, frame_data, coordinate_error = _renforge_to_logical_coordinates(
            exact_x, exact_y, coordinate_space, frame_data
        )
        if coordinate_error is not None:
            return {"ok": False, "error": coordinate_error}
        x, y = int(round(x)), int(round(y))

        result = _renforge_hit_stack(x, y)
        result["coordinate_space"] = "logical"
        if coordinate_space == "screenshot":
            result["requested_coordinate_space"] = "screenshot"
        return result

    def _renforge_move_mouse(focus, element=None):
        """Hover a control at the point a click would use (``_renforge_focus_point``).

        Returns ``(x, y, method)``.
        """
        x, y = _renforge_focus_point(focus, element)

        interface = getattr(getattr(renpy, "display", None), "interface", None)
        if interface is not None:
            try:
                interface.mouse_focused = True
            except Exception:
                pass
            try:
                interface.ignore_touch = False
            except Exception:
                pass

        set_mouse_pos = getattr(renpy, "set_mouse_pos", None)
        testmouse = getattr(getattr(renpy, "test", None), "testmouse", None)
        move_mouse = getattr(testmouse, "move_mouse", None)
        restart_interaction = getattr(renpy, "restart_interaction", None)
        used_native_set_mouse = False

        _renforge_reset_testmouse_state()
        try:
            if callable(set_mouse_pos):
                try:
                    set_mouse_pos(x, y, duration=0)
                except TypeError:
                    try:
                        set_mouse_pos(x, y, 0)
                    except TypeError:
                        try:
                            set_mouse_pos(x, y)
                        except TypeError:
                            pass
                        else:
                            used_native_set_mouse = True
                    else:
                        used_native_set_mouse = True
                else:
                    used_native_set_mouse = True
                if used_native_set_mouse:
                    _renforge_dispatch_mouse_motion(x, y)
                    if callable(restart_interaction):
                        restart_interaction()
                    return x, y, "renpy"

            if callable(move_mouse):
                try:
                    move_mouse(x, y)
                except TypeError:
                    pass
                else:
                    _renforge_dispatch_mouse_motion(x, y)
                    if callable(restart_interaction):
                        restart_interaction()
                    return x, y, "renpy-test"

            if not _renforge_dispatch_mouse_motion(x, y):
                raise RuntimeError("hover unavailable: pygame mouse-motion API is unavailable")
            if callable(restart_interaction):
                restart_interaction()
            return x, y, "pygame"
        finally:
            _renforge_reset_testmouse_state()

    def _renforge_semantic_pointer_point(focus, element):
        """A point where the pointer reaches a semantic control, for a hover.

        Coverage does not probe semantic controls, whose actions bypass the
        pointer. A probe point is usable unless Ren'Py's hit test gives it to
        another displayable or to a modal screen drawn over the control; a
        point that hits nothing, or only the control's own modal screen,
        still reaches a game's own displayable through its ``event``. Returns
        ``(x, y)``, True when the engine cannot hit test (the usual point
        stands), or None when nothing reaches the control at any probe point.
        """
        if element.get("click_point"):
            return True
        widget = getattr(focus, "widget", None)
        candidates = _renforge_point_candidates(element.get("bounds"))
        if not candidates:
            return True
        inventory = None
        for candidate in candidates:
            hit = _renforge_render_hit(*candidate)
            if hit == "unavailable":
                return True
            if hit == "modal":
                if widget is None:
                    continue
                if inventory is None:
                    inventory = _renforge_scene_inventory()
                if _renforge_engine_modal_blocked(widget, inventory, candidate) is False:
                    return candidate
                continue
            if not isinstance(hit, tuple) or hit[1] is widget:
                return candidate
        return None

    def _renforge_h_hover_element(payload):
        """Move the pointer over one UI element, at the point a click would use, without clicking."""
        payload = payload or {}
        expected_frame_id = payload.get("expected_frame_id") or payload.get("expected_screenshot")
        focus, element, error = _renforge_resolve_ui_element(payload, "hover_element")
        if error is not None:
            return error
        screenshot_digest = None
        if expected_frame_id not in (None, ""):
            data = renpy.screenshot_to_bytes(None)
            matches, screenshot_digest = _renforge_screenshot_guard_matches(expected_frame_id, data)
            if not matches:
                return {
                    "ok": False,
                    "error": "expected_frame_id guard failed",
                    "sha256": screenshot_digest,
                }
        if not element.get("enabled", True):
            return {"ok": False, "error": "UI element is disabled", "element": element}
        # As for a click: a covered control would hover whatever covers it.
        if element.get("covered") or element.get("clickable") is False:
            return {"ok": False, "error": "UI element has no eligible click", "element": element}
        target = element
        if not _renforge_has_pointer_target(focus, element):
            return {"ok": False, "error": "UI element has no pointer target", "element": element}
        if element.get("semantic"):
            # Clickable means its action can run, not that the pointer gets there.
            point = _renforge_semantic_pointer_point(focus, element)
            if point is None:
                return {"ok": False, "error": "UI element has no pointer target", "element": element}
            if point is not True:
                target = dict(element, click_point={"x": point[0], "y": point[1]})
        try:
            x, y, method = _renforge_move_mouse(focus, target)
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc), "element": element}
        result = {
            "ok": True,
            "hovered": True,
            "method": method,
            "id": element.get("id"),
            "text": element.get("text"),
            "type": element.get("type"),
            "screen": element.get("screen"),
            "bounds": element.get("bounds"),
            "x": x,
            "y": y,
            "element": element,
        }
        if screenshot_digest is not None:
            result["sha256"] = screenshot_digest
        return result

    def _renforge_rect_components(rect):
        left = getattr(rect, "left", None)
        top = getattr(rect, "top", None)
        width = getattr(rect, "width", None)
        height = getattr(rect, "height", None)
        if left is None or top is None or width is None or height is None:
            try:
                left, top, width, height = rect[0], rect[1], rect[2], rect[3]
            except (TypeError, IndexError, ValueError):
                raise ValueError("unsupported rect type")
        return int(left), int(top), int(width), int(height)

    def _renforge_h_get_ui_element_bounds(payload):
        """Report an element's focus bounds and, for an image button, its painted bounds from the completed render."""
        payload = payload or {}
        expected_frame_id = payload.get("expected_frame_id") or payload.get("expected_screenshot")
        inventory = _renforge_scene_inventory()
        focus, element, error = _renforge_resolve_ui_element(
            payload, "get_ui_element_bounds", _renforge_focusable_elements(inventory=inventory))
        if error is not None:
            return error
        screenshot_digest = None
        if expected_frame_id not in (None, ""):
            data = renpy.screenshot_to_bytes(None)
            matches, screenshot_digest = _renforge_screenshot_guard_matches(expected_frame_id, data)
            if not matches:
                return {
                    "ok": False,
                    "error": "expected_frame_id guard failed",
                    "sha256": screenshot_digest,
                }

        bounds = element.get("bounds")
        result = {
            "ok": True,
            "id": element.get("id"),
            "text": element.get("text"),
            "type": element.get("type"),
            "screen": element.get("screen"),
            "focus_bounds": bounds,
            "painted_bounds": None,
            "painted_bounds_available": False,
            "coordinate_space": "logical",
        }
        widget = getattr(focus, "widget", None)
        if widget is None or not hasattr(widget, "state_children") or not callable(getattr(widget, "get_child", None)):
            result["painted_bounds_reason"] = "element does not expose ImageButton state children"
        else:
            rendered = next((entry for entry in inventory["geometry"]["renders"].get(id(widget), [])
                             if entry[2]["visible"] is True), None)
            if rendered is None:
                result["painted_bounds_reason"] = "completed widget render unavailable"
            else:
                try:
                    render, matrix, occurrence = rendered
                    # render_to_surface accepts a Render on newer SDKs and
                    # rasterizes it directly. Older SDKs expose the same draw
                    # seam. Neither path invokes the displayable's render.
                    rasterize = getattr(renpy, "render_to_surface", None)
                    if callable(rasterize):
                        surface = rasterize(render, resize=True)
                    else:
                        surface = renpy.display.draw.screenshot(render)
                        size = (int(render.width), int(render.height))
                        if surface.get_size() != size:
                            surface = renpy.display.scale.smoothscale(surface, size)
                    if surface is None:
                        raise RuntimeError("completed render has no inspectable alpha surface")
                    rect = surface.get_bounding_rect(min_alpha=1)
                    left, top, painted_width, painted_height = _renforge_rect_components(rect)
                    if painted_width <= 0 or painted_height <= 0:
                        raise RuntimeError("completed render is fully transparent")
                    a, b, c, d, tx, ty = matrix
                    points = [(a*x+c*y+tx, b*x+d*y+ty) for x, y in
                              ((left, top), (left+painted_width, top),
                               (left+painted_width, top+painted_height), (left, top+painted_height))]
                    x = max(bounds["x"], math.floor(min(p[0] for p in points)))
                    y = max(bounds["y"], math.floor(min(p[1] for p in points)))
                    right = min(bounds["x"]+bounds["width"], math.ceil(max(p[0] for p in points)))
                    bottom = min(bounds["y"]+bounds["height"], math.ceil(max(p[1] for p in points)))
                    result["painted_bounds"] = {"x": x, "y": y, "width": max(0, right-x), "height": max(0, bottom-y)}
                    result["painted_bounds_available"] = True
                    result["painted_bounds_source"] = "completed-render-alpha"
                    result["state"] = str(getattr(getattr(widget, "style", None), "prefix", "")).rstrip("_") or None
                except Exception as exc:
                    result["painted_bounds_reason"] = "%s: %s" % (type(exc).__name__, exc)
        if screenshot_digest is not None:
            result["sha256"] = screenshot_digest
        return result

    def _renforge_state_matches(actual, expected):
        if isinstance(expected, builtins.dict):
            if not isinstance(actual, builtins.dict):
                return False
            for key, value in expected.items():
                if key not in actual or not _renforge_state_matches(actual[key], value):
                    return False
            return True
        if isinstance(expected, (list, tuple)):
            return isinstance(actual, (list, tuple)) and len(actual) == len(expected) and all(
                _renforge_state_matches(a, e) for a, e in zip(actual, expected)
            )
        return actual == expected

    def _renforge_screenshot_guard_matches(expected, data):
        """Whether ``expected`` names the capture ``data``, and the capture's SHA-256.

        ``expected`` is a hash, base64 PNG or bytes, or a dict holding one:
        ``sha256`` first, then ``hash``, ``frame_id``, ``id`` and ``base64``.
        An observation frame descriptor is matched by its ``frame_id`` (the
        SHA-256 of its capture) alone, so a ``sha256`` added to it from
        another frame cannot pass for it.
        """
        digest = hashlib.sha256(data).hexdigest()
        if _renforge_runtime.interaction.is_frame_descriptor(expected):
            expected = expected.get("frame_id")
        elif isinstance(expected, builtins.dict):
            expected = expected.get(
                "sha256",
                expected.get(
                    "hash",
                    expected.get("frame_id", expected.get("id", expected.get("base64"))),
                ),
            )
        if isinstance(expected, bytes):
            return expected == data, digest
        if not isinstance(expected, str) or not expected.strip():
            return False, digest
        value = expected.strip()
        if value.casefold().startswith("sha256:"):
            value = value.split(":", 1)[1].strip()
        if value.casefold() == digest.casefold():
            return True, digest
        try:
            decoded = base64.b64decode(value, validate=True)
        except Exception:
            decoded = None
        return decoded == data, digest

    def _renforge_png_dimensions(data):
        if not isinstance(data, bytes) or len(data) < 24:
            return None, None
        if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
            return None, None
        try:
            return struct.unpack(">II", data[16:24])
        except Exception:
            return None, None

    def _renforge_to_logical_coordinates(x, y, coordinate_space, frame_data=None, descriptor=None):
        """Convert screenshot pixels to logical coordinates (click_at, hit_test, send_input scroll).

        A point outside the screenshot is refused; one on its far edge maps
        to the last logical pixel. With an observation frame ``descriptor``
        the pixels are those of the image observe delivered (which may be
        scaled down), not of a fresh capture.
        """
        if coordinate_space == "logical":
            return x, y, frame_data, None
        if coordinate_space != "screenshot":
            return x, y, frame_data, "coordinate_space must be logical or screenshot"
        if frame_data is None:
            frame_data = renpy.screenshot_to_bytes(None)
        pixel_width, pixel_height = _renforge_png_dimensions(frame_data)
        logical_width = getattr(renpy.config, "screen_width", None)
        logical_height = getattr(renpy.config, "screen_height", None)
        if not pixel_width or not pixel_height or not logical_width or not logical_height:
            return x, y, frame_data, "screenshot coordinate space is unavailable"
        if descriptor is not None:
            pixel_width, pixel_height = descriptor["width"], descriptor["height"]
        if not (0 <= x < pixel_width and 0 <= y < pixel_height):
            return x, y, frame_data, "point is outside the screenshot"
        x = int(round(x * float(logical_width) / float(pixel_width)))
        y = int(round(y * float(logical_height) / float(pixel_height)))
        x, y = min(x, logical_width - 1), min(y, logical_height - 1)
        return x, y, frame_data, None

    def _renforge_h_click_at(payload):
        """Click the point (``x``, ``y``) through the shared pointer path.

        Coordinates may be fractional; they are rounded after any screenshot
        conversion. ``expected_state`` and ``expected_screenshot`` /
        ``expected_frame_id`` guard the click. ``expected_frame_id`` may be
        an observation's ``frame`` descriptor: it is checked against this
        session and the current capture's size, and screenshot coordinates
        then refer to the image observe delivered.
        """
        payload = payload or {}
        try:
            raw_x, raw_y = payload.get("x"), payload.get("y")
            if isinstance(raw_x, bool) or isinstance(raw_y, bool):
                raise ValueError
            x, y = float(raw_x), float(raw_y)
            if not math.isfinite(x) or not math.isfinite(y):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            return {"ok": False, "error": "click_at requires numeric x and y"}
        if x < 0 or y < 0:
            return {"ok": False, "error": "click_at coordinates must be non-negative"}

        coordinate_space = str(payload.get("coordinate_space", "logical") or "logical").casefold()
        if coordinate_space not in ("logical", "screenshot"):
            return {"ok": False, "error": "coordinate_space must be logical or screenshot"}

        expected_state = payload.get("expected_state")
        if expected_state is not None:
            state = _renforge_h_get_state({})
            if not _renforge_state_matches(state, expected_state):
                return {"ok": False, "error": "expected_state guard failed", "state": state}

        expected_screenshot = payload.get("expected_screenshot") or payload.get("expected_frame_id")
        screenshot_digest = None
        frame_data = None
        # A dict with any delivered-image field (session_id, original_*,
        # logical_*, scaled) is a descriptor and is validated whole, even with
        # a field missing; any other dict (sha256, frame_id, id or base64,
        # with or without a width) is a hash guard.
        descriptor = (expected_screenshot if isinstance(expected_screenshot, builtins.dict)
                      and _renforge_runtime.interaction.is_frame_descriptor(expected_screenshot)
                      else None)
        if expected_screenshot not in (None, ""):
            frame_data = renpy.screenshot_to_bytes(None)
            if descriptor is not None:
                error = _renforge_runtime.interaction.validate_frame(
                    descriptor, session_id=_renforge_runtime.bridge.session_id,
                    logical_size=(renpy.config.screen_width, renpy.config.screen_height),
                    source_size=_renforge_png_dimensions(frame_data))
                if error:
                    return {"ok": False, "error": error}
            matches, screenshot_digest = _renforge_screenshot_guard_matches(expected_screenshot, frame_data)
            if not matches:
                return {
                    "ok": False,
                    "error": "expected_screenshot guard failed",
                    "sha256": screenshot_digest,
                }

        x, y, frame_data, coordinate_error = _renforge_to_logical_coordinates(
            x, y, coordinate_space, frame_data, descriptor
        )
        if coordinate_error is not None:
            return {"ok": False, "error": coordinate_error}
        x, y = int(round(x)), int(round(y))

        pending_end_interaction = None
        try:
            _renforge_click_pointer(x, y)
        except Exception as exc:
            if not _renforge_is_end_interaction(exc):
                raise
            pending_end_interaction = exc
        result = {"ok": True, "x": x, "y": y, "coordinate_space": coordinate_space}
        if screenshot_digest is not None:
            result["sha256"] = screenshot_digest
        if pending_end_interaction is not None:
            setattr(pending_end_interaction, "renforge_result", result)
            raise pending_end_interaction
        return result

    def _renforge_h_get_displayable_bounds(payload):
        # Report where a shown image tag was actually rendered, in Ren'Py
        # logical coordinates. This closes the pixel-perfect loop: instead of
        # eyeballing a sprite on a screenshot, a caller can measure its real
        # position and size after a show/reposition.
        payload = payload or {}
        tag = payload.get("tag")
        if not tag:
            return {"ok": False, "error": "get_displayable_bounds requires a tag"}
        tag = str(tag)
        layer = payload.get("layer")
        layer = str(layer) if layer else None
        get_bounds = getattr(renpy, "get_image_bounds", None)
        if not callable(get_bounds):
            return {"ok": False, "error": "renpy.get_image_bounds is unavailable"}
        try:
            if layer:
                bounds = get_bounds(tag, layer=layer)
            else:
                bounds = get_bounds(tag)
        except Exception as exc:
            return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        try:
            showing = list(renpy.get_showing_tags(layer)) if layer else list(renpy.get_showing_tags())
        except Exception:
            showing = []
        if not bounds:
            return {
                "ok": False,
                "error": "tag %r is not showing" % tag,
                "tag": tag,
                "showing": False,
                "showing_tags": showing,
            }
        x, y, w, h = bounds
        x, y, w, h = int(x), int(y), int(w), int(h)
        result = {
            "ok": True,
            "tag": tag,
            "showing": True,
            "bounds": {"x": x, "y": y, "width": w, "height": h},
            "center": {"x": x + w // 2, "y": y + h // 2},
            "coordinate_space": "logical",
        }
        if layer:
            result["layer"] = layer
        screen_width = getattr(renpy.config, "screen_width", None)
        screen_height = getattr(renpy.config, "screen_height", None)
        if screen_width and screen_height:
            result["screen"] = {"width": int(screen_width), "height": int(screen_height)}
        return result

    _RENFORGE_POSITION_FIELDS = (
        "xpos", "ypos", "xanchor", "yanchor",
        "xalign", "yalign", "xoffset", "yoffset",
        "zoom", "rotate",
    )

    def _renforge_h_show_displayable(payload):
        # Reposition an already-showing image tag at runtime and return where it
        # landed. This turns "edit .rpy, relaunch, look, guess the offset" into
        # an interactive loop: converge on live coordinates, then write the
        # final values into the script. The tag keeps its current attributes,
        # so `show eileen happy` stays happy after a nudge.
        payload = payload or {}
        tag = payload.get("tag")
        if not tag:
            return {"ok": False, "error": "position_element requires a tag"}
        tag = str(tag)
        layer = payload.get("layer")
        layer = str(layer) if layer else None

        transform_kwargs = {}
        for field in _RENFORGE_POSITION_FIELDS:
            value = payload.get(field)
            if value is None:
                continue
            # Preserve int vs float: Ren'Py reads an int position as absolute
            # pixels and a float as a fraction of the screen (xpos 600 == 600px,
            # xpos 0.5 == halfway). Coercing to float would turn "600 pixels"
            # into 600x the screen width.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return {"ok": False, "error": "%s must be a number" % field}
            transform_kwargs[field] = value
        if not transform_kwargs:
            return {"ok": False, "error": "position_element requires at least one placement field"}

        try:
            showing = list(renpy.get_showing_tags(layer)) if layer else list(renpy.get_showing_tags())
        except Exception:
            showing = []
        if tag not in showing:
            return {
                "ok": False,
                "error": "tag %r is not showing; show it first" % tag,
                "tag": tag,
                "showing_tags": showing,
            }

        transform_cls = getattr(renpy.store, "Transform", None)
        if transform_cls is None:
            return {"ok": False, "error": "Transform is unavailable in the store"}
        show = getattr(renpy, "show", None)
        if not callable(show):
            return {"ok": False, "error": "renpy.show is unavailable"}
        try:
            transform = transform_cls(**transform_kwargs)
            if layer:
                show(tag, at_list=[transform], layer=layer)
            else:
                show(tag, at_list=[transform])
        except Exception as exc:
            return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}

        # get_image_bounds reads the last drawn frame; force a render so the
        # reported bounds reflect the show we just applied rather than the
        # previous position.
        restart = getattr(renpy, "restart_interaction", None)
        if callable(restart):
            try:
                restart()
            except Exception:
                pass
        try:
            renpy.screenshot_to_bytes(None)
        except Exception:
            pass

        result = _renforge_h_get_displayable_bounds({"tag": tag, "layer": layer})
        result["applied"] = transform_kwargs
        return result

    def _renforge_h_select_choice(payload):
        """Choose one listed control with text, by ``text`` or by ``index``.

        Text matches exactly (ignoring case) first, then as a substring; an
        index counts the controls that have text. When text matches several
        controls, an index given with it picks among them. More than one match
        is otherwise refused as ambiguous, and a disabled or covered control, or one with
        neither an action to run nor a point to click, is refused.
        When the caller sends interaction/session/observation ids, a stale
        observation is refused. A semantic control with a click operation (a
        menu item, a known action) runs its action; anything else is clicked
        at its center.
        """
        payload = payload or {}
        raw, pairs = _renforge_observe_raw(False, with_pairs=True, include_readout=False)
        contract = _renforge_runtime.interaction
        if any(payload.get(key) is not None for key in ("interaction", "session_id", "observation_id")):
            refusal = contract.guard_identity(raw, payload.get("interaction", raw["interaction"]),
                session_id=payload.get("session_id"), observation_id=payload.get("observation_id"))
            if refusal:
                return {"ok": False, "error": refusal, "observation": raw}
        choices = [(focus, record) for focus, record in pairs if record.get("text")]
        matches = []
        text, index = payload.get("text"), payload.get("index")
        if text is not None:
            needle = str(text).casefold()
            matches = [(focus, record) for focus, record in choices if record["text"].casefold() == needle]
            if not matches:
                matches = [(focus, record) for focus, record in choices if needle in record["text"].casefold()]
        elif isinstance(index, builtins.int) and not isinstance(index, bool) and 0 <= index < len(choices):
            matches = [choices[index]]
        if not matches:
            return {"ok": False, "error": "no choice matching %r/%r" % (text, index)}
        if (len(matches) > 1 and isinstance(index, builtins.int) and not isinstance(index, bool)
                and 0 <= index < len(choices)):
            # Text with the listed index (the dashboard sends both): the index
            # picks among controls with that text; on its own text stays ambiguous.
            picked = choices[index][1]
            matches = [match for match in matches if match[1] is picked] or matches
        if len(matches) != 1:
            return {"ok": False, "error": "ambiguous choice; provide its listed index", "matches": [record["text"] for _focus, record in matches]}
        focus, record = matches[0]
        if not record.get("enabled", True):
            return {"ok": False, "error": "disabled"}
        if record.get("covered") or record.get("clickable") is False:
            return {"ok": False, "error": "covered"}
        # The same rule as click_element: only a semantic control with a
        # click operation runs its action.
        runs_action = bool(record.get("semantic")) and "click" in record.get("operations", ())
        if not runs_action and not _renforge_has_pointer_target(focus, record):
            # Neither an action to run nor a point to click (a clipped entry
            # of a screen that is not a menu).
            return {"ok": False, "error": "no pointer target"}
        result = {"ok": True, "text": record["text"], "id": record["id"], "interaction": raw["interaction"]}
        try:
            if runs_action:
                refusal = contract.guard_identity(raw, raw["interaction"])
                if refusal:
                    return {"ok": False, "error": refusal, "observation": raw}
                if not _renforge_invoke_focus_action(focus):
                    return {"ok": False, "error": "unsupported"}
                result["via"] = "action"
            else:
                x, y = _renforge_click_focus(focus, record)
                result.update(x=x, y=y, via="pointer")
        except BaseException as exc:
            # Ren'Py 8.5's rollback, load and restart signals are BaseException.
            if not _renforge_is_script_control_flow(exc):
                raise
            result["via"] = "action" if runs_action else "pointer"
            pointer = getattr(exc, "renforge_pointer", None)
            if pointer:
                result.update(x=pointer[0], y=pointer[1])
            setattr(exc, "renforge_result", result)
            raise
        return result

    # Scene inspection shares control discovery and completed render geometry.
    _RENFORGE_SCENE_MAX_NODES = 4000
    # observe: controls listed (and menu entries read), scene nodes walked,
    # and custom event handlers reported as input candidates.
    _RENFORGE_CONTROL_MAX_CONTROLS = 400
    _RENFORGE_CONTROL_MAX_NODES = 5000
    _RENFORGE_CONTROL_MAX_CANDIDATES = 64
    _RENFORGE_SCENE_MAX_DEPTH = 48
    _RENFORGE_SCENE_MAX_TEXT_CHARS = 4096
    _RENFORGE_SCENE_MAX_ID_CHARS = 256
    _RENFORGE_SCENE_SEMANTIC_TYPES = ("image", "text", "button", "bar", "input", "imagemap", "hotspot")
    # Only these node types can wrap a text displayable worth measuring.
    _RENFORGE_SCENE_OVERFLOW_TYPES = ("text", "button", "input")
    _RENFORGE_SCENE_OVERFLOW_SEARCH_DEPTH = 4
    _RENFORGE_SCENE_OVERFLOW_SEARCH_LIMIT = 16
    _RENFORGE_SCENE_OVERFLOW_BASIS = (
        "unwrapped text width and rendered wrapped height vs effective pixel maximum"
    )
    def _renforge_scene_string(value, max_chars):
        if value is None:
            return None
        try:
            text = str(value)
        except Exception:
            return None
        return text[:max_chars] + ("…" if len(text) > max_chars else "")



    def _renforge_scene_window():
        w = getattr(renpy.config, "screen_width", 0) or 0
        h = getattr(renpy.config, "screen_height", 0) or 0
        return int(w), int(h)

    def _renforge_scene_type(d):
        try:
            if isinstance(d, renpy.text.text.Text):
                return "text"
        except Exception:
            pass
        name = getattr(getattr(d, "__class__", None), "__name__", "") or ""
        lowered = name.casefold()
        for marker, node_type in (
            ("imagebutton", "button"), ("textbutton", "button"), ("button", "button"),
            ("imagemap", "imagemap"), ("bar", "bar"), ("input", "input"),
            ("text", "text"), ("frame", "container"), ("window", "container"),
            ("viewport", "container"), ("vbox", "container"), ("hbox", "container"),
            ("fixed", "container"), ("grid", "container"), ("side", "container"),
            ("multibox", "container"), ("screen", "container"),
            ("solid", "image"), ("image", "image"), ("transform", "image"),
        ):
            if marker in lowered:
                return node_type
        return name or "other"

    def _renforge_scene_text(d, max_chars):
        """The text a displayable shows, truncated for scene_tree."""
        return _renforge_scene_string(_renforge_control_text_string(d, max_chars=None), max_chars)

    def _renforge_scene_node(node_id, node_type, layer, screen, geometry, text=None, action=None, enabled=None):
        """Build one scene_tree node from its id, type, layer, screen, and completed-render geometry."""
        node = {
            "id": node_id,
            "type": node_type,
            "layer": layer,
            "screen": screen,
            "visible": True,
            "coordinate_space": "logical",
        }
        node.update(geometry)
        bounds = geometry["bounds"]
        node["bounds_available"] = bounds is not None
        node["center"] = _renforge_bounds_center(bounds)
        if text is not None:
            node["text"] = text
        if action is not None:
            node["action"] = action
        if enabled is not None:
            node["enabled"] = enabled
        return node

    def _renforge_color_hex(color):
        try:
            if isinstance(color, str):
                return color
            if isinstance(color, (tuple, list)) and len(color) >= 3:
                return "#%02X%02X%02X" % (int(color[0]), int(color[1]), int(color[2]))
        except Exception:
            pass
        return str(color)[:24]

    def _renforge_scene_style(d):
        style = getattr(d, "style", None)
        if style is None:
            return None
        out = {}
        color = getattr(style, "color", None)
        if color is not None:
            out["color"] = _renforge_color_hex(color)
        size = getattr(style, "size", None)
        if isinstance(size, int):
            out["size"] = size
        font = getattr(style, "font", None)
        if font:
            out["font"] = str(font)[:60]
        bg = getattr(style, "background", None)
        if bg is not None:
            out["background"] = str(bg)[:60]
        for attr_name in ("xmaximum", "ymaximum"):
            value = getattr(style, attr_name, None)
            if isinstance(value, int) and not isinstance(value, bool):
                out[attr_name] = value
        return out or None

    def _renforge_scene_text_subject(d, depth=0, seen=None):
        # Buttons and inputs wrap the displayable that actually draws text.
        # Search a few levels down, without following cycles. The first text
        # child is the subject; controls normally expose one label, and picking
        # a "largest" child would guess at intent.
        if d is None:
            return None
        if seen is None:
            seen = set()
        if id(d) in seen:
            return None
        seen.add(id(d))
        if _renforge_scene_type(d) == "text":
            return d
        if depth >= _RENFORGE_SCENE_OVERFLOW_SEARCH_DEPTH:
            return None
        candidates = []
        try:
            children = getattr(d, "children", None)
        except Exception:
            children = None
        if children:
            try:
                for index, child in enumerate(children):
                    if index >= _RENFORGE_SCENE_OVERFLOW_SEARCH_LIMIT:
                        break
                    candidates.append(child)
            except Exception:
                pass
        else:
            try:
                child = getattr(d, "child", None)
            except Exception:
                child = None
            if child is not None:
                candidates.append(child)
        get_child = getattr(d, "get_child", None)
        if callable(get_child):
            try:
                child = get_child()
            except Exception:
                child = None
            if child is not None:
                candidates.append(child)
        for child in candidates:
            subject = _renforge_scene_text_subject(child, depth + 1, seen)
            if subject is not None:
                return subject
        return None

    def _renforge_scene_text_size(subject, width, height):
        try:
            size_fn = getattr(subject, "size", None)
            if callable(size_fn):
                measured = size_fn(width, height, 0, 0)
            else:
                render_for_size = getattr(getattr(renpy.display, "render", None), "render_for_size", None)
                if not callable(render_for_size):
                    return None, "no size or render API"
                surf = render_for_size(subject, width, height, 0, 0)
                measured = (getattr(surf, "width", None), getattr(surf, "height", None))
            return {"width": int(measured[0]), "height": int(measured[1])}, None
        except Exception as exc:
            return None, "size measurement failed: %s" % exc

    def _renforge_scene_pixel_maximum(value):
        # Ren'Py treats an int maximum as a pixel ceiling and a float maximum
        # as a fraction of the parent's size. Only the int form is comparable.
        if isinstance(value, int) and not isinstance(value, bool):
            return int(value)
        return None

    def _renforge_scene_constraint_value(value):
        if value is None or isinstance(value, (bool, int, float)):
            return value
        try:
            return str(value)[:40]
        except Exception:
            return None

    def _renforge_scene_style_value(style, attr_name):
        if style is None:
            return None
        try:
            return getattr(style, attr_name, None)
        except Exception:
            return None

    def _renforge_scene_spacing(style, suffix):
        # Padding and margins only narrow the inner box when declared in
        # pixels; relative or unknown values are skipped rather than guessed.
        spacing = {}
        for side in ("left", "right", "top", "bottom"):
            value = _renforge_scene_style_value(style, side + "_" + suffix)
            if isinstance(value, int) and not isinstance(value, bool):
                spacing[side] = value
        return spacing

    def _renforge_scene_overflow_unavailable(reason, natural=None, constraints=None):
        verdict = {
            "available": False,
            "reason": reason,
            "overflow": None,
            "overflow_px": None,
        }
        if natural is not None:
            verdict["natural"] = natural
        if constraints is not None:
            verdict["constraints"] = constraints
        return verdict

    def _renforge_scene_overflow(d):
        subject = _renforge_scene_text_subject(d)
        if subject is None:
            return _renforge_scene_overflow_unavailable("no text subject")
        subject_style = getattr(subject, "style", None)
        if _renforge_scene_style_value(subject_style, "vertical") is True:
            # Text.size lays vertical text out horizontally, so a verdict
            # built from it would report the overflow on the wrong axis.
            return _renforge_scene_overflow_unavailable("vertical text is not measured")
        host_style = getattr(d, "style", None)
        host_is_subject = d is subject
        natural, error = _renforge_scene_text_size(subject, 1000000, 1000000)
        if natural is None:
            return _renforge_scene_overflow_unavailable(error)
        constraints = {}
        maximum_source = {}
        padding = _renforge_scene_spacing(host_style, "padding")
        margin = _renforge_scene_spacing(host_style, "margin")
        effective = {}
        for axis, attr_name, sides in (
            ("x", "xmaximum", ("left", "right")),
            ("y", "ymaximum", ("top", "bottom")),
        ):
            host_value = _renforge_scene_style_value(host_style, attr_name)
            subject_value = _renforge_scene_style_value(subject_style, attr_name)
            constraints["host_" + attr_name] = _renforge_scene_constraint_value(host_value)
            constraints["subject_" + attr_name] = _renforge_scene_constraint_value(subject_value)
            host_ceiling = _renforge_scene_pixel_maximum(host_value)
            if host_ceiling is not None and not host_is_subject:
                # Only the host box carries padding and margins, and they
                # narrow its inner box. The subject text maximum is already
                # expressed in the text's own layout, so it is used as written.
                for side in sides:
                    host_ceiling -= padding.get(side, 0) + margin.get(side, 0)
                host_ceiling = max(0, host_ceiling)
            # Ren'Py applies the host and the subject maximums together, so the
            # effective ceiling is the tighter of the two. When the host is the
            # subject both readings collapse into one and the same constraint.
            candidates = []
            if host_ceiling is not None:
                candidates.append(("host", host_ceiling))
            if not host_is_subject:
                subject_ceiling = _renforge_scene_pixel_maximum(subject_value)
                if subject_ceiling is not None:
                    candidates.append(("subject", subject_ceiling))
            ceiling = None
            for _, candidate in candidates:
                ceiling = candidate if ceiling is None else min(ceiling, candidate)
            if not candidates:
                source = None
            elif len(candidates) == 1:
                source = candidates[0][0]
            else:
                source = "both"
            effective[axis] = ceiling
            maximum_source[axis] = source
        constraints["effective_xmaximum"] = effective["x"]
        constraints["effective_ymaximum"] = effective["y"]
        constraints["maximum_source"] = maximum_source
        if not host_is_subject:
            constraints["padding"] = padding
            constraints["margin"] = margin
        if effective["x"] is None and effective["y"] is None:
            return _renforge_scene_overflow_unavailable(
                "no absolute maximum declared", natural, constraints
            )
        if effective["x"] is None:
            # Without an absolute width the real wrap width is unknown; the
            # unwrapped height cannot prove that the text fits vertically.
            return _renforge_scene_overflow_unavailable(
                "no absolute x maximum; wrapped height unknown", natural, constraints
            )
        rendered, error = _renforge_scene_text_size(subject, effective["x"], 1000000)
        if rendered is None:
            return _renforge_scene_overflow_unavailable(error, natural, constraints)
        axes = {"x": max(0, natural["width"] - effective["x"]), "y": None}
        if effective["y"] is not None:
            axes["y"] = max(0, rendered["height"] - effective["y"])
        # x records how far the text must wrap; y records actual vertical
        # clipping. A paragraph that wraps but still fits is not an overflow.
        overflow = None if axes["y"] is None else axes["y"] > 0
        return {
            "available": True,
            "complete": effective["y"] is not None,
            "unmeasured_axes": [] if effective["y"] is not None else ["y"],
            "overflow": overflow,
            "overflow_axes": axes,
            "overflow_px": axes["y"],
            "wrapped": {"x": axes["x"] > 0, "y": overflow is True},
            "natural": natural,
            "rendered": rendered,
            "constraints": constraints,
            "basis": _RENFORGE_SCENE_OVERFLOW_BASIS,
        }

    def _renforge_scene_finalize(nodes, include):
        want_style = "style" in include
        want_overflow = "overflow" in include
        for node in nodes:
            d = node.pop("_d", None)
            if d is None:
                continue
            if want_style:
                style = _renforge_scene_style(d)
                if style:
                    node["style"] = style
            if want_overflow and node.get("type") in _RENFORGE_SCENE_OVERFLOW_TYPES:
                node["overflow"] = _renforge_scene_overflow(d)

    def _renforge_scene_descend_children(d, layer, screen, zorder, seen, out, counters, depth):
        """Walk the child or children of ``d`` for scene_tree, within the depth limit."""
        children = getattr(d, "children", None)
        if not children:
            child = getattr(d, "child", None)
            if child is None:
                return
            if depth >= counters["_max_depth"]:
                counters["_omitted_max_depth"] += 1
                return
            _renforge_scene_descend(child, layer, screen, zorder, seen, out, counters, depth + 1)
            return
        if depth >= counters["_max_depth"]:
            counters["_omitted_max_depth"] += len(children)
            return
        for child in children:
            if len(out) >= counters["_max_nodes"]:
                counters["_omitted_max_nodes"] += 1
                break
            _renforge_scene_descend(child, layer, screen, zorder, seen, out, counters, depth + 1)

    def _renforge_scene_descend(d, layer, screen, zorder, seen, out, counters, depth):
        """Add ``d`` and its descendants to scene_tree's ``out`` nodes, within the node and depth limits."""
        if len(out) >= counters["_max_nodes"]:
            counters["_omitted_max_nodes"] += 1
            return
        if d is None or id(d) in seen:
            return
        seen.add(id(d))
        node_type = _renforge_scene_type(d)
        key = (layer, screen or "", node_type)
        ordinal = counters.get(key, 0)
        counters[key] = ordinal + 1
        screen_id = _renforge_scene_string(screen, _RENFORGE_SCENE_MAX_ID_CHARS)
        if screen_id:
            node_id = "%s/%s.%s#%d" % (layer, screen_id, node_type, ordinal)
        else:
            node_id = "%s/%s#%d" % (layer, node_type, ordinal)
        type_filter = counters["_flt_types"]
        eligible = (
            (node_type.casefold() in type_filter)
            if type_filter is not None
            else _renforge_scene_detail_ok(node_type, counters["_detail"])
        )
        eligible = eligible and (
            counters["_flt_layers"] is None or layer in counters["_flt_layers"]
        )
        text = (_renforge_scene_text(d, counters["_max_text_chars"])
                if eligible and node_type == "text" else None)
        geometry = _renforge_widget_geometry(d, counters["_inventory"])
        node = _renforge_scene_node(node_id, node_type, layer, screen, geometry, text=text)
        node["zorder"] = zorder
        node["occurrences"] = counters["_inventory"]["geometry"]["occurrences"].get(id(d), [])
        node["_d"] = d
        out.append(node)
        _renforge_scene_descend_children(d, layer, screen, zorder, seen, out, counters, depth)

    def _renforge_scene_unique_ids(nodes, max_text_chars):
        used = set()
        for node in nodes:
            node.setdefault("_raw_type", node.get("type"))
            node.setdefault("_raw_layer", node.get("layer"))
            node.setdefault("_raw_screen", node.get("screen"))
            for key in ("text", "screen", "action", "tag", "layer", "type"):
                if node.get(key) is not None:
                    node[key] = _renforge_scene_string(node[key], max_text_chars)
            base = _renforge_scene_string(
                node.get("id") or "node",
                _RENFORGE_SCENE_MAX_ID_CHARS,
            )
            candidate = base
            suffix_number = 2
            while candidate in used:
                suffix = "#%d" % suffix_number
                candidate = base[:max(1, _RENFORGE_SCENE_MAX_ID_CHARS - len(suffix))] + suffix
                suffix_number += 1
            node["id"] = candidate
            used.add(candidate)


    def _renforge_scene_detail_ok(node_type, detail):
        if detail == "raw":
            return True
        if detail == "layout":
            return node_type in _RENFORGE_SCENE_SEMANTIC_TYPES or node_type == "container"
        return node_type in _RENFORGE_SCENE_SEMANTIC_TYPES

    def _renforge_scene_limit(payload, name, default, minimum):
        try:
            requested = int(payload.get(name, default))
        except Exception:
            requested = default
        return min(default, max(minimum, requested))


    def _renforge_h_scene_tree(payload):
        """The scene as nodes: controls first, then each layer's displayables.

        Filters (layers, types, screen, ids), detail level and the max_depth,
        max_nodes and max_text_chars limits come from the payload; what the
        limits cut is counted under ``omitted``.
        """
        payload = payload or {}
        detail = str(payload.get("detail") or "semantic").casefold()
        if detail not in ("semantic", "layout", "raw"):
            detail = "semantic"
        flt_layers = payload.get("layers")
        flt_layers = set(str(x) for x in flt_layers) if flt_layers else None
        flt_types = payload.get("types")
        flt_types = set(str(x).casefold() for x in flt_types) if flt_types else None
        flt_screen = payload.get("screen")
        flt_screen = str(flt_screen) if flt_screen else None
        flt_ids = payload.get("ids")
        flt_ids = set(str(x) for x in flt_ids) if flt_ids else None
        include = payload.get("include")
        include = set(str(x).casefold() for x in include) if include else set()

        max_depth = _renforge_scene_limit(payload, "max_depth", _RENFORGE_SCENE_MAX_DEPTH, 0)
        max_nodes = _renforge_scene_limit(payload, "max_nodes", _RENFORGE_SCENE_MAX_NODES, 1)
        max_text_chars = _renforge_scene_limit(
            payload, "max_text_chars", _RENFORGE_SCENE_MAX_TEXT_CHARS, 16
        )
        width, height = _renforge_scene_window()
        seen = set()
        nodes = []
        counters = {
            "_max_depth": max_depth,
            "_max_nodes": max_nodes,
            "_max_text_chars": max_text_chars,
            "_detail": detail,
            "_flt_layers": flt_layers,
            "_flt_types": flt_types,
            "_flt_screen": flt_screen,
            "_flt_ids": flt_ids,
            "_omitted_max_depth": 0,
            "_omitted_max_nodes": 0,
        }

        inventory = _renforge_scene_inventory()
        counters["_inventory"] = inventory
        # Controls and other nodes share the same completed frame geometry.
        # Input candidates are judged against every control, not only the
        # ones max_nodes leaves room to list.
        try:
            controls = _renforge_focusable_elements(None, max_text_chars, inventory)
        except Exception:
            controls = []
        focusables = controls[:max_nodes + 1]
        if len(focusables) > max_nodes:
            counters["_omitted_max_nodes"] += len(focusables) - max_nodes
            for _focus, element in focusables[:max_nodes]:
                element["covered"] = None
                element["clickable"] = None
                element["coverage_reason"] = "max_nodes"
            focusables = focusables[:max_nodes]
        for focus, element in focusables:
            if len(nodes) >= max_nodes:
                counters["_omitted_max_nodes"] += len(focusables) - len(nodes)
                break
            widget = getattr(focus, "widget", None)
            if widget is not None:
                seen.add(id(widget))
            node = dict(element)
            node.setdefault("layer", "screens")
            node["bounds_available"] = node.get("bounds") is not None
            node.pop("index", None)
            node.pop("role", None)
            node["_d"] = widget
            nodes.append(node)

        # Every layer's top-level displayables, with real logical bounds.
        try:
            sl = renpy.game.context().scene_lists
        except Exception:
            sl = None
        if sl is not None:
            layer_map = getattr(sl, "layers", {}) or {}
            try:
                ordered = list(getattr(renpy.display.scenelists, "ordered_layers", None) or renpy.config.layers)
            except Exception:
                ordered = list(layer_map.keys())
            layer_names = [l for l in ordered if l in layer_map] + [l for l in layer_map if l not in ordered]
            layer_counts = {}
            limit_hit = False
            for layer in layer_names:
                if limit_hit:
                    break
                for sle in layer_map.get(layer, []):
                    if len(nodes) >= max_nodes:
                        counters["_omitted_max_nodes"] += 1
                        limit_hit = True
                        break
                    d = getattr(sle, "displayable", None)
                    if d is None or id(d) in seen:
                        continue
                    seen.add(id(d))
                    geometry = _renforge_widget_geometry(d, inventory)
                    node_type = _renforge_scene_type(d)
                    tag = getattr(sle, "tag", None)
                    tag_text = _renforge_scene_string(tag, max_text_chars)
                    tag_id = _renforge_scene_string(tag, _RENFORGE_SCENE_MAX_ID_CHARS)
                    screen_name = None
                    sn = getattr(d, "screen_name", None)
                    if isinstance(sn, (tuple, list)) and sn:
                        screen_name = str(sn[0])
                    elif sn:
                        screen_name = str(sn)
                    elif layer == "screens" and tag:
                        screen_name = str(tag)
                    if tag:
                        node_id = "%s/%s" % (layer, tag_id)
                    else:
                        idx = layer_counts.get((layer, node_type), 0)
                        layer_counts[(layer, node_type)] = idx + 1
                        node_id = "%s/%s#%d" % (layer, node_type, idx)
                    text = (
                        _renforge_scene_text(d, max_text_chars)
                        if node_type == "text"
                        else None
                    )
                    node = _renforge_scene_node(node_id, node_type, layer, screen_name, geometry, text=text)
                    node["zorder"] = int(getattr(sle, "zorder", 0) or 0)
                    if tag:
                        node["tag"] = tag_text
                    node["occurrences"] = inventory["geometry"]["occurrences"].get(id(d), [])
                    node["_d"] = d
                    nodes.append(node)
                    _renforge_scene_descend_children(d, layer, screen_name, node["zorder"], seen, nodes, counters, 0)

        input_candidates, _unclassified = _renforge_input_candidates(inventory, controls)
        _renforge_scene_unique_ids(nodes, max_text_chars)
        _renforge_scene_finalize(nodes, include)

        perceived_by_type = {}
        perceived_by_layer = {}
        for n in nodes:
            perceived_by_type[n["type"]] = perceived_by_type.get(n["type"], 0) + 1
            lk = n.get("layer") or "?"
            perceived_by_layer[lk] = perceived_by_layer.get(lk, 0) + 1

        returned = []
        for n in nodes:
            raw_type = n.get("_raw_type")
            raw_layer = n.get("_raw_layer")
            raw_screen = n.get("_raw_screen")
            if flt_types is None and not _renforge_scene_detail_ok(raw_type, detail):
                continue
            if flt_layers is not None and raw_layer not in flt_layers:
                continue
            if flt_types is not None and str(raw_type).casefold() not in flt_types:
                continue
            if flt_screen is not None and raw_screen != flt_screen:
                continue
            if flt_ids is not None and (str(n.get("id")) not in flt_ids):
                continue
            returned.append(n)

        ret_by_type = {}
        ret_by_layer = {}
        for n in returned:
            ret_by_type[n["type"]] = ret_by_type.get(n["type"], 0) + 1
            lk = n.get("layer") or "?"
            ret_by_layer[lk] = ret_by_layer.get(lk, 0) + 1
        omit_by_type = {t: perceived_by_type[t] - ret_by_type.get(t, 0)
                        for t in perceived_by_type if perceived_by_type[t] - ret_by_type.get(t, 0) > 0}
        omit_by_layer = {l: perceived_by_layer[l] - ret_by_layer.get(l, 0)
                         for l in perceived_by_layer if perceived_by_layer[l] - ret_by_layer.get(l, 0) > 0}
        for n in nodes:
            n.pop("_raw_type", None)
            n.pop("_raw_layer", None)
            n.pop("_raw_screen", None)
        omit_by_reason = {}
        if counters["_omitted_max_depth"]:
            omit_by_reason["max_depth"] = counters["_omitted_max_depth"]
        if counters["_omitted_max_nodes"]:
            omit_by_reason["max_nodes"] = counters["_omitted_max_nodes"]
        # The control collector's own cap, apart from max_nodes.
        if inventory.get("controls_omitted"):
            omit_by_reason["max_controls"] = inventory["controls_omitted"]
        # Menu entries past the same cap, which the collector did not read.
        if inventory.get("menu_omitted"):
            omit_by_reason["max_menu_entries"] = inventory["menu_omitted"]
        # Items past the cap whose action or caption raised: the count above
        # may be short by up to this many.
        if inventory.get("menu_omitted_unread"):
            omit_by_reason["max_menu_entries_unread"] = inventory["menu_omitted_unread"]

        return {
            "ok": True,
            "coordinate_space": "logical",
            "window": {"width": width, "height": height},
            "detail": detail,
            "nodes": returned,
            "input_candidates": input_candidates,
            "counts": {"perceived": len(nodes), "returned": len(returned)},
            "omitted": {
                "by_type": omit_by_type,
                "by_layer": omit_by_layer,
                "by_reason": omit_by_reason,
            },
            "truncated": bool(omit_by_reason),
            "limits": {
                "max_depth": max_depth,
                "max_nodes": max_nodes,
                "max_text_chars": max_text_chars,
            },
        }

    _RENFORGE_ENGINE_WIDGETS = (("dragdrop", "Drag", "drag"), ("viewport", "Viewport", "viewport"),
                                ("behavior", "Input", "input"), ("behavior", "Bar", "bar"),
                                ("behavior", "Button", "button"))

    def _renforge_engine_role(widget):
        """The role Ren'Py's own widget classes give, subclasses included."""
        display = getattr(renpy, "display", None)
        for module, name, role in _RENFORGE_ENGINE_WIDGETS:
            cls = getattr(getattr(display, module, None), name, None)
            if isinstance(cls, type) and isinstance(widget, cls):
                return role
        return None

    def _renforge_is_engine_widget(widget, name):
        """Whether ``widget`` is Ren'Py's ``name`` widget (Drag, Viewport, Input,
        Bar, Button), a subclass such as VPGrid included.

        A widget whose class has exactly that name also counts, as before, for
        runtimes where the engine class cannot be resolved.
        """
        if widget is None:
            return False
        module = next((module for module, known, _role in _RENFORGE_ENGINE_WIDGETS if known == name), None)
        cls = getattr(getattr(getattr(renpy, "display", None), module, None), name, None) if module else None
        try:
            if isinstance(cls, type) and isinstance(widget, cls):
                return True
            return widget.__class__.__name__ == name
        except Exception:
            return False

    def _renforge_control_role(focus, widget):
        """A widget's role: its engine class first, then its class or focus name for a game's own displayable."""
        # Ren'Py's classes first; names only for displayables that are not
        # the engine's. The shared contract normalizes the role.
        engine_role = _renforge_engine_role(widget) if widget is not None else None
        if engine_role is not None:
            return engine_role
        class_name = ""
        try:
            if widget is not None:
                class_name = widget.__class__.__name__.casefold()
        except Exception:
            class_name = ""
        if "hotspot" in class_name:
            return "hotspot"
        if "imagebutton" in class_name:
            return "imagebutton"
        if "textbutton" in class_name:
            return "textbutton"
        if "slider" in class_name:
            return "slider"
        if "viewport" in class_name:
            return "viewport"
        if class_name.startswith("drag"):
            return "drag"
        if class_name == "input" or (class_name.endswith("input") and "button" not in class_name):
            return "input"
        if class_name == "bar" or class_name.endswith("bar"):
            return "bar"
        return _renforge_focus_type(focus, widget)


    def _renforge_control_normalize_role(role):
        """The shared contract's normalized role for ``role``."""
        return _renforge_runtime.interaction.normalize_role(role)

    def _renforge_control_operations(role):
        """The operations the shared contract gives a control of this normalized role."""
        return _renforge_runtime.interaction.operations_for(role)

    def _renforge_control_is_sequence(value):
        """Whether ``value`` is a plain list or tuple (not only Ren'Py's revertable list)."""
        # `init python` globals bind `list` to Ren'Py's RevertableList. Engine
        # objects such as SayBehavior.dismiss and Transform.children are
        # ordinary lists, and isinstance(..., list) misses them.
        return isinstance(value, (builtins.list, builtins.tuple))


    def _renforge_observe_event_names(value):
        """The event names a SayBehavior listens for (a name or a sequence of names), as a list."""
        if isinstance(value, builtins.str):
            return [value]
        if value is None or isinstance(value, (builtins.dict, builtins.int, bool)):
            return []
        try:
            items = iter(value)
        except TypeError:
            return []
        return [item for item in items if isinstance(item, builtins.str)]

    def _renforge_displayable_filename(node, depth=0):
        """The image file or name a displayable draws, following DynamicImage targets and children."""
        if node is None or depth > 6:
            return None
        filename = getattr(node, "filename", None)
        if isinstance(filename, str) and filename.strip():
            return filename.strip()
        # A DynamicImage's name is its template ("[outfit]_portrait");
        # the image it resolved to is what is drawn.
        if node.__class__.__name__ == "DynamicImage":
            for attr in ("raw_target", "target"):
                resolved = getattr(node, attr, None)
                if resolved is not None and resolved is not node:
                    found = _renforge_displayable_filename(resolved, depth + 1)
                    if found:
                        return found
        name = getattr(node, "name", None)
        if isinstance(name, str) and name.strip() and name not in (
            "image",
            "Image",
            "Transform",
            "default",
        ):
            return name.strip()
        if _renforge_control_is_sequence(name):
            parts = [part for part in name if isinstance(part, str) and part.strip()]
            if parts:
                # An image name is a tag and attributes ("eileen happy"),
                # written as Ren'Py writes it, not a path.
                return " ".join(parts)
        child = getattr(node, "child", None)
        if child is not None and child is not node:
            found = _renforge_displayable_filename(child, depth + 1)
            if found:
                return found
        children = getattr(node, "children", None)
        if _renforge_control_is_sequence(children):
            for child in children:
                found = _renforge_displayable_filename(child, depth + 1)
                if found:
                    return found
        return None


    def _renforge_control_image_name(widget):
        """The idle image name of an image button or hotspot, or None."""
        if widget is None:
            return None
        try:
            class_name = widget.__class__.__name__.casefold()
        except Exception:
            return None
        if "imagebutton" not in class_name and "hotspot" not in class_name:
            return None
        state = getattr(widget, "state_children", None)
        idle = None
        if isinstance(state, builtins.dict):
            idle = state.get("idle_")
            if idle is None:
                idle = state.get("idle")
        if idle is None:
            return None
        return _renforge_displayable_filename(idle)


    def _renforge_control_widget_id(focus, widget, named):
        """A control's ``mcp_id`` or its name among its own screen instance's widgets, or None."""
        for owner in (widget, focus):
            value = getattr(owner, "mcp_id", None)
            if isinstance(value, builtins.str) and value.strip():
                return value.strip()
        candidates = (widget, getattr(widget, "child", None))
        for candidate in candidates:
            if candidate is not None and id(candidate) in named:
                return named[id(candidate)]
        # A focus owner may not be in the scene walk (for example during a
        # screen rebuild). Use that instance, never a default-layer name lookup.
        widgets = getattr(getattr(focus, "screen", None), "widgets", None)
        if isinstance(widgets, builtins.dict):
            for index, (name, candidate) in enumerate(widgets.items()):
                if index >= _RENFORGE_CONTROL_MAX_CONTROLS:
                    break
                if (isinstance(name, builtins.str) and name.strip()
                        and candidate is not None and any(candidate is item for item in candidates)):
                    return name.strip()
        return None


    # Depth 3 still formats a list of If whose true branch is a list of actions.
    # 200 characters keeps a URL or location that differs at the end.
    _RENFORGE_CONTROL_DEPTH = 3
    _RENFORGE_CONTROL_QUOTE_LIMIT = 200
    _RENFORGE_READOUT_LIMIT = _renforge_runtime.interaction.READOUT_LIMIT
    _RENFORGE_READOUT_TEXT_LIMIT = _renforge_runtime.interaction.READOUT_TEXT_LIMIT


    def _renforge_control_quote(value, allow_bool=False):
        """``value`` as a short quoted literal for an action summary, or None."""
        if isinstance(value, bool):
            if not allow_bool:
                return None
            return "True" if value else "False"
        if isinstance(value, builtins.int):
            return str(value)
        if not isinstance(value, builtins.str):
            return None
        text = value.strip()
        if not text:
            return None
        text = text.replace("\\", "\\\\").replace('"', '\\"')
        if len(text) > _RENFORGE_CONTROL_QUOTE_LIMIT:
            text = text[: _RENFORGE_CONTROL_QUOTE_LIMIT - 3] + "..."
        return '"%s"' % text


    def _renforge_control_callable_name(callable_value):
        """A readable name for a callable: its own name, else its class name."""
        if callable_value is None:
            return None
        name = getattr(callable_value, "__name__", None)
        if isinstance(name, builtins.str):
            cleaned = name.strip()
            if cleaned and cleaned.replace("_", "a").isalnum() and not cleaned[0].isdigit():
                return cleaned
        try:
            class_name = callable_value.__class__.__name__
        except Exception:
            return None
        if isinstance(class_name, builtins.str) and class_name and class_name not in (
            "type",
            "builtin_function_or_method",
            "function",
            "method",
        ):
            return class_name
        return None


    def _renforge_control_object_token(value):
        """An object argument as its quoted ``fileName`` or ``name`` field, or None."""
        # An object argument is named by its fileName field, else its name.
        for attr in ("fileName", "name"):
            try:
                field = getattr(value, attr)
            except Exception:
                continue
            quoted = _renforge_control_quote(field)
            if quoted:
                return quoted
        return None


    def _renforge_control_format_function(value, depth):
        """Summarize a Function action as its callable's name and simple arguments."""
        parts = []
        callable_name = _renforge_control_callable_name(getattr(value, "callable", None))
        if callable_name:
            parts.append(callable_name)
        args = getattr(value, "args", ())
        if _renforge_control_is_sequence(args):
            for arg in args:
                token = _renforge_control_quote(arg, allow_bool=True) or _renforge_control_object_token(arg)
                if token:
                    parts.append(token)
        kwargs = getattr(value, "kwargs", None)
        if isinstance(kwargs, builtins.dict):
            names = [key for key in kwargs if isinstance(key, builtins.str)]
            for key in sorted(names):
                item = kwargs[key]
                token = _renforge_control_quote(item, allow_bool=True) or _renforge_control_object_token(item)
                if token:
                    parts.append("%s=%s" % (key, token))
        if not parts:
            return "Function"
        return "Function(%s)" % ", ".join(parts)


    _RENFORGE_MANGLED_NAME = re.compile(r"^_m\d+_\w*?__([A-Za-z]\w*)$")


    def _renforge_control_format_action(value, depth=0):
        """Summarize an action, or a list of actions, as class name and distinguishing field (``ShowMenu("load")``)."""
        # Class name plus the field that tells two buttons apart: ShowMenu("load")
        # versus ShowMenu("preferences"), Start("start"), Jump("chapter_two").
        if value is None or depth > _RENFORGE_CONTROL_DEPTH:
            return None
        if _renforge_control_is_sequence(value):
            labels = []
            for item in value:
                label = _renforge_control_format_action(item, depth + 1)
                if label:
                    labels.append(label)
            if not labels:
                return None
            if len(labels) == 1:
                return labels[0]
            return "; ".join(labels)
        try:
            name = value.__class__.__name__
        except Exception:
            return None
        if not name or name in (
            "list",
            "tuple",
            "dict",
            "object",
            "NoneType",
            "RevertableList",
        ):
            return None
        # Ren'Py's If() returns the chosen action immediately. An object that
        # still holds both branches contributes the true one.
        if name in ("If", "SensitiveIf", "SelectedIf"):
            true_action = getattr(value, "true", None)
            if true_action is None:
                true_action = getattr(value, "expression", None)
            if true_action is not None and not isinstance(
                true_action, (bool, builtins.int, builtins.float, builtins.str)
            ):
                label = _renforge_control_format_action(true_action, depth + 1)
                if label:
                    return label
        if name == "Function":
            return _renforge_control_format_function(value, depth)
        # Ren'Py mangles a class named __X in game/common .rpy files into
        # _m1_<file>__X (MusicRoom.Play's _m1_00musicroom__MusicRoomPlay).
        mangled = _RENFORGE_MANGLED_NAME.match(name)
        if mangled:
            name = mangled.group(1)
        parts = []
        for key in ("screen", "label", "name", "variable", "field", "filename", "url", "page", "slot", "key"):
            try:
                field = getattr(value, key)
            except Exception:
                continue
            quoted = _renforge_control_quote(field)
            if quoted:
                parts.append(quoted)
        for extra_name in ("value", "true_value", "false_value"):
            try:
                extra = getattr(value, extra_name)
            except Exception:
                continue
            quoted = _renforge_control_quote(extra, allow_bool=True)
            if quoted:
                parts.append(quoted)
        if parts:
            return "%s(%s)" % (name, ", ".join(parts))
        return str(name)


    def _renforge_control_action_class(widget):
        """The action summary of a widget's ``action`` or ``clicked`` (a drag's ``dragged`` first)."""
        if widget is None:
            return None
        attrs = ("action", "clicked")
        if _renforge_is_engine_widget(widget, "Drag"):
            attrs = ("dragged", "clicked", "action")
        for attr in attrs:
            value = getattr(widget, attr, None)
            if value is None:
                continue
            label = _renforge_control_format_action(value)
            if label:
                return label
        return None


    def _renforge_control_action_attr(widget, attr):
        """The action summary of one attribute of a widget, or None."""
        if widget is None:
            return None
        value = getattr(widget, attr, None)
        if value is None:
            return None
        return _renforge_control_format_action(value)


    def _renforge_control_action_selected(action, depth):
        """Whether an action reports itself selected (a list: SelectedIf decides, else any selected item), or None."""
        if action is None or depth > _RENFORGE_CONTROL_DEPTH:
            return None
        if _renforge_control_is_sequence(action):
            for item in action:
                try:
                    item_name = item.__class__.__name__
                except Exception:
                    item_name = ""
                if item_name == "SelectedIf":
                    return _renforge_control_action_selected(
                        getattr(item, "expression", None), depth + 1
                    )
            found = None
            for item in action:
                selected = _renforge_control_action_selected(item, depth + 1)
                if selected is True:
                    return True
                if selected is False and found is None:
                    found = False
            return found
        try:
            name = action.__class__.__name__
        except Exception:
            return None
        if name == "SelectedIf":
            return _renforge_control_action_selected(getattr(action, "expression", None), depth + 1)
        getter = getattr(action, "get_selected", None)
        if not callable(getter):
            return None
        try:
            result = getter()
        except Exception:
            return None
        if isinstance(result, bool):
            return result
        return None


    def _renforge_control_selected(widget):
        """Whether a button is selected: its ``selected`` flag, else what its action reports."""
        if widget is None:
            return None
        chosen = getattr(widget, "selected", None)
        if isinstance(chosen, bool):
            return chosen
        action = None
        for attr in ("action", "clicked"):
            value = getattr(widget, attr, None)
            if value is not None:
                action = value
                break
        return _renforge_control_action_selected(action, 0)


    def _renforge_control_number(value):
        """``value`` when it is an int or float (not a bool), else None."""
        if isinstance(value, bool) or not isinstance(value, (builtins.int, builtins.float)):
            return None
        return value


    def _renforge_control_axis(adjustment):
        """An adjustment's value, range, step, and page, or None when it has none."""
        if adjustment is None:
            return None
        value = _renforge_control_number(getattr(adjustment, "value", None))
        span = _renforge_control_number(getattr(adjustment, "range", None))
        step = _renforge_control_number(getattr(adjustment, "step", None))
        page = _renforge_control_number(getattr(adjustment, "page", None))
        if value is None and span is None and step is None and page is None:
            return None
        return {"value": value, "range": span, "step": step, "page": page}


    def _renforge_control_adjustment(widget):
        """A bar's adjustment, or a viewport's x and y adjustments, or None."""
        if widget is None:
            return None
        if _renforge_is_engine_widget(widget, "Viewport"):
            axes = {}
            horizontal = _renforge_control_axis(getattr(widget, "xadjustment", None))
            vertical = _renforge_control_axis(getattr(widget, "yadjustment", None))
            if horizontal is not None:
                axes["x"] = horizontal
            if vertical is not None:
                axes["y"] = vertical
            return axes or None
        return _renforge_control_axis(getattr(widget, "adjustment", None))


    def _renforge_control_drag_name(widget):
        """A Drag's ``drag_name``, or None."""
        if not _renforge_is_engine_widget(widget, "Drag"):
            return None
        name = getattr(widget, "drag_name", None)
        if isinstance(name, builtins.str) and name.strip():
            return name.strip()
        return None


    def _renforge_control_drag_image(widget):
        """The image a Drag's child draws, or None."""
        if not _renforge_is_engine_widget(widget, "Drag"):
            return None
        return _renforge_displayable_filename(getattr(widget, "child", None))


    def _renforge_control_tooltip(widget):
        """A widget's ``tooltip`` text with tags removed, or None."""
        # The `tooltip` property: Ren'Py's own description of a button, often
        # the only words an image-only button has.
        getter = getattr(widget, "_get_tooltip", None)
        try:
            tip = getter() if callable(getter) else None
        except Exception:
            return None
        if not isinstance(tip, builtins.str):
            return None
        return _renforge_strip_say_tags(tip).strip() or None


    def _renforge_control_facts(widget):
        """A widget's tooltip, drag name, alternate and hovered actions, selection, and adjustment."""
        return {
            "tooltip": _renforge_control_tooltip(widget),
            "drag_name": _renforge_control_drag_name(widget),
            "alternate": _renforge_control_action_attr(widget, "alternate"),
            "hovered": _renforge_control_action_attr(widget, "hovered"),
            "selected": _renforge_control_selected(widget),
            "adjustment": _renforge_control_adjustment(widget),
        }


    def _renforge_display_name(who):
        """The name a speaker draws in the say window, or None.

        Character.name is that name; the say callback receives the Character
        object, not the string. A dynamic Character's name is an expression
        (DynamicCharacter("player_name")), resolved the way the engine would
        but without running game code; a name that cannot be read that way is
        None rather than the expression text.
        """
        if who is None:
            return None
        if _renforge_is(who, builtins.str):
            return _renforge_rendered_name(who)
        # Read as fields: a game's Character subclass may make either a property.
        name = _renforge_plain_field(who, "name")[1]
        found, dynamic = _renforge_plain_field(who, "dynamic")
        if found and builtins.type(dynamic) in (bool, builtins.int) and dynamic:
            # Character.__call__ py_evals the name in the default store.
            found, value = _renforge_store_expression(name, characters=False)
            return _renforge_rendered_name(value) if found and _renforge_is(value, builtins.str) else None
        if _renforge_is(name, builtins.str):
            return _renforge_rendered_name(name)
        if name is not None and name is not who:
            nested = _renforge_display_name(name)
            if nested:
                return nested
        # An engine displayable's own text; a game object's reads could run
        # game code.
        kind_name = _renforge_type_name(builtins.type(who))
        if not kind_name.startswith("renpy."):
            return None
        text = _renforge_focus_text(who)
        if text and text != kind_name.rsplit(".", 1)[-1]:
            return text
        return None

    def _renforge_rendered_name(text):
        """A name string as the say window draws it (``_renforge_render_say_text``), stripped; None if empty or unsafe."""
        rendered = _renforge_render_say_text(text)
        return (rendered.strip() or None) if rendered else None

    def _renforge_plain_vars(value, name=None):
        """``value``'s own ``__dict__``, read without running game code, or None.

        None when its class (or a base) has its own Python
        ``__getattribute__`` or ``__getattr__``, replaces ``__dict__``, or
        defines ``name`` (which may be a property).
        """
        kind = builtins.type(value)
        # A metaclass's own hooks would run on reading the class's MRO or
        # its attributes; type's own descriptor reads the MRO.
        if builtins.type(kind) is not builtins.type:
            return None
        slot = builtins.type(builtins.object.__getattribute__)
        # The C descriptors a class with instance attributes has for
        # ``__dict__``; a class may replace them with a property.
        plain_dict = (types.GetSetDescriptorType, types.MemberDescriptorType)
        for klass in builtins.type.__dict__["__mro__"].__get__(kind, builtins.type):
            if klass is builtins.object:
                continue
            if builtins.type(klass) is not builtins.type:
                return None
            # Copied, with exact str keys: a lookup in the class's own dict
            # could call the __eq__ of a key whose hash matches. Any other
            # key refuses the class, since a str subclass named
            # "__dict__" would otherwise hide a property from the checks.
            pairs = builtins.list(builtins.type.__dict__["__dict__"].__get__(
                klass, builtins.type).items())
            if not builtins.all(builtins.type(pair[0]) is builtins.str for pair in pairs):
                return None
            own = builtins.dict(pairs)
            if (name is not None and name in own) or "__getattr__" in own:
                return None
            # A C type's own slot (types.SimpleNamespace before Python
            # 3.13) runs no Python; a Python-level one may.
            if "__getattribute__" in own and builtins.type(own["__getattribute__"]) is not slot:
                return None
            if "__dict__" in own and builtins.type(own["__dict__"]) not in plain_dict:
                return None
        try:
            fields = builtins.vars(value)
        except TypeError:
            return None
        # A dict subclass's own methods would run on reading it.
        return fields if builtins.type(fields) is builtins.dict else None


    def _renforge_plain_field(value, name):
        """``(True, value.name)`` when it is an instance field read without running game code, else ``(False, None)``.

        The field must be stored in the object's own ``__dict__``: a class
        attribute may be a property, and a class with its own Python
        ``__getattribute__``, ``__getattr__`` or ``__dict__`` computes the
        value (``_renforge_plain_vars``).
        """
        fields = _renforge_plain_vars(value, name)
        if fields is None:
            return False, None
        # Exact str keys only: ``name in fields`` would call the __eq__ of
        # a key whose hash matches.
        for key, entry in builtins.dict.items(fields):
            if builtins.type(key) is builtins.str and key == name:
                return True, entry
        return False, None

    def _renforge_interpolation_is_data(field):
        """Whether ``field`` (``name`` or ``pc.name``) reads a plain value without running game code.

        Each step must be a store variable or an instance attribute stored in
        the object's own ``__dict__``: a class attribute may be a property,
        and a class with its own Python ``__getattribute__``, ``__getattr__``
        or ``__dict__`` computes the value. The value must be a ``str``, ``int``, ``float`` or
        ``bool``, since formatting any other object calls its ``__str__`` or
        ``__format__``.
        """
        names = field.split(".")
        # Ren'Py's own scope, in its order: store.interpolate, then the store.
        scopes = []
        store_dicts = getattr(getattr(renpy, "python", None), "store_dicts", None)
        if isinstance(store_dicts, builtins.dict) and isinstance(store_dicts.get("store.interpolate"), builtins.dict):
            scopes.append(store_dicts["store.interpolate"])
        try:
            scopes.append(builtins.vars(renpy.store))
        except Exception:
            return False
        scope = next((scope for scope in scopes if names[0] in scope), None)
        if scope is None:
            return False
        value = scope[names[0]]
        for name in names[1:]:
            found, value = _renforge_plain_field(value, name)
            if not found:
                return False
        return builtins.type(value) in (builtins.str, builtins.int, builtins.float, bool)

    def _renforge_plain_interpolation(text):
        """Whether every ``[...]`` in ``text`` reads plain data (``[name]``, ``[pc.name!u]``).

        Ren'Py evaluates any expression between brackets, so substituting
        ``[next_name()]`` again would run game code a second time. A name or
        dotted path, with optional ``!`` conversions and ``:`` format, is a
        lookup, and is accepted only when the lookup itself runs no game code
        (``_renforge_interpolation_is_data``). ``[[`` is an escaped bracket.
        The ``!i`` conversion (before or after the format) interpolates the
        value again, and a bracket inside a field nests another one, so
        either could reach an expression and is refused.
        """
        index = 0
        while True:
            start = text.find("[", index)
            if start < 0:
                return True
            if text.startswith("[[", start):
                index = start + 2
                continue
            end = text.find("]", start)
            if end < 0:
                return True
            body = text[start + 1:end]
            if "[" in body:
                return False
            parts = re.split(r"([!:])", body, maxsplit=1)
            field = parts[0].strip()
            if not field or not builtins.all(part.isidentifier() for part in field.split(".")):
                return False
            if not _renforge_interpolation_is_data(field):
                return False
            # Ren'Py starts a conversion at any "!", after a ":" format spec
            # too ([name:>12!i]), so look at every conversion in the field.
            for conversion in body.split("!")[1:]:
                if "i" in conversion.split(":", 1)[0]:
                    return False
            index = end + 1

    def _renforge_render_say_text(text):
        """``text`` with ``[variables]`` substituted as Ren'Py would, else unchanged.

        None when an interpolation is an expression other than a variable,
        which substituting would run again.
        """
        if not isinstance(text, builtins.str):
            return text
        # Ren'Py translates before it interpolates, and a translation can
        # bring its own interpolations: check the translated text, then
        # substitute it untranslated.
        translate = getattr(getattr(renpy, "translation", None), "translate_string", None)
        if callable(translate):
            try:
                translated = translate(text)
            except Exception:
                translated = None
            if isinstance(translated, builtins.str):
                text = translated
        if not _renforge_plain_interpolation(text):
            return None
        substitute = getattr(renpy, "substitute", None)
        if callable(substitute):
            try:
                return substitute(text, translate=False)
            except TypeError:
                # A Ren'Py without translate=False would translate again.
                return None
            except Exception:
                pass
        return text


    def _renforge_flatten_what(value):
        """A say screen's ``what`` as one string (a list of segments is joined), or None."""
        if isinstance(value, builtins.str):
            return value
        if value is None or isinstance(value, (builtins.dict, builtins.int, bool)):
            return None
        if not _renforge_control_is_sequence(value):
            return None
        parts = []
        for part in value:
            flat = _renforge_flatten_what(part)
            if flat:
                parts.append(flat)
        if not parts:
            return None
        return "".join(parts)


    def _renforge_store_expression(expr, characters=True):
        """Resolve a say ``who`` or dynamic-name expression without running game code.

        The engine evaluates these with eval_who and py_eval. The bridge only
        reads: a string literal (``"Distant voice"``) is its own value; a
        name is looked up in the ``character`` namespace, then in the store,
        the order eval_who uses for a speaker; with ``characters=False`` (a
        dynamic name, which py_eval reads) only in the store. A dotted path
        follows instance fields and dict keys. Calls, operators and
        properties are never evaluated. Returns ``(found, value)``.
        """
        if not isinstance(expr, builtins.str) or not expr.strip():
            return False, None
        text = expr.strip()
        import ast as _ast
        try:
            literal = _ast.literal_eval(text)
        except Exception:
            literal = None
        if isinstance(literal, builtins.str):
            return True, literal
        parts = text.split(".")
        if not builtins.all(part.isidentifier() for part in parts):
            return False, None
        value = None
        found = False
        try:
            namespaces = renpy.python.store_dicts
        except Exception:
            namespaces = None
        if characters and len(parts) == 1 and namespaces is not None:
            # `define character.e = Character(...)` lives in store.character.
            try:
                character_ns = namespaces.get("store.character")
                value = character_ns.get(parts[0]) if character_ns is not None else None
            except Exception:
                value = None
            found = value is not None
        if not found:
            try:
                fields = vars(renpy.store)
            except Exception:
                return False, None
            if parts[0] not in fields:
                return False, None
            value = fields[parts[0]]
        for part in parts[1:]:
            # An attribute, as Ren'Py's eval reads ``names.nick``: a dict's
            # key is not one, so a key-only name is unknown.
            found, value = _renforge_plain_field(value, part)
            if not found:
                return False, None
        return True, value


    def _renforge_character_display_name(who_expr):
        """The display name for a say statement's who expression, or None.

        ast.Say stores the expression (``e``, ``"Distant voice"``), not the
        speaker, so it is resolved with _renforge_store_expression.
        """
        if who_expr is None:
            return None
        if not _renforge_is(who_expr, builtins.str):
            return _renforge_display_name(who_expr)
        found, character = _renforge_store_expression(who_expr)
        if not found:
            return None
        return _renforge_display_name(character)


    def _renforge_control_screen_node_name(node):
        """A screen node's name, or None."""
        name = getattr(node, "screen_name", None)
        if _renforge_control_is_sequence(name):
            name = name[0] if name else None
        if isinstance(name, builtins.str) and name:
            return name
        return None


    def _renforge_is_input_displayable(node):
        """Whether ``node`` is Ren'Py's Input, a subclass included."""
        return _renforge_is_engine_widget(node, "Input")


    def _renforge_input_prompt(screen_node, widget):
        """The prompt an input screen draws, substituted and without text tags, or None."""
        scope = getattr(screen_node, "scope", None) if screen_node is not None else None
        if isinstance(scope, builtins.dict):
            prompt = scope.get("prompt")
            if isinstance(prompt, builtins.str) and prompt.strip():
                # As drawn: "[player_name]" substituted, text tags removed.
                rendered = _renforge_render_say_text(prompt)
                return (_renforge_strip_say_tags(rendered).strip() or None) if rendered else None
        return None


    def _renforge_input_bounds():
        """The rectangle Ren'Py reports for the active text input, or None."""
        rect = None
        try:
            rect = renpy.display.interface.text_rect
        except Exception:
            rect = None
        try:
            override = getattr(renpy.store, "_text_rect", None)
        except Exception:
            override = None
        if override is not None:
            rect = override
        if not _renforge_control_is_sequence(rect) or len(rect) != 4:
            return None
        try:
            x, y, w, h = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        except (TypeError, ValueError, OverflowError):
            return None
        if w <= 0 or h <= 0:
            return None
        return {"x": x, "y": y, "width": w, "height": h}


    def _renforge_control_input_records(seen_widgets, inventory=None):
        """(widget, record) for each drawn Input not already listed."""
        if inventory is None:
            inventory = _renforge_scene_inventory()
        found = []
        for node, _layer, screen_name, screen_node, _parents in inventory["nodes"]:
            if id(node) in seen_widgets or not _renforge_is_input_displayable(node):
                continue
            found.append((node, screen_name, screen_node))
        bounds = _renforge_input_bounds() if len(found) == 1 else None
        records = []
        for ordinal, (widget, screen_name, screen_node) in enumerate(found):
            editable = getattr(widget, "editable", True)
            try:
                enabled = bool(editable)
            except Exception:
                enabled = True
            record = {
                "screen": screen_name,
                "role": "input",
                "text": _renforge_input_prompt(screen_node, widget),
                "enabled": enabled,
                "clickable": enabled,
                "covered": False,
                "visible": True,
                "image_name": None,
                "menu_index": None,
                "ordinal": ordinal,
                "action": _renforge_control_action_class(widget),
            }
            if bounds is not None:
                record["bounds"] = bounds
                record["center"] = _renforge_bounds_center(bounds)
            records.append((widget, record))
        return records


    def _renforge_strip_say_tags(value):
        """``value`` without Ren'Py text tags (the shared contract's strip_text_tags)."""
        return _renforge_runtime.interaction.strip_text_tags(value)

    def _renforge_say_is_stale(bridge):
        """Whether the stored line belongs to an earlier interaction than this one.

        The say callbacks set ``say_stale_from``; before any line it is unset
        and nothing counts as stale.
        """
        stale_from = getattr(bridge, "say_stale_from", None) if bridge is not None else None
        if not isinstance(stale_from, builtins.int):
            return False
        return int(getattr(bridge, "observe_generation", 0) or 0) >= stale_from

    def _renforge_say_screen_line(screen_nodes):
        """The line the showing say screen carries, read from its scope and widgets.

        Returns a dict: ``screen`` (the say screen's name, None when none
        carries a line), ``who_set`` (whether that screen passes ``who``),
        ``who``, ``what``, ``who_plain``/``what_plain`` (read from a rendered
        widget, so tags are stripped already), and ``widgets`` (the who/what
        widgets read). A ``say``/``nvl`` screen wins over a custom screen
        with ``who`` and ``what``.
        """
        line = {"screen": None, "who_set": False, "who": None, "what": None,
                "who_plain": False, "what_plain": False, "widgets": []}
        best_rank = None
        for node in screen_nodes or []:
            if getattr(node, "hiding", False):
                continue
            scope = getattr(node, "scope", None)
            if not isinstance(scope, builtins.dict) or "what" not in scope:
                continue
            name = _renforge_control_screen_node_name(node)
            if "who" not in scope and name not in ("say", "nvl", "nvl_dialogue"):
                continue
            rank = 0 if name in ("say", "nvl", "nvl_dialogue") else 1
            if best_rank is not None and rank >= best_rank:
                continue
            best_rank = rank
            line = {"screen": name, "who_set": "who" in scope, "who": scope.get("who"),
                    "what": _renforge_flatten_what(scope.get("what")),
                    "who_plain": False, "what_plain": False, "widgets": []}
            widgets = getattr(node, "widgets", None)
            who_widget = widgets.get("who") if isinstance(widgets, builtins.dict) else None
            if who_widget is not None:
                rendered_who = _renforge_control_text_string(who_widget, max_chars=None)
                if rendered_who is not None:
                    line.update(who=rendered_who, who_set=True, who_plain=True)
                    line["widgets"].append(who_widget)
            what_widget = widgets.get("what") if isinstance(widgets, builtins.dict) else None
            if what_widget is not None:
                rendered_what = _renforge_control_text_string(what_widget, max_chars=None)
                if rendered_what is not None:
                    line.update(what=rendered_what, what_plain=True)
                    line["widgets"].append(what_widget)
        return line

    def _renforge_recorded_speaker(bridge):
        """The speaker the say callback recorded with the stored line, or None.

        _last_say_who can still name the previous line's speaker after a
        record_say=False sayer; this is the line's own.
        """
        who = getattr(bridge, "last_who", None)
        return who if isinstance(who, builtins.str) else None

    def _renforge_store_speaker(bridge):
        """The speaker the store names for the last say statement, as displayed."""
        try:
            store = renpy.store
            has_who = hasattr(store, "_last_say_who")
        except Exception:
            return _renforge_display_name(getattr(bridge, "last_who", None)) if bridge is not None else None
        if has_who:
            return _renforge_character_display_name(getattr(store, "_last_say_who", None))
        if bridge is None:
            return None
        return _renforge_display_name(getattr(bridge, "last_who", None))

    def _renforge_stored_say_line(bridge):
        """(who, what) of the line the say callbacks stored, or None when it is not this interaction's."""
        # The stored line is still this interaction's dialogue only while its
        # say statement runs; a soft pause after it also dismisses with "dismiss".
        if _renforge_say_is_stale(bridge):
            return None
        # Character callbacks on 8.3+ receive ``what``. 8.0–8.2 call the
        # same hook without it, while the statement still stores the line
        # on ``_last_say_what``. Prefer the callback copy when it exists.
        what = bridge.last_say if bridge is not None and isinstance(bridge.last_say, builtins.str) else None
        who = _renforge_recorded_speaker(bridge) if what else None
        if not isinstance(what, builtins.str) or not what:
            if getattr(bridge, "say_unknown", False):
                # A Python-driven say on 8.0-8.2: neither its line nor its
                # speaker is known, and the store still names the previous
                # statement's. Report no dialogue, as get_state does.
                return None
            try:
                stored = getattr(renpy.store, "_last_say_what", None)
            except Exception:
                stored = None
            if isinstance(stored, builtins.str) and stored:
                what = stored
            who = _renforge_store_speaker(bridge)
        return who, what

    def _renforge_observe_dialogue(screen_nodes, say_dismiss, source=None):
        """The current line as {"who", "what"}, or None when there is none.

        A ``source`` dict gets ``screen``: the say screen the line was read
        from, None when it came from the stored line; and ``widgets``: that
        screen's who/what widgets, which readout leaves out. A say screen's scope (or its rendered who/what widgets) wins. Without
        one, the line the say callbacks stored is used while its statement
        is still this interaction's, which also covers NVL and custom say
        screens; a hard pause shows no dialogue.
        """
        # last_say survives the say window. Publish it only while this
        # interaction is still that line, or while a say screen is showing.
        line = _renforge_say_screen_line(screen_nodes)
        # A hard pause (dismiss_hard_pause alone) shows no say window: free
        # roam that waits on one would otherwise repeat the scene's last line.
        showing = line["what"] is not None or line["who_set"] or say_dismiss == "dismiss"
        if not showing:
            return None
        bridge = _renforge_runtime.bridge
        # Text read from a rendered widget has its tags stripped already; a
        # second pass would remove a literal "{b}" an escaped "{{b}}" became.
        who_plain, what_plain = line["who_plain"], line["what_plain"]
        if line["who_set"] or line["what"] is not None:
            if line["who_set"]:
                # A say screen that passes who=None is the narrator. A name
                # read from the rendered who widget is already what the
                # player sees: substituting it again would turn a literal
                # "[hero]" into the variable's value.
                who = line["who"] if who_plain else _renforge_display_name(line["who"])
            elif (bridge is not None and isinstance(getattr(bridge, "last_say", None), builtins.str)
                    and not getattr(bridge, "say_unknown", False) and not _renforge_say_is_stale(bridge)):
                # A screen with only `what`: the say callback recorded this
                # line's own speaker with it.
                who = _renforge_recorded_speaker(bridge)
            else:
                # The recorded line is not this one: the speaker is unknown.
                who = None
            what = line["what"]
            screen, widgets = line["screen"], line["widgets"]
        else:
            # No say screen carries the line.
            stored = _renforge_stored_say_line(bridge)
            if stored is None:
                return None
            who, what = stored
            who_plain = what_plain = False
            screen, widgets = None, []
        if isinstance(what, builtins.str):
            what = (what if what_plain else _renforge_strip_say_tags(what)) or None
        if isinstance(who, builtins.str):
            who = (who if who_plain else _renforge_strip_say_tags(who)).strip() or None
        if who is None and what is None:
            return None
        if source is not None:
            source["screen"] = screen
            source["widgets"] = widgets
        return {"who": who, "what": what}


    def _renforge_menu_entry_class():
        """Ren'Py's MenuEntry class, or None where the engine has none.

        renpy.display_menu wraps every item it passes to the menu screen in
        a MenuEntry (renpy/exports.py in 8.0-8.2, renpy/exports/menuexports.py
        from 8.3), whatever the screen is called: ``menu`` with ``screen=``,
        nvl_menu's ``nvl_choice``/``nvl`` screens and ``choice`` alike. A
        game's own screen that happens to have ``items`` with a caption and
        an action holds the game's objects instead.
        """
        for owner in (getattr(renpy, "exports", None), renpy):
            entry_class = getattr(owner, "MenuEntry", None)
            if isinstance(entry_class, type):
                return entry_class
        return None


    def _renforge_menu_entries(inventory):
        """(screen, index, caption, action) for each item of an active menu screen's ``items``.

        Only items that Ren'Py's own menu built (MenuEntry objects) count, so
        a game screen with ``items`` of its own (an inventory) is no menu. On
        an engine without MenuEntry, any item with a caption and an action
        counts, as before.

        Entries past _RENFORGE_CONTROL_MAX_CONTROLS are not read; how many
        there were is kept in ``inventory["menu_omitted"]``, and how many of
        them could not be told apart from a non-entry (their ``action`` or
        ``caption`` raised) in ``inventory["menu_omitted_unread"]``.
        """
        screens = []
        seen = set()
        for node, _layer, _name, screen, _parents in inventory["nodes"]:
            if screen is not None and id(screen) not in seen:
                screens.append(screen)
                seen.add(id(screen))
        for focus in getattr(getattr(renpy.display, "focus", None), "focus_list", ()):
            screen = getattr(focus, "screen", None)
            if screen is not None and id(screen) not in seen and not _renforge_screen_leaving(screen):
                screens.append(screen)
                seen.add(id(screen))
        entry_class = _renforge_menu_entry_class()
        entries = []
        omitted = 0
        unread = 0
        for screen in screens:
            scope = getattr(screen, "scope", None) or {}
            items = scope.get("items") if isinstance(scope, builtins.dict) else None
            if not _renforge_control_is_sequence(items):
                continue
            index = 0
            for item_number, item in enumerate(items):
                if item_number >= _RENFORGE_CONTROL_MAX_CONTROLS or len(entries) >= _RENFORGE_CONTROL_MAX_CONTROLS:
                    # Count the rest without reading them as entries, so
                    # scene_tree can say the menu was cut. A read that raises
                    # here only leaves the count incomplete: it must not lose
                    # the entries already collected.
                    try:
                        actionable = ((entry_class is None or isinstance(item, entry_class))
                                      and getattr(item, "action", None) is not None
                                      and getattr(item, "caption", None) is not None)
                    except Exception:
                        inventory["menu_truncated"] = True
                        unread += 1
                        continue
                    if actionable:
                        inventory["menu_truncated"] = True
                        omitted += 1
                    continue
                if entry_class is not None and not isinstance(item, entry_class):
                    continue
                action = getattr(item, "action", None)
                caption = getattr(item, "caption", None)
                if action is None or caption is None:
                    continue
                # Show the caption as the screen does, with [variables] substituted.
                substitute = getattr(getattr(renpy, "substitutions", None), "substitute", None)
                try:
                    if callable(substitute) and isinstance(caption, builtins.str):
                        caption = substitute(caption)[0]
                except Exception:
                    pass
                # Read as the player sees it: "{size=60}No.{/size}" is "No.".
                entries.append((screen, index, _renforge_strip_say_tags(str(caption)) or str(caption), action))
                index += 1
        inventory["menu_omitted"] = omitted
        inventory["menu_omitted_unread"] = unread
        return entries


    # Ren'Py interface actions: menus, skipping, rollback, saves, preferences.
    # They never advance the story, so a say screen holding them is still
    # dismissable dialogue.
    _RENFORGE_CHROME_ACTIONS = frozenset((
        "ShowMenu", "Skip", "Rollback", "RollForward", "HideInterface",
        "QuickSave", "QuickLoad", "FileSave", "FileLoad", "FileDelete",
        "Help", "Quit", "MainMenu", "Screenshot", "OpenURL",
        "SetMute", "ToggleMute", "SetMixer",
    ))


    # Engine actions that change no game state a story choice could depend on.
    _RENFORGE_NEUTRAL_ACTIONS = frozenset((
        "SensitiveIf", "SelectedIf", "Play", "Queue", "Stop", "PauseAudio",
    ))


    # The screens ShowMenu opens as Ren'Py's game menu (None is its default
    # screen). interaction._GAME_MENU_SCREENS is a different list: screens a
    # player is on whose buttons stay chrome, so it adds main_menu,
    # navigation, confirm and yesno_prompt, which are not ShowMenu targets.
    _RENFORGE_GAME_MENU_SCREENS = frozenset((
        None, "game_menu", "save", "load", "preferences", "history", "help", "about",
    ))


    def _renforge_action_list(action):
        """The actions a button runs, flattened as Ren'Py's run() nests lists."""
        if action is None:
            return []
        if not _renforge_control_is_sequence(action):
            return [action]
        flat = []
        for item in action:
            flat.extend(_renforge_action_list(item))
        return flat


    def _renforge_engine_chrome_action(actions):
        """True when every action is one of Ren'Py's own interface actions.

        The class must come from Ren'Py's common library, so a game class that
        merely shares a name does not count.
        """
        if not actions:
            return False
        # FileTakeScreenshot captures the save thumbnail just before a game
        # opens its menu, even a custom one such as Show("pause_menu"). With
        # it, the screen-opening actions are that menu; whatever else the
        # list runs (a Jump, say) is judged as usual.
        if any(type(action).__name__ == "FileTakeScreenshot" and _renforge_engine_class(type(action))
               for action in actions):
            actions = [action for action in actions
                       if not (type(action).__name__ in ("FileTakeScreenshot", "Show", "ShowMenu", "ToggleScreen")
                               and _renforge_engine_class(type(action)))]
            if not [action for action in actions
                    if not (type(action).__name__ in _RENFORGE_NEUTRAL_ACTIONS
                            and _renforge_engine_class(type(action)))]:
                return True
        # SensitiveIf/SelectedIf only set a button's state, and a click sound
        # (Play("sound", ...)) only plays; neither makes a menu button a story
        # decision.
        actions = [action for action in actions
                   if not (type(action).__name__ in _RENFORGE_NEUTRAL_ACTIONS
                           and _renforge_engine_class(type(action)))]
        if not actions:
            return False
        # Showing or hiding a screen beside an interface action is that
        # button's own indicator: a fast-forward button that runs
        # Show("skip_indicator") with Skip(). Skip only turns sensitive while
        # skipping is allowed, so counted as a decision it would turn every
        # skippable line into a choice.
        if any(type(action).__name__ in _RENFORGE_CHROME_ACTIONS and _renforge_engine_class(type(action))
               for action in actions):
            actions = [action for action in actions
                       if not (type(action).__name__ in ("Show", "Hide", "ToggleScreen")
                               and _renforge_engine_class(type(action)))]
        for action in actions:
            cls = type(action)
            if cls.__name__ not in _RENFORGE_CHROME_ACTIONS:
                return False
            # ShowMenu("map") is gameplay; only Ren'Py's standard game-menu
            # screens are interface chrome.
            if cls.__name__ == "ShowMenu" and getattr(action, "screen", None) not in _RENFORGE_GAME_MENU_SCREENS:
                return False
            if not _renforge_engine_class(cls):
                return False
        return True


    def _renforge_inert_action(actions):
        """True when every action is NullAction or a neutral engine action.

        NullAction exists to give a button hover effects and does nothing on
        a click (a tutorial's decorative icons), so it never ends a pause.
        """
        return bool(actions) and all(
            type(action).__name__ in _RENFORGE_NEUTRAL_ACTIONS | {"NullAction"}
            and _renforge_engine_class(type(action))
            for action in actions)


    def _renforge_engine_class(cls):
        """True when the class is defined in Ren'Py's common library."""
        code = next((getattr(value, "__code__", None) for value in vars(cls).values()
                     if getattr(value, "__code__", None) is not None), None)
        return "renpy/common/" in str(getattr(code, "co_filename", "")).replace("\\", "/")


    def _renforge_source_tuple(displayable):
        """``(file, line)`` of the screen-language statement that built it.

        Screen language records the location on ``d._main or d``: a
        textbutton's location lives on its Text child.
        """
        location = getattr(displayable, "_location", None)
        if location is None:
            location = getattr(getattr(displayable, "_main", None), "_location", None)
        return _renforge_location_tuple(location)


    def _renforge_source_location(displayable):
        """``file:line`` of the screen-language statement that built it."""
        location = _renforge_source_tuple(displayable)
        if location is None:
            return None
        return "%s:%d" % location


    def _renforge_action_contains(container, wanted):
        """Whether ``container`` is ``wanted`` or an action list (nested lists too) that holds it."""
        if container is wanted:
            return True
        if _renforge_control_is_sequence(container):
            return any(item is wanted for item in _renforge_action_list(container))
        return False


    def _renforge_action_wraps(container, wanted):
        """A Function action handed the menu item or its action as an argument.

        A choice screen may route each item through its own callback
        (``action Function(on_choice, item=i)``); that button is the item.
        """
        for action in _renforge_action_list(container):
            args = getattr(action, "args", None)
            kwargs = getattr(action, "kwargs", None)
            values = builtins.list(args) if _renforge_control_is_sequence(args) else []
            if isinstance(kwargs, builtins.dict):
                values.extend(kwargs.values())
            for value in values:
                if value is wanted or getattr(value, "action", None) is wanted:
                    return True
        return False


    def _renforge_focus_clone(focus, widget, screen, **extra):
        """A focus stand-in for ``widget`` on ``screen`` with ``focus``'s rectangle."""
        return types.SimpleNamespace(widget=widget, screen=screen,
            x=getattr(focus, "x", None), y=getattr(focus, "y", None),
            w=getattr(focus, "w", None), h=getattr(focus, "h", None), **extra)


    def _renforge_bounds_center(bounds):
        """The center point of ``{"x", "y", "width", "height"}`` bounds, or None."""
        if not bounds:
            return None
        return {"x": bounds["x"] + bounds["width"] // 2, "y": bounds["y"] + bounds["height"] // 2}


    def _renforge_safe_sensitive(sensitivity, action):
        """Ren'Py's is_sensitive for ``action``; True when there is none or it raises."""
        if not callable(sensitivity):
            return True
        try:
            return bool(sensitivity(action))
        except Exception:
            return True


    def _renforge_focus_list_records():
        """(focus, record) for Ren'Py's focus list: the controls it can focus."""
        for ordinal, focus in enumerate(getattr(getattr(renpy.display, "focus", None), "focus_list", ())):
            widget = getattr(focus, "widget", None)
            if widget is None:
                continue
            values = [getattr(focus, key, None) for key in ("x", "y", "w", "h")]
            bounds = None
            if all(value is not None for value in values):
                try:
                    x, y, w, h = [int(value) for value in values]
                    if w <= 0 or h <= 0:
                        continue
                    bounds = {"x": x, "y": y, "width": w, "height": h}
                except (TypeError, ValueError, OverflowError):
                    pass
            role = _renforge_control_role(focus, widget)
            if bounds is None and not _renforge_control_operations(_renforge_control_normalize_role(role)):
                continue
            name = _renforge_screen_name(focus)
            # A viewport scrolls content; that content is readout, not its label.
            is_viewport = _renforge_control_normalize_role(role) == "viewport"
            yield focus, {
                "screen": name, "role": role,
                "text": None if is_viewport else (_renforge_focus_text(widget) or None),
                "enabled": bool(_renforge_focus_enabled(focus, widget)),
                "clickable": True, "covered": False, "visible": True,
                "image_name": _renforge_control_image_name(widget) or _renforge_control_drag_image(widget),
                "menu_index": None, "ordinal": ordinal,
                "action": _renforge_control_action_class(widget), "bounds": bounds,
            }


    def _renforge_unfocused_button_records(inventory, seen_widgets):
        """(focus, record) for drawn Buttons the focus list left out.

        Ren'Py leaves a Button out of the focus list when it has no action
        (insensitive) or a modal screen hides it. ``ordinal`` is set by the
        caller; ``seen_widgets`` is read as the caller fills it.
        """
        button_type = getattr(getattr(renpy.display, "behavior", None), "Button", None)
        if not isinstance(button_type, type):
            return
        for widget, layer, name, screen, _parents in inventory["nodes"]:
            if id(widget) in seen_widgets or not isinstance(widget, button_type):
                continue
            geometry = _renforge_widget_geometry(widget, inventory)
            if geometry["visible"] is not True:
                continue
            focus = types.SimpleNamespace(widget=widget, screen=screen)
            yield focus, {"screen": name, "layer": layer, "role": "button",
                "text": _renforge_focus_text(widget) or None,
                "enabled": (getattr(widget, "clicked", None) is not None
                            and bool(_renforge_focus_enabled(focus, widget))),
                "clickable": True, "covered": False,
                "image_name": _renforge_control_image_name(widget),
                "menu_index": None, "ordinal": None,
                "action": _renforge_control_action_class(widget), **geometry}


    def _renforge_custom_action_records(inventory, seen_widgets):
        """(focus, record) for a game's own displayables that hold Ren'Py Actions.

        Such a widget keeps them in ``action`` (or one ``*click*`` attribute,
        such as ``click_action``) and follows the engine's button convention:
        running the action is the click. ``_renforge_custom_actions`` decides
        what counts, as it does for the click; discovery also needs
        ``renpy.ui.Action``, so a bare callable is never listed.
        """
        if not isinstance(getattr(getattr(renpy, "ui", None), "Action", None), type):
            return
        sensitivity = getattr(getattr(renpy.display, "behavior", None), "is_sensitive", None)
        for widget, layer, name, screen, _parents in inventory["nodes"]:
            if id(widget) in seen_widgets or type(widget).__module__.startswith("renpy."):
                continue
            found = _renforge_custom_actions(widget)
            if found is None:
                continue
            value, actions = found
            geometry = _renforge_widget_geometry(widget, inventory)
            if geometry["visible"] is not True:
                continue
            # As with Ren'Py buttons, no action means insensitive.
            enabled = bool(actions) and _renforge_safe_sensitive(sensitivity, value)
            focus = types.SimpleNamespace(widget=widget, screen=screen,
                                          custom_action=value if actions else None)
            yield focus, {
                "screen": name, "layer": layer, "role": "button",
                "text": _renforge_focus_text(widget) or None,
                "enabled": enabled, "clickable": enabled, "covered": False,
                "semantic": True,
                "image_name": _renforge_control_image_name(widget),
                "menu_index": None, "ordinal": None,
                "action": _renforge_control_format_action(value) if value is not None else None,
                **geometry}


    def _renforge_click_anywhere_records(inventory, seen_widgets):
        """(focus, record) for a screen's left-click key bindings.

        A screen's `key "mousedown_1" action ...` makes a click anywhere its
        control (a tutorial screen that advances only so). A left-click
        binding is listed as a control that runs its action.
        """
        behavior = getattr(renpy.display, "behavior", None)
        keymap_type = getattr(behavior, "Keymap", None)
        if not isinstance(keymap_type, type):
            return
        sensitivity = getattr(behavior, "is_sensitive", None)
        for widget, layer, name, screen, _parents in inventory["nodes"]:
            if screen is None or id(widget) in seen_widgets or not isinstance(widget, keymap_type):
                continue
            bindings = getattr(widget, "keymap", None)
            if not isinstance(bindings, builtins.dict):
                continue
            for binding in ("mousedown_1", "mouseup_1"):
                action = bindings.get(binding)
                if action is None:
                    continue
                enabled = _renforge_safe_sensitive(sensitivity, action)
                yield types.SimpleNamespace(widget=widget, screen=screen, action=action), {
                    "screen": name, "layer": layer, "role": "button",
                    "text": "click anywhere (%s)" % binding,
                    "enabled": enabled, "clickable": enabled, "covered": False,
                    "semantic": True, "visible": True,
                    "bounds": None, "bounds_reason": "a key binding: a click anywhere on the screen",
                    "image_name": None, "menu_index": None, "ordinal": None,
                    "action": _renforge_control_format_action(action)}
                break


    def _renforge_add_unmatched_menu_entries(pairs, unmatched, inventory):
        """Add menu entries no control matched to ``pairs``.

        A choice outside the focus list (clipped, or in a transformed
        viewport) usually still has its button in the screen's tree; that
        button gives the entry its source line. A button drawn with no action
        is the entry, disabled.
        """
        menu_buttons = builtins.dict()
        if unmatched:
            owners = builtins.set(id(entry[0]) for entry in unmatched)
            for node, _layer, _name, screen_node, _parents in inventory["nodes"]:
                if id(screen_node) in owners and (getattr(node, "action", None) is not None
                                                  or getattr(node, "clicked", None) is not None):
                    menu_buttons.setdefault(id(screen_node), builtins.list()).append(node)
        sensitivity = getattr(getattr(renpy.display, "behavior", None), "is_sensitive", None)
        for owner, index, caption, action in unmatched:
            enabled = _renforge_safe_sensitive(sensitivity, action)
            name = _renforge_control_screen_node_name(owner)
            # The same matching as discovery: the button's action list holds
            # the item's action, or a Function hands it the item
            # (``Function(on_choice, item=i)``), and then runs the wrapper.
            button = next((node for node in menu_buttons.get(id(owner), ())
                           if _renforge_action_contains(getattr(node, "action", None)
                                                        or getattr(node, "clicked", None), action)
                           or _renforge_action_wraps(getattr(node, "action", None)
                                                     or getattr(node, "clicked", None), action)), None)
            if button is None:
                # A choice screen can draw an item as a button with no action
                # (`textbutton i.caption action None sensitive False` for
                # disabled=...). That button is the item: it cannot be chosen.
                drawn = next((pair for pair in pairs
                              if getattr(pair[0], "screen", None) is owner
                              and getattr(getattr(pair[0], "widget", None), "clicked", 0) is None
                              and pair[1].get("text") == caption), None)
                if drawn is not None:
                    drawn[1].update({"menu_index": index, "semantic": True, "enabled": False,
                                     "clickable": False, "operations": ["click"]})
                    pairs[pairs.index(drawn)] = (_renforge_focus_clone(
                        drawn[0], drawn[0].widget, owner, action=action, menu_action=action), drawn[1])
                    continue
            # A clipped button runs its whole action list when clicked, as in
            # the matched case; with no button, the item's action is all there is.
            run = (_renforge_focus_action_value(types.SimpleNamespace(widget=button, screen=owner))
                   if button is not None else None)
            if enabled and button is not None:
                # The button's own `sensitive` (Button.is_sensitive) can disable
                # it, and with it the actions beside the item's.
                is_sensitive = getattr(button, "is_sensitive", None)
                try:
                    enabled = bool(is_sensitive()) if callable(is_sensitive) else (
                        getattr(button, "sensitive", None) is not False)
                except Exception:
                    enabled = False
            focus = types.SimpleNamespace(widget=None, screen=owner, action=action,
                                          menu_action=action if run is None else run, menu_item_action=action)
            pairs.append((focus, {"screen": name, "layer": getattr(owner, "layer", None),
                "role": "button", "type": "button", "text": caption,
                "enabled": enabled, "clickable": enabled, "covered": False,
                "visible": None, "bounds": None, "bounds_reason": "menu entry has no focus rectangle",
                "semantic": True, "menu_index": index, "ordinal": len(pairs),
                "action": action.__class__.__name__, "operations": ["click"],
                "source": _renforge_source_location(button) if button is not None else None,
                "coordinate_space": "logical"}))


    def _renforge_control_focus_pairs(inventory=None):
        """Collect current controls once; observe and the UI-element tools all read these pairs.

        Returns ``(pairs, truncated)``: ``(focus, record)`` for the focus list,
        inputs, bars/viewports/drags, unfocused Buttons, a game's own action
        widgets, click-anywhere key bindings and unmatched menu entries, in
        that order, capped at _RENFORGE_CONTROL_MAX_CONTROLS. How many
        controls the cap left out is kept in ``inventory["controls_omitted"]``.
        """
        if inventory is None:
            inventory = _renforge_scene_inventory()
        pairs = []
        seen_widgets = set()
        focus_truncated = False
        focus_omitted = 0
        menu = _renforge_menu_entries(inventory)
        matched_menu = set()
        contexts = {id(node): (layer, name, screen) for node, layer, name, screen, _parents in inventory["nodes"]}

        def add(focus, record):
            widget = getattr(focus, "widget", None)
            context = contexts.get(id(widget))
            if context:
                record["layer"] = context[0]
                if getattr(focus, "screen", None) is None:
                    focus = _renforge_focus_clone(focus, widget, context[2])
            screen = getattr(focus, "screen", None)
            value = _renforge_focus_action_value(focus) if menu else None
            for entry_number, (owner, index, caption, action) in enumerate(menu):
                if owner is not screen:
                    continue
                if _renforge_action_contains(value, action):
                    matched_menu.add(entry_number)
                    record["menu_index"] = index
                    record["text"] = caption
                    record["semantic"] = True
                    # Run what the button runs (`action [SetVariable(...),
                    # i.action]` keeps its siblings); the item's own action
                    # stays its identity, which a rebuilt list does not change.
                    focus = _renforge_focus_clone(focus, widget, owner, action=action, menu_action=value,
                                                  menu_item_action=action)
                    break
                if _renforge_action_wraps(value, action):
                    # The item, but a click runs the game's own callback.
                    matched_menu.add(entry_number)
                    record["menu_index"] = index
                    record["text"] = caption
                    record["semantic"] = True
                    break
            record["widget_id"] = _renforge_control_widget_id(focus, widget, inventory["named"])
            record["source"] = _renforge_source_location(widget)
            actions = _renforge_action_list(_renforge_focus_action_value(focus))
            if _renforge_engine_chrome_action(actions):
                record["chrome"] = True
            elif _renforge_inert_action(actions):
                record["inert"] = True
            record["type"] = _renforge_focus_type(focus, widget)
            record["coordinate_space"] = "logical"
            record["zorder"] = _renforge_focus_zorder(focus, widget, len(pairs))
            if widget is not None:
                seen_widgets.add(id(widget))
                geometry = _renforge_widget_geometry(widget, inventory)
                if not record.get("bounds"):
                    record.update(geometry)
                record["occurrences"] = inventory["geometry"]["occurrences"].get(id(widget), [])
                _renforge_control_apply_facts(record, widget)
                if any(operation in record.get("operations", ()) for operation in ("text", "value", "drop")):
                    record["semantic"] = True
                button_type = getattr(getattr(renpy.display, "behavior", None), "Button", None)
                if (isinstance(button_type, type) and isinstance(widget, button_type)
                        and not getattr(focus, "w", None)
                        and _renforge_focus_action_value(focus) is not None):
                    record["semantic"] = True
            if record.get("bounds"):
                record["center"] = _renforge_bounds_center(record["bounds"])
            pairs.append((focus, record))

        def omit(focus):
            """Mark a control the cap left out as seen, so later collectors do not list it again."""
            widget = getattr(focus, "widget", None)
            if widget is None:
                return
            seen_widgets.add(id(widget))
            context = contexts.get(id(widget))
            screen = getattr(focus, "screen", None)
            if screen is None and context:
                screen = context[2]
            value = _renforge_focus_action_value(focus) if menu else None
            for entry_number, (owner, _index, _caption, action) in enumerate(menu):
                if owner is screen and (_renforge_action_contains(value, action)
                                        or _renforge_action_wraps(value, action)):
                    matched_menu.add(entry_number)
                    break

        for focus, record in _renforge_focus_list_records():
            if len(pairs) >= _RENFORGE_CONTROL_MAX_CONTROLS:
                focus_truncated = True
                focus_omitted += 1
                omit(focus)
                continue
            add(focus, record)
        for widget, record in _renforge_control_input_records(seen_widgets, inventory):
            add(types.SimpleNamespace(widget=widget, screen=contexts.get(id(widget), (None, None, None))[2]), record)
        for focus, record in _renforge_control_kinetic_records(seen_widgets, inventory):
            add(focus, record)
        # The generators read seen_widgets lazily, so each sees the widgets
        # every earlier collector added.
        for collect in (_renforge_unfocused_button_records, _renforge_custom_action_records,
                        _renforge_click_anywhere_records):
            for focus, record in collect(inventory, seen_widgets):
                record["ordinal"] = len(pairs)
                add(focus, record)
        unmatched = [entry for number, entry in enumerate(menu) if number not in matched_menu]
        _renforge_add_unmatched_menu_entries(pairs, unmatched, inventory)
        _renforge_mark_coverage(pairs, inventory)
        truncated = (focus_truncated or len(pairs) > _RENFORGE_CONTROL_MAX_CONTROLS
                     or inventory.get("menu_truncated", False) or inventory["geometry"]["truncated"])
        inventory["controls_omitted"] = focus_omitted + max(0, len(pairs) - _RENFORGE_CONTROL_MAX_CONTROLS)
        pairs = pairs[:_RENFORGE_CONTROL_MAX_CONTROLS]
        assigned = _renforge_runtime.interaction.assign_control_ids([record for _focus, record in pairs])
        for (_focus, record), identified in zip(pairs, assigned):
            record.update(identified)
        return pairs, truncated


    # Keysym modifiers a plain key press satisfies.
    _RENFORGE_PLAIN_KEY_MODIFIERS = ("keydown", "any", "anyrepeat", "anymod", "noshift", "nocaps", "nonum")

    def _renforge_binding_act_key(binding, act_names):
        """The renforge_act key name that fires a keysym, or None.

        `K_SPACE` and `keydown_K_d` name physical keys; a bare `d` matches the
        typed character. Bindings that need a modifier, a release or a
        repeat cannot be sent.
        """
        parts = binding.split("_")
        while len(parts) > 1 and parts[0] in _RENFORGE_PLAIN_KEY_MODIFIERS:
            parts.pop(0)
        key = "_".join(parts)
        if key in act_names:
            return act_names[key]
        if len(key) == 1 and key in _RENFORGE_ACT_KEY_LETTERS:
            return key
        return None


    def _renforge_key_bindings(inventory, limit=20):
        """A screen's own key bindings (`key "K_SPACE" action Return()`).

        Such a screen often continues only on that key, and the only hint
        is text such as "Press SPACE to go on". Each binding names its
        screen, keysym and action and, when renforge_act can press the key,
        the `key/<name>` to send (``act``). Interface actions (menus,
        rollback) and actions that do nothing are left out, and bindings
        never count as decisions.
        """
        keymap_type = getattr(getattr(renpy.display, "behavior", None), "Keymap", None)
        if not isinstance(keymap_type, type):
            return []
        act_names = builtins.dict()
        for name, attr in _RENFORGE_ACT_KEY_ATTRS.items():
            act_names.setdefault(attr, name)
        found = []
        seen = builtins.set()
        for widget, _layer, name, screen, _parents in inventory["nodes"]:
            if screen is None or not isinstance(widget, keymap_type):
                continue
            bindings = getattr(widget, "keymap", None)
            if not isinstance(bindings, builtins.dict):
                continue
            for binding, action in bindings.items():
                if not isinstance(binding, builtins.str) or action is None or binding.startswith("mouse"):
                    continue
                actions = _renforge_action_list(action)
                if _renforge_engine_chrome_action(actions) or _renforge_inert_action(actions):
                    continue
                key = (name, binding)
                if key in seen:
                    continue
                seen.add(key)
                act = _renforge_binding_act_key(binding, act_names)
                found.append({"screen": name, "binding": binding,
                              "act": "key/" + act if act else None,
                              "action": _renforge_control_format_action(action)})
                if len(found) >= limit:
                    return found
        return found


    def _renforge_scene_roots():
        """(layer, displayable) for every entry of the current context's scene lists."""
        try:
            scene_lists = renpy.game.context().scene_lists
        except Exception:
            return []
        layers = getattr(scene_lists, "layers", None) or {}
        roots = []
        for layer_name, layer in layers.items():
            for entry in layer or []:
                displayable = getattr(entry, "displayable", entry)
                roots.append((layer_name, displayable))
        return roots


    def _renforge_render_geometry(max_nodes=_RENFORGE_CONTROL_MAX_NODES):
        """Read completed render occurrences without invoking displayable.render.

        Plain builtins are used throughout: store literals are rollback-tracked
        and would make this walk about a third slower.

        Render.reverse maps children into their parent's coordinate space;
        child offsets are applied after that transform, as in take_focuses.
        The same widget may appear in several render paths.
        """
        render_mod = getattr(getattr(renpy, "display", None), "render", None)
        root = getattr(render_mod, "screen_render", None)
        width, height = _renforge_scene_window()
        result = builtins.dict(occurrences=builtins.dict(), renders=builtins.dict(), modals=builtins.list(),
                               available=root is not None, truncated=False)
        if root is None:
            return result

        def point(matrix, x, y):
            a, b, c, d, tx, ty = matrix
            return (a*x + c*y + tx, b*x + d*y + ty)

        def compose(left, right):
            a, b, c, d, tx, ty = left
            e, f, g, h, ux, uy = right
            return (a*e+c*f, b*e+d*f, a*g+c*h, b*g+d*h,
                    a*ux+c*uy+tx, b*ux+d*uy+ty)

        def clip_polygon(poly, edge_start, edge_end):
            # Clipping edges are oriented around the transformed rectangle.
            ax, ay = edge_start
            bx, by = edge_end
            def side(p):
                return (bx-ax)*(p[1]-ay) - (by-ay)*(p[0]-ax)
            out = builtins.list()
            if not poly:
                return out
            previous = poly[-1]
            ps = side(previous)
            for current in poly:
                cs = side(current)
                if (cs >= 0) != (ps >= 0):
                    fraction = ps / (ps-cs)
                    out.append((previous[0]+fraction*(current[0]-previous[0]),
                                previous[1]+fraction*(current[1]-previous[1])))
                if cs >= 0:
                    out.append(current)
                previous, ps = current, cs
            return out

        def rectangle(matrix, w, h):
            corners = (point(matrix, 0, 0), point(matrix, w, 0),
                       point(matrix, w, h), point(matrix, 0, h))
            if matrix[0]*matrix[3]-matrix[1]*matrix[2] < 0:
                corners = corners[::-1]
            return corners

        drawn = builtins.dict()

        def draws(render, depth=0):
            """True when the subtree blits a texture or draws a mesh."""
            key = id(render)
            if key in drawn:
                return drawn[key]
            drawn[key] = False
            result = bool(getattr(render, "mesh", None))
            for child in getattr(render, "children", ()) or ():
                if result:
                    break
                target = child[0] if child else None
                if hasattr(target, "render_of"):
                    result = depth < 64 and draws(target, depth + 1)
                elif target is not None:
                    result = True
            drawn[key] = result
            return result

        initial = ((0.0, 0.0), (float(width), 0.0),
                   (float(width), float(height)), (0.0, float(height)))
        stack = builtins.list(((root, (1, 0, 0, 1, 0, 0), initial, (), (), None),))
        visited = 0
        while stack and visited < max_nodes:
            render, matrix, clip, path, parents, inherited_reason = stack.pop()
            if id(render) in parents:
                continue
            visited += 1
            reason = inherited_reason
            try:
                w, h = float(render.width), float(render.height)
                corners = rectangle(matrix, w, h)
                if not all(math.isfinite(v) for p in corners for v in p):
                    raise ValueError("non-finite geometry")
                polygon = corners
                for index, edge in enumerate(clip):
                    polygon = clip_polygon(polygon, edge, clip[(index+1) % len(clip)])
                if not clip or getattr(render, "alpha", 1) <= 0 or w <= 0 or h <= 0:
                    polygon = ()
                if polygon and not reason:
                    x = math.floor(min(p[0] for p in polygon))
                    y = math.floor(min(p[1] for p in polygon))
                    right = math.ceil(max(p[0] for p in polygon))
                    bottom = math.ceil(max(p[1] for p in polygon))
                    bounds = builtins.dict(x=x, y=y, width=right-x, height=bottom-y)
                    visible = bounds["width"] > 0 and bounds["height"] > 0
                else:
                    bounds, visible = None, None if reason else False
            except Exception:
                bounds, visible, reason = None, None, "unsupported render geometry"
                corners = ()
            empty = None
            if visible and not draws(render):
                # A full-frame canvas that blits nothing is not on screen. The
                # reason describes this render only; children keep their geometry.
                bounds, visible, empty = None, False, "renders nothing"
            occurrence = builtins.dict(bounds=bounds, visible=visible,
                          bounds_reason=reason or empty or (None if visible else "clipped, transparent, or zero-sized"),
                          render_path=builtins.list(path))
            modal = getattr(render, "modal", False)
            if modal and not callable(modal):
                # Render.take_focuses: this hides focus drawn before it.
                result["modals"].append((tuple(path), "window" if modal == "window" else "full", bounds))
            for widget in getattr(render, "render_of", ()) or ():
                result["occurrences"].setdefault(id(widget), builtins.list()).append(builtins.dict(occurrence))
                result["renders"].setdefault(id(widget), builtins.list()).append((render, matrix, occurrence))
            child_clip = clip
            if corners and not reason:
                xclip = bool(getattr(render, "xclipping", False))
                yclip = bool(getattr(render, "yclipping", False))
                if xclip or yclip:
                    child_clip = builtins.list(clip)
                    # Use local edge indices before orientation normalization.
                    raw = (point(matrix, 0, 0), point(matrix, w, 0),
                           point(matrix, w, h), point(matrix, 0, h))
                    for index in ((0, 2) if yclip else ()) + ((1, 3) if xclip else ()):
                        start, end = raw[index], raw[(index+1) % 4]
                        if matrix[0]*matrix[3]-matrix[1]*matrix[2] < 0:
                            start, end = end, start
                        child_clip = clip_polygon(child_clip, start, end)
            if getattr(render, "alpha", 1) <= 0:
                child_clip = ()
            reverse = getattr(render, "reverse", None)
            local = (1, 0, 0, 1, 0, 0)
            if reverse is not None:
                try:
                    origin = reverse.transform(0, 0)
                    xp, yp = reverse.transform(1, 0), reverse.transform(0, 1)
                    local = (xp[0]-origin[0], xp[1]-origin[1], yp[0]-origin[0], yp[1]-origin[1], origin[0], origin[1])
                    if getattr(reverse, "wdx", 0) or getattr(reverse, "wdy", 0):
                        reason = "perspective render geometry unavailable"
                except Exception:
                    reason = "render transform unavailable"
            for index, child in reversed(builtins.list(enumerate(getattr(render, "children", ()) or ()))):
                if len(child) < 3 or not hasattr(child[0], "render_of"):
                    continue
                child_matrix = compose(matrix, compose((1, 0, 0, 1, child[1], child[2]), local))
                stack.append((child[0], child_matrix, child_clip, path+(index,), parents+(id(render),), reason))
        result["truncated"] = bool(stack)
        return result


    def _renforge_widget_geometry(widget, inventory):
        """A widget's first visible completed-render placement, else its first, else no bounds."""
        occurrences = inventory["geometry"]["occurrences"].get(id(widget), [])
        visible = next((item for item in occurrences if item["visible"] is True), None)
        return visible or (occurrences[0] if occurrences else {
            "bounds": None, "visible": None,
            "bounds_reason": "not in completed render", "render_path": None})


    def _renforge_screen_leaving(screen):
        """True for a screen that is hiding (HIDE) or the old side of a transition (OLD)."""
        screen_module = getattr(renpy.display, "screen", None)
        return getattr(screen, "phase", None) in (getattr(screen_module, "HIDE", 3), getattr(screen_module, "OLD", 4))


    def _renforge_scene_inventory():
        """Walk every layer's displayables once for one control listing or scene_tree.

        Returns ``nodes`` as (node, layer, screen name, screen node, parent
        ids), ``named`` screen widget ids, ``truncated`` and the completed
        render ``geometry``. Screens that are hiding are skipped.
        """
        # Plain builtins: store literals are rollback-tracked and slow here.
        nodes = builtins.list()
        seen = builtins.set()
        named = builtins.dict()
        stack = builtins.list((root, layer, None, None, ()) for layer, root in reversed(_renforge_scene_roots()))
        while stack and len(nodes) < _RENFORGE_CONTROL_MAX_NODES:
            node, layer, screen_name, screen_node, parents = stack.pop()
            if node is None or id(node) in seen or getattr(node, "hiding", False):
                continue
            seen.add(id(node))
            class_name = node.__class__.__name__
            children = builtins.list()
            extra_widgets = builtins.list()
            if class_name == "ScreenDisplayable":
                # Like ScreenDisplayable.find_focusable: a screen that is hiding
                # (HIDE) or the old side of a transition (OLD) takes no input,
                # even when a lingering hide transform keeps it drawn.
                if _renforge_screen_leaving(node):
                    continue
                screen_node = node
                screen_name = _renforge_control_screen_node_name(node) or screen_name
                widgets = getattr(node, "widgets", None)
                if isinstance(widgets, builtins.dict):
                    for key, widget in widgets.items():
                        if isinstance(key, builtins.str) and key.strip():
                            named[id(widget)] = key.strip()
                        extra_widgets.append(widget)
            nodes.append((node, layer, screen_name, screen_node, parents))
            sequence = getattr(node, "children", None)
            if _renforge_control_is_sequence(sequence):
                children.extend(sequence)
            # ImageReference and DynamicImage keep what they draw in target
            # ("show text ..." is one), so follow it too.
            for attr in ("child", "raw_child", "target"):
                child = getattr(node, attr, None)
                if child is not None and (attr != "target" or hasattr(child, "render")):
                    children.append(child)
            children.extend(extra_widgets)
            lineage = parents + (id(node),)
            for child in reversed(children):
                stack.append((child, layer, screen_name, screen_node, lineage))
        return builtins.dict(nodes=nodes, named=named, truncated=bool(stack), geometry=_renforge_render_geometry())


    def _renforge_screen_key(node):
        """A shown screen's key in screen_first_seen.

        The name guards against a freed screen's id being reused by another.
        """
        return (id(node), _renforge_control_screen_node_name(node))

    def _renforge_screen_first_seen(node, layer, known, generation):
        """The generation a screen first appeared in, from ``known`` stamps.

        An unknown screen is new with ``generation``, except one a loaded save
        restored (by name, rebuilt before the first interaction), which was
        shown before the save: -1.
        """
        key = _renforge_screen_key(node)
        if key in known:
            return known[key]
        bridge = _renforge_runtime.bridge
        restored_at, restored = getattr(bridge, "restored_screens", None) or (None, ())
        if generation == restored_at and (key[1], layer) in restored:
            return -1
        return generation

    def _renforge_stamp_screens():
        """Stamp each shown screen with the interaction it first appeared in.

        Runs from the start-interaction hook, so a screen shown during an
        interaction nobody observed still counts as kept up at the next one.
        Screens no longer on a layer are dropped, so their ids are forgotten.
        """
        bridge = _renforge_runtime.bridge
        if bridge is None:
            return
        generation = getattr(bridge, "observe_generation", 0)
        known = getattr(bridge, "screen_first_seen", None) or {}
        stamped = builtins.dict()
        for layer, node in _renforge_scene_roots():
            if node.__class__.__name__ == "ScreenDisplayable":
                stamped[_renforge_screen_key(node)] = _renforge_screen_first_seen(node, layer, known, generation)
        bridge.screen_first_seen = stamped

    def _renforge_collect_interaction(inventory=None):
        """Screens, say dismiss events and truncation for one observe.

        Returns ``(screens, say_dismiss, truncated, screen_nodes)``; each screen
        record says whether it was kept up from an earlier interaction.
        """
        if inventory is None:
            inventory = _renforge_scene_inventory()
        screens = []
        screen_nodes = []
        layers = []
        dismiss = []
        for node, layer, _name, _screen, _parents in inventory["nodes"]:
            class_name = node.__class__.__name__
            if class_name == "SayBehavior":
                for attr in ("dismiss", "dismiss_unfocused"):
                    dismiss.extend(_renforge_observe_event_names(getattr(node, attr, None)))
            if class_name == "ScreenDisplayable":
                screen_nodes.append(node)
                layers.append(layer)
        # The interaction each shown screen object first appeared in. One
        # Ren'Py still shows from an earlier interaction, and that is not
        # this interaction's own (say, menu, call screen), was kept up across
        # lines: a HUD such as a phone or codex button. The start-interaction
        # hook stamps screens (_renforge_stamp_screens); observe adds only a
        # screen an action showed after this interaction started.
        bridge = _renforge_runtime.bridge
        generation = getattr(bridge, "observe_generation", 0) if bridge is not None else 0
        known = getattr(bridge, "screen_first_seen", None) or {}
        first_seen = {}
        added = {}
        for node, layer in zip(screen_nodes, layers):
            key = _renforge_screen_key(node)
            first_seen[key] = _renforge_screen_first_seen(node, layer, known, generation)
            if key not in known:
                added[key] = first_seen[key]
        if bridge is not None and added:
            merged = builtins.dict(known)
            merged.update(added)
            bridge.screen_first_seen = merged
        seen_screens = {}
        for node, layer in zip(screen_nodes, layers):
            kept_up = (getattr(node, "transient", None) is False
                       and first_seen[_renforge_screen_key(node)] < generation)
            _renforge_observe_record_screen(node, layer, screens, seen_screens, kept_up)
        say_dismiss = _renforge_runtime.interaction.normalize_say_dismiss(dismiss)
        return screens, say_dismiss, inventory["truncated"], screen_nodes

    def _renforge_ensure_after_load_hook():
        """Keep the restored-screen hook in config.after_load_callbacks.

        A game may assign its own list during init, after the bridge added
        the hook (``config.after_load_callbacks = [after_load_setup]``).
        """
        after_load = getattr(renpy.config, "after_load_callbacks", None)
        if isinstance(after_load, builtins.list) and not any(
                getattr(callback, "__name__", "") == "_renforge_mark_restored_screens"
                for callback in after_load):
            after_load.append(_renforge_mark_restored_screens)

    def _renforge_mark_restored_screens():
        """Screens a save restores were shown before it was made, so kept up.

        Loading builds new screen objects, which would otherwise look shown by
        the first interaction after the load.
        """
        bridge = _renforge_runtime.bridge
        if bridge is None:
            return
        try:
            layers = renpy.game.context().scene_lists.layers
        except Exception:
            return
        first_seen = builtins.dict(getattr(bridge, "screen_first_seen", None) or {})
        names = builtins.set()
        for layer, entries in layers.items():
            for entry in entries:
                node = getattr(entry, "displayable", None)
                if node.__class__.__name__ == "ScreenDisplayable":
                    first_seen[_renforge_screen_key(node)] = -1
                    names.add((_renforge_control_screen_node_name(node), layer))
        bridge.screen_first_seen = first_seen
        # Ren'Py can rebuild a restored screen before the first interaction
        # (changing language on load), so its name counts for that one.
        bridge.restored_screens = (getattr(bridge, "observe_generation", 0) + 1, names)

    def _renforge_observe_record_screen(node, layer_name, screens, seen_screens, kept_up=False):
        """Append one shown screen's name, layer, modal flag and ``kept_up`` to ``screens``, once per (name, layer)."""
        name = getattr(node, "screen_name", None)
        if _renforge_control_is_sequence(name):
            name = name[0] if name else None
        if not isinstance(name, builtins.str) or not name:
            return
        layer = getattr(node, "layer", None)
        if not isinstance(layer, builtins.str):
            layer = layer_name if isinstance(layer_name, builtins.str) else None
        key = (name, layer)
        if key in seen_screens:
            return
        seen_screens[key] = True
        modal = getattr(node, "modal", False)
        screens.append({
            "name": name,
            "layer": layer,
            "modal": modal is True and not callable(modal),
            "kept_up": bool(kept_up),
        })


    def _renforge_control_text_string(node, max_chars=_RENFORGE_READOUT_TEXT_LIMIT):
        """The text a displayable shows (its self-voicing text, else its ``text``), tags removed, up to ``max_chars``."""
        raw = None
        tts = getattr(node, "_tts_all", None)
        if callable(tts):
            try:
                raw = tts(False)
            except TypeError:
                try:
                    raw = tts()
                except Exception:
                    raw = None
            except Exception:
                raw = None
        if not raw:
            raw = getattr(node, "text", None)
        if _renforge_control_is_sequence(raw):
            parts = []
            for part in raw:
                if isinstance(part, builtins.str):
                    parts.append(part)
            raw = "".join(parts)
        if not isinstance(raw, builtins.str):
            return None
        text = _renforge_strip_say_tags(raw)
        if not text:
            return None
        if max_chars is not None and len(text) > max_chars:
            text = text[: max_chars - 3] + "..."
        return text


    def _renforge_observe_readout(blocked, inventory=None):
        """(records, truncated): text on screen outside the listed controls, up to the readout limit."""
        if inventory is None:
            inventory = _renforge_scene_inventory()
        records = []
        truncated = False
        for node, _layer, screen_name, _screen_node, parents in inventory["nodes"]:
            if node.__class__.__name__ != "Text" or id(node) in blocked or any(parent in blocked for parent in parents):
                continue
            text = _renforge_control_text_string(node)
            if not text:
                continue
            # Text the completed render clips away (a viewport scrolled past it)
            # is not on screen. Unknown visibility (no geometry) is kept.
            geometry = _renforge_widget_geometry(node, inventory)
            if geometry["visible"] is False:
                continue
            if len(records) >= _RENFORGE_READOUT_LIMIT:
                truncated = True
                break
            record = {"screen": screen_name, "text": text}
            bounds = geometry["bounds"]
            if bounds is not None:
                record["bounds"] = bounds
            records.append(record)
        return records, truncated

    def _renforge_transition_pending():
        """Whether a transition is still playing on any layer (an unstarted or endless one counts)."""
        # Ren'Py keeps ongoing_transition until the interaction ends, including
        # for a dict `with` that only schedules a layer dissolve onto the next
        # say. The line is past the fade once the shown instance has played
        # for its delay. An unstarted or endless transition stays pending.
        try:
            interface = renpy.display.interface
            ongoing = getattr(interface, "ongoing_transition", None)
        except Exception:
            return False
        if not ongoing:
            return False
        if not isinstance(ongoing, builtins.dict):
            return True
        try:
            now = getattr(interface, "frame_time", None)
            started = getattr(interface, "transition_time", None) or {}
            shown = getattr(interface, "instantiated_transition", None) or {}
        except Exception:
            return True
        for layer in ongoing:
            start = started.get(layer) if isinstance(started, builtins.dict) else None
            inst = shown.get(layer) if isinstance(shown, builtins.dict) else None
            if start is None or inst is None or now is None:
                return True
            delay = getattr(inst, "delay", None)
            if not isinstance(delay, (builtins.int, builtins.float)) or isinstance(delay, bool):
                return True
            try:
                if (now - start) < delay:
                    return True
            except Exception:
                return True
        return False

    # A timed pause this short ends by itself; one that is longer is a place
    # the player waits, and the agent may dismiss it.
    _RENFORGE_SHORT_PAUSE_SECONDS = 5.0
    # A pause returns only on a frame drawn after its delay, so it can outlive
    # its delay a little (`with dissolve` at startup); a modal screen can hold
    # it indefinitely, so stop waiting after this grace.
    _RENFORGE_PAUSE_GRACE_SECONDS = 1.0

    def _renforge_short_pause_pending():
        """True while a short `pause N` or `with` interaction has yet to end.

        interact_core adds a PauseBehavior to the root widget, outside every
        layer, so look for it in the top of the last drawn frame. Screens on
        top can still be clickable while the script is about to move on
        (for example `show black` + `pause 0.5` + `jump`).
        """
        render_mod = getattr(getattr(renpy, "display", None), "render", None)
        root = getattr(render_mod, "screen_render", None)
        pause_type = getattr(getattr(renpy.display, "behavior", None), "PauseBehavior", None)
        interface = getattr(renpy.display, "interface", None)
        started = getattr(interface, "interact_time", None)
        get_time = getattr(getattr(renpy.display, "core", None), "get_time", None)
        if root is None or not isinstance(pause_type, type) or not started or not callable(get_time):
            return False
        stack = [(root, 0)]
        while stack:
            render, depth = stack.pop()
            for shown in getattr(render, "render_of", ()) or ():
                if isinstance(shown, pause_type):
                    delay = getattr(shown, "delay", None)
                    if (isinstance(delay, (builtins.int, builtins.float)) and not isinstance(delay, bool)
                            and 0 < delay <= _RENFORGE_SHORT_PAUSE_SECONDS):
                        try:
                            # interact_time restarts with the interaction, which
                            # a game can restart again and again; a pause can
                            # still last no longer than its delay from when it
                            # was first seen.
                            seen = getattr(_renforge_runtime, "pause_first_seen", None)
                            if not seen or seen[0] is not shown:
                                seen = (shown, get_time())
                                _renforge_runtime.pause_first_seen = seen
                            limit = delay + _RENFORGE_PAUSE_GRACE_SECONDS
                            if get_time() - started < limit and get_time() - seen[1] < limit:
                                return True
                        except Exception:
                            pass
            if depth < 3:
                for child in getattr(render, "children", ()) or ():
                    target = child[0] if child else None
                    if hasattr(target, "render_of"):
                        stack.append((target, depth + 1))
        return False

    def _renforge_first_parse_error():
        """The first non-blank line of Ren'Py's parse errors, or None."""
        errors = getattr(getattr(renpy, "parser", None), "parse_errors", None)
        for error in errors or ():
            for line in builtins.str(error).splitlines():
                if line.strip():
                    return line.strip()
        return None

    def _renforge_call_sites():
        """The return points of the running context's calls, innermost last."""
        try:
            stack = renpy.game.context().return_stack
            return builtins.tuple(builtins.repr(name) for name in stack)
        except Exception:
            return ()

    def _renforge_seen_current():
        """Whether the current statement already finished once since launch.

        Ren'Py marks a statement seen when it completes (seen_session), so a
        repeated line, menu, or hub reads true; loading a save does not reset it.
        """
        try:
            return bool(renpy.game.context().seen_current(False))
        except Exception:
            return None

    def _renforge_observe_stability():
        """(stable, reason): whether the current interaction is drawn and settled, else transition, pause or not_ready."""
        transition = _renforge_transition_pending()
        interacting = False
        try:
            interacting = bool(renpy.game.context().interacting)
        except Exception:
            interacting = False
        if transition:
            return False, "transition"
        bridge = _renforge_runtime.bridge
        if bridge is not None and getattr(bridge, "say_ended_generation", None) == bridge.observe_generation:
            return False, "not_ready"
        if not interacting or getattr(renpy.display.interface, "restart_interaction", False):
            return False, "not_ready"
        # Ren'Py sets interact_time on an interaction's first drawn frame and
        # clears it when the interaction ends. Before that frame the capture
        # and geometry still show the previous interaction.
        if getattr(renpy.display.interface, "interact_time", True) is None:
            return False, "not_ready"
        if _renforge_short_pause_pending():
            return False, "pause"
        return True, None


    def _renforge_engine_main_menu():
        """True at the engine's main menu, False in gameplay, None when unknown.

        Reads engine context flags, never game-defined screen or label names.
        """
        try:
            context = renpy.context()
            main_menu = getattr(context, "_main_menu", None)
            if not isinstance(main_menu, bool):
                main_menu = getattr(renpy.store, "main_menu", None)
        except Exception:
            main_menu = None
        return main_menu if isinstance(main_menu, bool) else None

    def _renforge_commit_ending():
        """Confirm a pending script return as the ending once the main menu is up.

        Called from the start-interaction hook, so the ``ending`` event fires
        once whether or not anything observes, and before the player can
        start a new game. Observe only reads the result.
        """
        bridge = _renforge_runtime.bridge
        if bridge is None or bridge.pending_ending is None or _renforge_engine_main_menu() is not True:
            return
        bridge.ending_counter += 1
        bridge.ending = dict(bridge.pending_ending, id=bridge.ending_counter)
        bridge.pending_ending = None
        bridge.push_event("ending", bridge.ending)

    def _renforge_game_lifecycle():
        """The game's phase (playing, main_menu, ended, unknown) and its ending; a pure read."""
        bridge = _renforge_runtime.bridge
        main_menu = _renforge_engine_main_menu()
        if main_menu is None:
            return {"phase": "unknown", "ending": None}
        ending = bridge.ending if main_menu and bridge is not None else None
        return {"phase": "ended" if ending else "main_menu" if main_menu else "playing",
                "ending": ending}

    def _renforge_input_candidates(inventory, pairs):
        """Report opaque event implementations without interpreting game code."""
        handled = {id(getattr(focus, "widget", None)) for focus, record in pairs if record.get("operations")}
        known = tuple(cls for cls in (getattr(getattr(renpy.display, module, None), name, None)
                                      for module, name, _role in _RENFORGE_ENGINE_WIDGETS)
                      if isinstance(cls, type))
        candidates = []
        unclassified = False
        for node, layer, name, screen, _parents in inventory["nodes"]:
            if id(node) in handled or (known and isinstance(node, known)):
                continue
            owner = next((cls for cls in type(node).__mro__ if "event" in vars(cls)), None)
            if owner is None or owner.__module__.startswith("renpy."):
                continue
            if not callable(vars(owner)["event"]):
                continue
            geometry = _renforge_widget_geometry(node, inventory)
            blocked = bool(_renforge_engine_modal_blocked(node, inventory))
            # A handler that draws at most one pixel cannot be pointed at: it
            # listens for keys, and dialogue still advances past it.
            bounds = geometry["bounds"] or {}
            pointer = not (geometry["visible"] is True and
                           bounds.get("width", 0) * bounds.get("height", 0) <= 1)
            relevant = geometry["visible"] is not False and not blocked and pointer
            unclassified = unclassified or relevant
            if len(candidates) >= _RENFORGE_CONTROL_MAX_CANDIDATES:
                unclassified = True
                break
            if geometry["visible"] is False or not pointer:
                # Hidden or one-pixel handlers (gamepad and key listeners) have
                # nothing to point at, and dialogue advances past them.
                continue
            candidates.append({"screen": name, "layer": layer,
                "source": _renforge_source_location(node),
                "class": "%s.%s" % (type(node).__module__, type(node).__name__),
                "reason": "custom event handler; input semantics and eligibility unknown",
                "bounds": geometry["bounds"], "bounds_reason": geometry["bounds_reason"],
                "visible": geometry["visible"], "modal_blocked": blocked,
                "occurrences": inventory["geometry"]["occurrences"].get(id(node), [])})
        return candidates, unclassified


    def _renforge_observe_statement_label(bridge):
        """(statement, label): the running statement as {"file", "line"} and the label holding it.

        Either is None when unknown.
        """
        statement = None
        try:
            filename, line = renpy.get_filename_line()
            file_name = filename if isinstance(filename, str) else None
            line_no = line if isinstance(line, builtins.int) and not isinstance(line, bool) else None
            if file_name is not None or line_no is not None:
                statement = {"file": file_name, "line": line_no}
        except Exception:
            statement = None
        # The label holding the statement that is running. The last label
        # entered goes stale when a call returns, and after a load whose
        # after_load label calls others.
        try:
            label = (_renforge_enclosing_label(statement["file"], statement["line"], falls_through=True)
                     if statement else None)
        except Exception:
            label = None
        if label is None and bridge is not None:
            label = bridge.current_label if isinstance(bridge.current_label, str) else None
        return statement, label

    def _renforge_observe_game_error(bridge, screens):
        """The game's error from Ren'Py's own error screen, or None when none is showing."""
        # Ren'Py's own error screen: the game raised an exception and waits
        # for Rollback, Ignore, or Quit.
        shown = {screen.get("name") for screen in screens}
        if "_exception" in shown:
            return builtins.dict(getattr(bridge, "last_exception", None) or {"message": None})
        if "_parse_errors" in shown:
            # The scripts do not parse; Ren'Py lists why in errors.txt.
            return {"message": _renforge_first_parse_error(), "traceback_file": "errors.txt"}
        return None

    def _renforge_observe_elements(pairs):
        """(elements, blocked): each pair's record without its center, and the widget ids readout skips."""
        elements = []
        blocked = set()
        for focus, record in pairs:
            copied = dict(record)
            copied.pop("center", None)
            elements.append(copied)
            widget = getattr(focus, "widget", None)
            # A viewport's text is content to read; controls inside it are
            # blocked on their own.
            if widget is not None and _renforge_control_normalize_role(record.get("role")) != "viewport":
                blocked.add(id(widget))
        return elements, blocked

    def _renforge_observation_id(reply, pairs):
        """The hash of an observation's screens and controls; it changes when either does."""
        identity = {
            "session_id": reply["session_id"], "interaction": reply["interaction"],
            "screens": reply["screens"], "elements": reply["elements"], "say_dismiss": reply["say_dismiss"],
            "input_candidates": reply["input_candidates"],
            "lifecycle": reply["lifecycle"],
            "widgets": [id(getattr(focus, "widget", None)) for focus, _record in pairs],
            "actions": [id(_renforge_focus_identity_action(focus)) for focus, _record in pairs],
            "effects": [_renforge_focus_identity_effects(focus) for focus, _record in pairs],
            "input_values": [getattr(getattr(focus, "widget", None), "content", None)
                             for focus, record in pairs if record.get("role") == "input"],
        }
        return hashlib.sha256(
            json.dumps(identity, sort_keys=True, default=lambda value: None).encode("utf-8")
        ).hexdigest()

    def _renforge_observe_screenshot(reply):
        """Add the current frame to ``reply``: PNG bytes, hashes and the ``frame`` descriptor.

        ``frame_hash`` stays None when the capture fails.
        """
        try:
            data = renpy.screenshot_to_bytes(None)
            reply["screenshot_base64"] = base64.b64encode(data).decode("ascii")
            reply["sha256"] = hashlib.sha256(data).hexdigest()
            reply["frame_hash"] = reply["sha256"]
            width, height = _renforge_png_dimensions(data)
            reply["frame_id"] = reply["sha256"]
            reply["frame"] = {
                "frame_id": reply["frame_id"], "session_id": reply["session_id"],
                "width": width, "height": height,
                "original_width": width, "original_height": height,
                "logical_width": renpy.config.screen_width,
                "logical_height": renpy.config.screen_height,
            }
        except Exception:
            reply["frame_hash"] = None


    def _renforge_observe_raw(screenshot, with_pairs=False, include_readout=True):
        """The bridge's observation of the current interaction, before classification.

        Reads stability, statement, label, lifecycle, dialogue, screens,
        controls, readout, input candidates and key bindings; changes no game
        state. ``with_pairs`` also returns the (focus, record) pairs that
        select_choice uses.
        """
        bridge = _renforge_runtime.bridge
        interaction = 0
        if bridge is not None:
            interaction = int(getattr(bridge, "observe_generation", 0) or 0)
        stable, reason = _renforge_observe_stability()
        inventory = _renforge_scene_inventory()
        screens, say_dismiss, walk_truncated, screen_nodes = _renforge_collect_interaction(inventory)
        # The say screen the line came from: only its texts repeat the line.
        dialogue_source = {}
        dialogue = _renforge_observe_dialogue(screen_nodes, say_dismiss, dialogue_source)
        dialogue_screen = dialogue_source.get("screen") if dialogue else None
        reveal_flags = [getattr(node.widgets.get("what"), "slow", None)
                        for node in screen_nodes
                        if isinstance(getattr(node, "widgets", None), builtins.dict) and "what" in node.widgets]
        text_revealing = any(flag is True for flag in reveal_flags) if reveal_flags else None
        pairs, focus_truncated = _renforge_control_focus_pairs(inventory)
        candidates, unclassified = _renforge_input_candidates(inventory, pairs)
        elements, blocked = _renforge_observe_elements(pairs)
        # The say window's who/what widgets are the dialogue: leave them out
        # of readout here, before its text limit shortens a long line past
        # the host's comparison with the dialogue.
        if dialogue:
            blocked.update(id(widget) for widget in dialogue_source.get("widgets") or ())
        readout, readout_truncated = _renforge_observe_readout(blocked, inventory) if include_readout else ([], False)
        overlay = []
        try:
            for name in list(renpy.config.overlay_screens):
                if isinstance(name, str) and name:
                    overlay.append(name)
        except Exception:
            overlay = []
        statement, label = _renforge_observe_statement_label(bridge)
        reply = {
            "ok": True,
            "interaction": interaction,
            "stable": stable,
            "unstable_reason": reason,
            "statement": statement,
            "label": label,
            "lifecycle": _renforge_game_lifecycle(),
            "dialogue": dialogue,
            "dialogue_screen": dialogue_screen,
            "text_revealing": text_revealing,
            "screens": screens,
            "say_dismiss": say_dismiss,
            "overlay_screens": overlay,
            "elements": elements,
            "readout": readout,
            "input_candidates": candidates,
            "keys": _renforge_key_bindings(inventory),
            "omitted": {
                "focus_truncated": bool(focus_truncated),
                "unclassified": bool(walk_truncated or unclassified or inventory["geometry"]["truncated"]),
                "readout_truncated": readout_truncated,
            },
            "frame_hash": None,
            # Dialogue and readout text has its tags stripped here; the host
            # must not strip it again (an escaped brace would be lost).
            "plain_text": True,
            # The last event pushed before this frame: the host's transcript
            # puts each event before or after the frames it saw.
            "event_seq": int(getattr(bridge, "event_seq", 0) or 0) if bridge is not None else 0,
        }
        reply["session_id"] = bridge.session_id if bridge is not None else None
        reply["say_id"] = getattr(bridge, "say_id", None)
        reply["seen"] = _renforge_seen_current()
        game_error = _renforge_observe_game_error(bridge, screens)
        if game_error is not None:
            reply["game_error"] = game_error
        if bridge is not None and bridge.progression is not None:
            reply["progression"] = _renforge_progress_public(bridge.progression)
        reply["observation_id"] = _renforge_observation_id(reply, pairs)
        if bridge is not None:
            # act accepts an id from one of these while its control is unchanged.
            recent = getattr(bridge, "recent_observations", None) or builtins.dict()
            recent.pop(reply["observation_id"], None)
            recent[reply["observation_id"]] = (reply["session_id"], interaction,
                                               _renforge_control_fingerprints(pairs))
            while len(recent) > 16:
                recent.pop(next(iter(recent)))
            bridge.recent_observations = recent
        if screenshot:
            _renforge_observe_screenshot(reply)
        return (reply, pairs) if with_pairs else reply


    def _renforge_location_tuple(location):
        """Normalize a ``(file, line)`` pair; None when the value is not one."""
        if not _renforge_control_is_sequence(location) or len(location) < 2:
            return None
        try:
            filename = builtins.str(location[0])
            # Ren'Py 8.0 records compiled scripts under their .rpyc name; report the source name.
            if filename.endswith(".rpyc"):
                filename = filename[:-1]
            return (filename, builtins.int(location[1]))
        except (TypeError, ValueError):
            return None


    def _renforge_explain_loc(node):
        """``{"file", "line"}`` for script nodes and screen-language nodes."""
        pair = None
        filename = getattr(node, "filename", None)
        linenumber = getattr(node, "linenumber", None)
        if filename is not None and linenumber is not None:
            pair = _renforge_location_tuple((filename, linenumber))
        if pair is None:
            pair = _renforge_location_tuple(getattr(node, "location", None))
        if pair is None:
            return None
        return {"file": pair[0], "line": pair[1]}


    def _renforge_explain_namemap():
        """The loaded script's name-to-node map (labels and statements), or an empty dict."""
        script = getattr(getattr(renpy, "game", None), "script", None)
        namemap = getattr(script, "namemap", None)
        return namemap if namemap is not None else {}


    def _renforge_label_last_line(label, first):
        """The last line of a label's block, from Ren'Py's own walk of it."""
        last = [first]

        def visit(node):
            line = getattr(node, "linenumber", None)
            if isinstance(line, builtins.int) and not isinstance(line, bool) and line > last[0]:
                last[0] = line

        def walk(node):
            # Without get_children: a block, and the blocks of if/menu entries.
            visit(node)
            for child in getattr(node, "block", None) or ():
                walk(child)
            for entry in list(getattr(node, "entries", None) or ()) + list(getattr(node, "items", None) or ()):
                if _renforge_control_is_sequence(entry) and entry and _renforge_control_is_sequence(entry[-1]):
                    for child in entry[-1]:
                        walk(child)

        try:
            label.get_children(visit)
        except Exception:
            walk(label)
        return last[0]


    def _renforge_label_lines():
        """``{file: [(first, last, label), ...]}`` by first line, rebuilt when the script reloads.

        Ren'Py's own return-point labels (``_call_<label>_<n>``) are left out:
        they name a call site, not the label a player is in.
        """
        script = getattr(getattr(renpy, "game", None), "script", None)
        namemap = _renforge_explain_namemap()
        key = (id(script), len(namemap))
        # Kept on the runtime module, outside the store, so saves and
        # rollback never carry it.
        cache = getattr(_renforge_runtime, "label_lines", None)
        if cache is not None and cache[0] == key:
            return cache[1]
        labels = builtins.dict()
        for name_key, value in list(namemap.items()):
            if value.__class__.__name__ != "Label":
                continue
            name = name_key if isinstance(name_key, builtins.str) else getattr(value, "name", None)
            if not isinstance(name, builtins.str) or name.startswith("_call_"):
                continue
            where = _renforge_explain_loc(value)
            if where:
                labels.setdefault(where["file"], builtins.list()).append(
                    (where["line"], _renforge_label_last_line(value, where["line"]), name))
        for entries in labels.values():
            entries.sort()
        _renforge_runtime.label_lines = (key, labels)
        return labels


    def _renforge_enclosing_label(file_name, line, falls_through=False):
        """The innermost label whose block holds ``file_name:line``, or None.

        A top-level define, screen, or init block after a label is in no label.
        A story statement outside every label block (``label start:`` with an
        empty block, the story written unindented below it) is reached by
        falling through the label before it; ``falls_through`` names that
        label.
        """
        if not isinstance(file_name, builtins.str) or not isinstance(line, builtins.int):
            return None
        if file_name.endswith(".rpyc"):
            file_name = file_name[:-1]
        enclosing = None
        preceding = None
        for first, last, name in _renforge_label_lines().get(file_name, ()):
            if first > line:
                break
            preceding = name
            if line <= last:
                enclosing = name
        if enclosing is None and falls_through:
            return preceding
        return enclosing



    def _renforge_h_observe(payload):
        """Return the raw observation of the current interaction, with a PNG capture when ``screenshot`` is true."""
        payload = payload or {}
        return _renforge_observe_raw(bool(payload.get("screenshot")))


    def _renforge_h_dismiss_if(payload):
        """Queue ``dismiss`` only when ``guard_dismiss`` accepts a fresh frame.

        ``past_optional_controls`` and ``allow_pause`` opt in only when they are
        literally true; ``allow_pause`` lets a line held by a pending pause be
        clicked once (the stuck-pause nudge)."""
        payload = payload or {}
        raw = _renforge_observe_raw(False, include_readout=False)
        snapshot = _renforge_runtime.interaction.classify(raw)
        refusal = _renforge_runtime.interaction.guard_dismiss(
            snapshot, payload.get("interaction"), session_id=payload.get("session_id"),
            observation_id=payload.get("observation_id"),
            past_optional_controls=payload.get("past_optional_controls") is True,
            allow_pause=payload.get("allow_pause") is True)
        if refusal:
            return {"ok": False, "error": refusal, "interaction": raw["interaction"]}
        renpy.exports.queue_event("dismiss")
        return {"ok": True, "interaction": raw["interaction"]}

    def _renforge_progress_public(operation):
        """The operation as observe and the progression command report it.

        ``id``, ``active``, ``stop`` and ``steps``, plus ``error`` (the fault
        text) when a bridge fault ended it with stop ``error``.
        """
        public = {key: operation[key] for key in ("id", "active", "stop", "steps")}
        if operation.get("error"):
            public["error"] = operation["error"]
        return public

    _RENFORGE_PROGRESS_PERIODIC_MS = 5
    _RENFORGE_PROGRESS_RECLICK_S = 0.3


    def _renforge_periodic_interval(ms=None):
        """Set the engine's periodic timer; None restores its own interval."""
        core = getattr(renpy.display, "core", None)
        event = getattr(core, "PERIODIC", None)
        timer = getattr(getattr(pygame, "time", None), "set_timer", None)
        if event is None or not callable(timer):
            return
        try:
            timer(event, int(ms if ms is not None else getattr(core, "PERIODIC_INTERVAL", 50)))
        except Exception:
            pass


    def _renforge_progress_finish(reason):
        """End the active progression with stop ``reason``, restoring the skip
        state, skip delay, periodic timer and preferences it changed."""
        bridge = _renforge_runtime.bridge
        operation = bridge.progression if bridge is not None else None
        if operation is None or not operation["active"]:
            return
        operation["active"] = False
        operation["stop"] = reason
        _renforge_periodic_interval(None)
        # Owned skip never leaks beyond the operation. Native fast mode can
        # bypass interaction checks, so only native slow skip is used here.
        renpy.config.skipping = None
        # The operation's skipping was its own, not the player's: the skip
        # watcher reports no skip.stopped for it.
        bridge.prev_skipping = None
        if operation.get("skip_delay") is not None:
            renpy.config.skip_delay = operation["skip_delay"]
        prefs = operation["preferences"]
        for name, value in operation["saved_preferences"].items():
            setattr(prefs, name, value)

    def _renforge_progress_tick():
        """Run one progression check; a bridge fault in it never reaches the game.

        The check runs on the engine's periodic callback, outside any request.
        A fault there (an observation or classification that raises) would
        show the game's error screen, so it ends the progression instead, with
        the settings restored, stop ``error`` and the fault text in
        ``error``. Script control flow passes through.
        """
        try:
            _renforge_progress_check()
        except Exception as exc:
            if _renforge_is_script_control_flow(exc):
                raise
            bridge = _renforge_runtime.bridge
            operation = bridge.progression if bridge is not None else None
            if operation is not None and operation["active"]:
                operation["error"] = _renforge_fault_text(exc)
            _renforge_progress_finish("error")

    def _renforge_fault_text(exc):
        """``Type: message`` for a bridge fault, cut to 300 characters (game data can be huge)."""
        try:
            text = "%s: %s" % (type(exc).__name__, exc)
        except Exception:
            text = type(exc).__name__
        if len(text) > 300:
            text = text[:297] + "..."
        return text

    def _renforge_progress_skip():
        """Turn native slow skip on for the current line.

        Turning skip on programmatically must schedule the engine's
        TIMEEVENT, as its keymap toggle normally restarts the interaction."""
        renpy.config.skipping = "slow"
        schedule = getattr(renpy.display.interface, "timeout", None)
        if callable(schedule):
            schedule(0)

    def _renforge_progress_check():
        """Advance the active progression by one check; runs on every drain.

        Stops it (``timeout``, ``max_steps``, ``loop``, ``unsupported`` or a
        decision boundary from the interaction contract) or lets the engine
        skip the current line with native slow skip, clicking instead when
        the game has turned skipping off. Pauses and transitions are skipped
        without judging the screens behind them."""
        bridge = _renforge_runtime.bridge
        operation = bridge.progression if bridge is not None else None
        if operation is None or not operation["active"]:
            return
        if time.monotonic() >= operation["deadline"]:
            _renforge_progress_finish("timeout")
            return
        if operation["steps"] >= operation["max_steps"]:
            _renforge_progress_finish("max_steps")
            return
        # This line was already checked and is skipping; the engine ends it
        # after its skip delay. Another full check would only repeat it,
        # unless the screens are being rebuilt within the same interaction.
        if (operation["enabled_generation"] == bridge.observe_generation
                and (renpy.config.skipping == "slow"
                     or time.monotonic() - (operation.get("clicked") or 0) < _RENFORGE_PROGRESS_RECLICK_S)
                and not getattr(renpy.display.interface, "restart_interaction", False)):
            return
        operation["clicked"] = None
        raw = _renforge_observe_raw(False, include_readout=False)
        if not raw["stable"]:
            if (raw.get("unstable_reason") in ("pause", "transition")
                    and getattr(renpy.config, "allow_skipping", True)
                    and getattr(renpy.store, "_skipping", True)):
                # The game moves on by itself, and skipping ends pauses and
                # transitions as Ren'Py's own skip does. Never judge the
                # screens behind it: they may be about to go (a
                # "show black; pause 0.5; jump" leaves the old hub up).
                operation["enabled_generation"] = bridge.observe_generation
                _renforge_progress_skip()
                return
            renpy.config.skipping = None
            return
        snapshot = _renforge_runtime.interaction.classify(raw)
        boundary = _renforge_runtime.interaction.progression_boundary(snapshot)
        if boundary is not None:
            _renforge_progress_finish(boundary)
            return
        if snapshot["forward"] == "dismiss":
            # Reaching a line already passed in this operation is a loop the
            # player must break (a prompt over a map, a retry after a bad
            # ending): hand control back instead of going round again.
            # The same statement showing the same words, run again; a scripted
            # loop that counts ("Line [n].") moves on by itself and is not one.
            # A line paused with {w} shows again from the same run of its say
            # statement (same say_id), so it is not one either.
            # A subroutine called from different places (a shared voice label each
            # scene line calls) runs its line again as the story moves on, so
            # where it was called from is part of the spot.
            where = raw.get("statement") or {}
            words = raw.get("dialogue") or {}
            spot = (where.get("file"), where.get("line"), raw.get("label"), words.get("who"), words.get("what"),
                    _renforge_call_sites())
            if where.get("file") is not None:
                said = operation["visited"].get(spot)
                if said is not None and said != bridge.say_id:
                    _renforge_progress_finish("loop")
                    return
                operation["visited"][spot] = bridge.say_id
            operation["enabled_generation"] = bridge.observe_generation
            # Save the rendered copy before the engine moves to another line.
            dialogue = raw.get("dialogue")
            if dialogue:
                for event in reversed(bridge.events):
                    if event.get("type") == "say" and event.get("say_id") == bridge.say_id:
                        event.update(dialogue)
                        # The observed copy has its text tags removed already.
                        event["plain_text"] = True
                        break
            if not getattr(renpy.config, "allow_skipping", True) or not getattr(renpy.store, "_skipping", True):
                # The game turned skipping off (in a battle, say): click
                # through the line as a player would.
                # A click in the line's first frames can be dropped; the
                # line still being up later means it was, so click again.
                renpy.config.skipping = None
                operation["clicked"] = time.monotonic()
                renpy.exports.queue_event("dismiss")
                return
            _renforge_progress_skip()
        else:
            # Hard/timed pauses are allowed to elapse without forcing input.
            renpy.config.skipping = None

    def _renforge_h_progression(payload):
        """Start, poll or stop a bounded skip through dialogue the bridge owns.

        ``action: "start"`` takes an ``id``, the observation's
        ``interaction``/``session_id``/``observation_id``, ``max_steps``
        (1-200), ``timeout`` (0.05-120 s) and optional ``expires_at`` (epoch
        seconds); ``"status"`` and ``"stop"`` (optional ``reason``, default
        ``cancelled``) take the same ``id``. Replies ``{"ok": True,
        "progression": {"id", "active", "stop", "steps"}}``. Errors:
        ``stale_operation``, ``invalid_operation``, ``progression_busy``,
        ``invalid_budget``, ``expired``, ``already_skipping``,
        ``unsupported`` and the interaction contract's identity guards."""
        payload = payload or {}
        bridge = _renforge_runtime.bridge
        operation = bridge.progression
        operation_id = payload.get("id")
        if payload.get("action") == "status":
            # Cheap poll while an operation runs: no observation is built.
            if operation is None or operation["id"] != operation_id:
                return {"ok": False, "error": "stale_operation"}
            return {"ok": True, "progression": _renforge_progress_public(operation)}
        if payload.get("action") == "stop":
            if operation is None or operation["id"] != operation_id:
                return {"ok": False, "error": "stale_operation"}
            _renforge_progress_finish(payload.get("reason", "cancelled"))
            return {"ok": True, "progression": _renforge_progress_public(operation)}
        if payload.get("action") != "start" or not isinstance(operation_id, builtins.str) or not operation_id:
            return {"ok": False, "error": "invalid_operation"}
        if operation is not None and operation["active"]:
            return {"ok": False, "error": "progression_busy"}
        max_steps, timeout = payload.get("max_steps"), payload.get("timeout")
        if type(max_steps) is not builtins.int or not 1 <= max_steps <= 200:
            return {"ok": False, "error": "invalid_budget"}
        if not _renforge_runtime.interaction.is_real_number(timeout) or not 0.05 <= timeout <= 120:
            return {"ok": False, "error": "invalid_budget"}
        expires_at = payload.get("expires_at")
        # The lease ends a fixed time after this reading of the clock, so the
        # observation below spends the budget rather than extending it.
        started = time.monotonic()
        if expires_at is not None:
            if not _renforge_runtime.interaction.is_real_number(expires_at):
                return {"ok": False, "error": "invalid_budget"}
            timeout = min(timeout, expires_at - time.time())
            if timeout <= 0:
                return {"ok": False, "error": "expired"}
        deadline = started + timeout
        raw = _renforge_observe_raw(False, include_readout=False)
        refusal = _renforge_runtime.interaction.guard_identity(raw, payload.get("interaction"),
            session_id=payload.get("session_id"), observation_id=payload.get("observation_id"))
        if refusal:
            return {"ok": False, "error": refusal}
        if getattr(renpy.config, "skipping", None):
            return {"ok": False, "error": "already_skipping"}
        prefs = getattr(renpy.store, "_preferences", None)
        if prefs is None:
            return {"ok": False, "error": "unsupported"}
        saved = {name: getattr(prefs, name) for name in ("skip_unseen", "skip_after_choices", "transitions", "text_cps") if hasattr(prefs, name)}
        if "skip_unseen" not in saved or "skip_after_choices" not in saved:
            return {"ok": False, "error": "unsupported"}
        if time.monotonic() >= deadline:
            # The budget (``timeout``, or the caller's ``expires_at``) ended
            # while the frame was read: nothing has changed yet.
            return {"ok": False, "error": "expired"}
        bridge.progression = {
            "id": operation_id, "active": True, "stop": None, "steps": 0,
            "deadline": deadline, "max_steps": max_steps,
            "preferences": prefs, "saved_preferences": saved, "enabled_generation": None,
            "skip_delay": getattr(renpy.config, "skip_delay", None),
            "visited": builtins.dict(), "clicked": None,
        }
        # Games may hold each skipped line on screen (one uses
        # 150 ms); each line is already checked after it draws.
        if bridge.progression["skip_delay"] is not None:
            renpy.config.skip_delay = 0
        prefs.skip_unseen = True
        prefs.skip_after_choices = False
        if "transitions" in saved:
            prefs.transitions = 0
        if "text_cps" in saved:
            prefs.text_cps = 0
        # Check each new line within milliseconds instead of at the engine's
        # 20 Hz periodic rate, which otherwise caps skipping at ~19 lines/s.
        _renforge_periodic_interval(_RENFORGE_PROGRESS_PERIODIC_MS)
        _renforge_progress_tick()
        return {"ok": True, "progression": _renforge_progress_public(bridge.progression)}


    def _renforge_control_apply_facts(record, widget):
        """Add a widget's facts, current value, and supported operations to its control record."""
        facts = _renforge_control_facts(widget)
        record["drag_name"] = facts.get("drag_name")
        record["tooltip"] = facts.get("tooltip")
        record["alternate"] = facts.get("alternate")
        record["hovered"] = facts.get("hovered")
        record["selected"] = facts.get("selected")
        record["adjustment"] = facts.get("adjustment")
        role = _renforge_control_normalize_role(record.get("role"))
        operations = _renforge_control_operations(role)
        if role == "input":
            # What is typed so far, as Ren'Py's Input holds it.
            content = getattr(widget, "content", None)
            record["value"] = content if isinstance(content, builtins.str) else None
        if role == "bar":
            adjustment = getattr(widget, "adjustment", None)
            # Ren'Py makes a bar focusable only when its adjustment is
            # adjustable; otherwise it only shows a value (a health bar).
            adjustable = bool(getattr(adjustment, "adjustable", True))
            operations = ["value"] if adjustable and callable(getattr(adjustment, "change", None)) else []
            # A viewport's scrollbar (Ren'Py builds it on the viewport's own
            # adjustment) has no value and no change callback: it only
            # scrolls. A slider bound to a value or callback is input.
            if adjustable and getattr(widget, "value", None) is None and getattr(adjustment, "changed", None) is None:
                record["scroll"] = True
        elif role == "viewport":
            operations = ["value"] if any(callable(getattr(getattr(widget, attr, None), "change", None)) for attr in ("xadjustment", "yadjustment")) else []
            record["scroll"] = True
        elif role == "drag":
            record["draggable"] = bool(getattr(widget, "draggable", False))
            record["droppable"] = bool(getattr(widget, "droppable", False))
            operations = []
            if record["draggable"]:
                operations.append("drop")
            if getattr(widget, "clicked", None) is not None:
                operations.append("click")
        record["operations"] = operations
        return record


    def _renforge_kinetic_kind(node):
        """``"bar"``, ``"viewport"`` or ``"drag"`` for those engine widgets, else None.

        Subclasses (VPGrid, a game's own Bar or Drag) count as their base
        class, as ``_renforge_is_engine_widget`` decides.
        """
        for name, kind in (("Bar", "bar"), ("Viewport", "viewport"), ("Drag", "drag")):
            if _renforge_is_engine_widget(node, name):
                return kind
        return None


    def _renforge_kinetic_enabled(widget, kind):
        """Whether a bar, viewport, or drag can be operated now."""
        if kind == "bar":
            adjustment = getattr(widget, "adjustment", None)
            adjustable = getattr(adjustment, "adjustable", True) if adjustment is not None else True
            return adjustable is not False
        if kind == "drag":
            if getattr(widget, "draggable", False) or getattr(widget, "droppable", False):
                return True
            if getattr(widget, "clicked", None) is not None or getattr(widget, "dragged", None) is not None:
                return True
            return False
        return True


    def _renforge_control_kinetic_records(seen_widgets, inventory=None):
        """(focus, record) for each drawn bar, viewport, or drag not already listed."""
        if inventory is None:
            inventory = _renforge_scene_inventory()
        found = []
        for node, _layer, screen_name, screen_node, _parents in inventory["nodes"]:
            kind = _renforge_kinetic_kind(node)
            if kind is not None and id(node) not in seen_widgets:
                found.append((node, screen_name, screen_node, kind))
        records = []
        for ordinal, (widget, screen_name, screen_node, kind) in enumerate(found):
            enabled = _renforge_kinetic_enabled(widget, kind)
            image_name = _renforge_control_image_name(widget) or _renforge_control_drag_image(widget)
            record = {
                "screen": screen_name,
                "role": kind,
                # A viewport's content is readout, not its label.
                "text": None if _renforge_control_normalize_role(kind) == "viewport" else (_renforge_focus_text(widget) or None),
                "enabled": enabled,
                "clickable": enabled,
                "covered": False,
                "visible": True,
                "image_name": image_name,
                "menu_index": None,
                "ordinal": ordinal,
                "action": _renforge_control_action_class(widget),
            }
            records.append((types.SimpleNamespace(widget=widget, screen=screen_node), record))
        return records

    def _renforge_call_action(action, args):
        """Run a screen action the engine way; ``(ran, return value)``, ran False when the engine has no runner."""
        behavior = getattr(getattr(renpy, "display", None), "behavior", None)
        run = getattr(behavior, "run", None)
        if not callable(run):
            run = getattr(renpy, "run", None)
        if not callable(run):
            return False, None
        if args:
            return True, run(action, *args)
        return True, run(action)


    def _renforge_end_action_result(rv):
        """End the interaction with an action's return value, as a button that returns one does."""
        if rv is None:
            return
        end_interaction = getattr(renpy, "end_interaction", None)
        if callable(end_interaction):
            end_interaction(rv)


    def _renforge_change_adjustment(adjustment, number):
        """Set an adjustment to ``number`` (rounded the engine way); ``(changed, stored value)``."""
        if adjustment is None:
            return False, None
        round_value = getattr(adjustment, "round_value", None)
        if callable(round_value):
            try:
                number = round_value(number, release=True)
            except TypeError:
                try:
                    number = round_value(number)
                except Exception:
                    pass
            except Exception:
                pass
        change = getattr(adjustment, "change", None)
        if not callable(change):
            return False, None
        rv = change(number)
        _renforge_end_action_result(rv)
        stored = getattr(adjustment, "value", number)
        if _renforge_control_number(stored) is None:
            stored = number
        return True, stored


    def _renforge_act_refusal(error, interaction, control_id=None):
        """act's refusal: the error, the interaction, and the control id when known."""
        reply = {"ok": False, "error": error, "interaction": interaction}
        if control_id is not None:
            reply["id"] = control_id
        return reply


    def _renforge_act_value(payload, focus, result, control):
        """Set a bar's ``value``, or a viewport's ``x``/``y`` scroll, through its adjustment.

        ``result`` is act's success reply (operation, id, interaction, screen,
        via); the stored values are added to it and it is returned. A
        viewport changes no axis unless every requested axis can change; when
        one axis's change ends the interaction, the reply says which axes
        never ran (``interrupted``, ``skipped_axes``).
        Refusals: ``value_required`` (no finite number given) and
        ``unsupported`` (the adjustment cannot change)."""
        widget = getattr(focus, "widget", None)
        refuse = lambda error: _renforge_act_refusal(error, result["interaction"], result["id"])
        real_number = _renforge_runtime.interaction.is_real_number
        if control.get("role") == "viewport":
            axes = [(axis, field) for axis, field in (("x", "xadjustment"), ("y", "yadjustment")) if axis in payload]
            if not axes:
                return refuse("value_required")
            for axis, field in axes:
                if not real_number(payload[axis]):
                    return refuse("value_required")
                if not callable(getattr(getattr(widget, field, None), "change", None)):
                    return refuse("unsupported")
            for index, (axis, field) in enumerate(axes):
                adjustment = getattr(widget, field, None)
                try:
                    changed, stored = _renforge_change_adjustment(adjustment, payload[axis])
                except Exception as exc:
                    if _renforge_is_script_control_flow(exc):
                        # This axis changed and ended the interaction; any
                        # later axis never ran. The reply rides on exc.
                        stored = _renforge_control_number(getattr(adjustment, "value", None))
                        if stored is not None:
                            result[axis] = stored
                        skipped = [name for name, _field in axes[index + 1:]]
                        if skipped:
                            result["interrupted"] = True
                            result["skipped_axes"] = skipped
                    raise
                if not changed:
                    return refuse("unsupported")
                result[axis] = stored
            return result
        number = payload.get("value")
        if not real_number(number):
            return refuse("value_required")
        changed, stored = _renforge_change_adjustment(getattr(widget, "adjustment", None), number)
        if not changed:
            return refuse("unsupported")
        result["value"] = stored
        return result


    def _renforge_drag_joined(widget):
        """The drags that move with ``widget`` (its drag group's joined drags), as widgets."""
        joined = [widget]
        drag_joined = getattr(widget, "drag_joined", None)
        if not callable(drag_joined):
            return joined
        try:
            offsets = drag_joined(widget)
        except Exception:
            return joined
        if not _renforge_control_is_sequence(offsets):
            return joined
        built = []
        for item in offsets:
            member = None
            if _renforge_control_is_sequence(item) and item:
                member = item[0]
            elif item is not None:
                member = item
            resolver = getattr(widget, "get_drag_from_name", None)
            if member is not None and callable(resolver):
                member = resolver(member)
            if member is not None:
                built.append(member)
        if not built:
            return joined
        return built


    def _renforge_drag_click_args(clicked, widget):
        """The arguments ``clicked`` takes: ``(widget,)``, ``()``, or None when unknown.

        Read from the callable's signature, so the call form is chosen before
        anything runs. None (no readable signature, or neither form binds)
        leaves the choice to the engine's own try-and-retry.
        """
        signature = getattr(inspect, "signature", None)
        if signature is None or not callable(clicked):
            return None
        try:
            bound = signature(clicked)
        except (TypeError, ValueError):
            return None
        for args in ((widget,), ()):
            try:
                bound.bind(*args)
            except TypeError:
                continue
            return args
        return None

    def _renforge_click_drag(focus, grabbed=False):
        """Run a Drag's ``clicked`` callback as Ren'Py's ``Drag.event`` does.

        The callback gets the Drag when its signature takes one argument,
        nothing when it takes none, so it runs once and a ``TypeError`` it
        raises itself reaches the caller unchanged. Only when the signature
        cannot be read does the engine's own rule apply: try with the Drag,
        then without it on ``TypeError``. ``grabbed`` is the click on a
        draggable drag, which the engine calls directly, so a list of actions
        (not callable) runs once with no argument. Returns True when a
        callback ran; a returned value ends the interaction. The callback
        runs with the focus's screen pushed.
        """
        widget = getattr(focus, "widget", None)
        clicked = getattr(widget, "clicked", None)
        if clicked is None:
            return False

        def _run():
            if grabbed and not callable(clicked):
                called, rv = _renforge_call_action(clicked, ())
            else:
                args = _renforge_drag_click_args(clicked, widget)
                if args is not None:
                    called, rv = _renforge_call_action(clicked, args)
                else:
                    try:
                        called, rv = _renforge_call_action(clicked, (widget,))
                    except TypeError:
                        called, rv = _renforge_call_action(clicked, ())
            if not called:
                return False
            _renforge_end_action_result(rv)
            return True

        return _renforge_with_focus_screen(focus, _run)


    def _renforge_drop_reachable(widget, target, joined):
        """Whether Ren'Py could drop ``widget``'s drag on ``target``.

        The engine looks for a drop only among the children of the source's
        own drag group, and never among the drags that move with it.
        """
        group = getattr(widget, "drag_group", None)
        members = getattr(group, "children", None) if group is not None else None
        if not _renforge_control_is_sequence(members):
            return False
        if not any(member is target for member in members):
            return False
        return not any(member is target for member in joined)


    def _renforge_act_drop(payload, focus, result, pairs):
        """Drop a drag on the drag ``drop`` names (``""`` releases it on nothing).

        Runs the ``dragged`` callback of the first drag that moves with the
        source (the source itself when it moves alone), then the target's
        ``dropped`` when ``dragged`` returned nothing, as Ren'Py does. With
        no ``drop`` key a drag that has a ``clicked`` callback is clicked
        instead. ``result`` is act's success reply; it gains ``drop`` (or
        operation ``click``) and is returned. Refusals: ``missing`` (no such
        target), ``unsupported`` (a target that is not droppable, outside the
        source's drag group, moving with it, or refusing, or no callback to
        run)."""
        widget = getattr(focus, "widget", None)
        wanted, interaction = result["id"], result["interaction"]
        if "drop" not in payload:
            clicked = getattr(widget, "clicked", None)
            if clicked is not None:
                if not _renforge_click_drag(focus, grabbed=True):
                    return _renforge_act_refusal("unsupported", interaction, wanted)
                result["operation"] = "click"
                return result
            payload = dict(payload)
            payload["drop"] = ""
        drop_name = payload.get("drop")
        joined = _renforge_drag_joined(widget)
        target = None
        if isinstance(drop_name, builtins.str) and drop_name:
            match = next(((other_focus, other) for other_focus, other in pairs if other.get("id") == drop_name), None)
            if match is None:
                return _renforge_act_refusal("missing", interaction, drop_name)
            other_focus, other = match
            target = getattr(other_focus, "widget", None)
            if other.get("role") != "drag" or not other.get("droppable") or not other.get("enabled", True) or other.get("covered"):
                return _renforge_act_refusal("unsupported", interaction, drop_name)
            if not _renforge_drop_reachable(widget, target, joined):
                return _renforge_act_refusal("unsupported", interaction, drop_name)
            drop_allowable = getattr(target, "drop_allowable", None)
            if callable(drop_allowable) and not drop_allowable(target, joined):
                return _renforge_act_refusal("unsupported", interaction, drop_name)
            result["drop"] = drop_name
        else:
            result["drop"] = None
        # Ren'Py runs the first joined drag's callback, not the handle's.
        lead = joined[0] if joined else widget
        dragged = getattr(lead, "dragged", None)
        dropped = getattr(target, "dropped", None) if target is not None else None
        if dragged is None and dropped is None:
            return _renforge_act_refusal("unsupported", interaction, wanted)
        rv = None
        if dragged is not None:
            called, rv = _renforge_call_action(dragged, (joined, target))
            if not called:
                return _renforge_act_refusal("unsupported", interaction, wanted)
        if rv is None and target is not None:
            dropped = getattr(target, "dropped", None)
            if dropped is not None:
                called, rv = _renforge_call_action(dropped, (target, joined))
                if not called:
                    return _renforge_act_refusal("unsupported", interaction, wanted)
        _renforge_end_action_result(rv)
        return result


    def _renforge_control_fingerprints(pairs):
        """What makes a control the same one: widget, identifying action, and availability.

        A matched menu entry is identified by its own item action, as its
        ``observation_id`` is, not by the button's whole action list (a
        screen may rebuild an equal list on every evaluation).
        """
        return builtins.dict(
            (record.get("id"), (id(getattr(focus, "widget", None)), id(_renforge_focus_identity_action(focus)),
                                bool(record.get("enabled", True))))
            for focus, record in pairs if record.get("id"))

    def _renforge_drop_destination(payload, pairs):
        """The drop target id an act request names, or None.

        Either ``drop`` itself, or the play tool's single ``input`` when the
        control it acts on takes a drop.
        """
        drop = payload.get("drop")
        if isinstance(drop, builtins.str):
            return drop or None
        value = payload.get("input")
        if not isinstance(value, builtins.str) or not value:
            return None
        record = next((record for _focus, record in pairs if record.get("id") == payload.get("id")), None)
        if record is None or "drop" not in (record.get("operations") or ()):
            return None
        return value

    def _renforge_accept_unchanged_control(payload, raw, pairs):
        """Let an action chosen from a recent observation through when only
        unrelated parts of the screen changed since (a notification closing,
        a HUD animating). Same session and interaction, and the target
        control (and a drop's destination) is the same widget with the same
        action and availability. Anything else stays stale."""
        wanted = payload.get("observation_id")
        control = payload.get("id")
        if not wanted or not control or wanted == raw.get("observation_id"):
            return payload
        bridge = _renforge_runtime.bridge
        old = (getattr(bridge, "recent_observations", None) or {}).get(wanted)
        if old is None or old[0] != raw.get("session_id") or old[1] != raw.get("interaction"):
            return payload
        current = _renforge_control_fingerprints(pairs)
        before = old[2].get(control)
        if before is None or before != current.get(control):
            return payload
        # A drop names a second control: it must be unchanged too.
        destination = _renforge_drop_destination(payload, pairs)
        if destination is not None:
            target = old[2].get(destination)
            if target is None or target != current.get(destination):
                return payload
        payload = builtins.dict(payload)
        payload["observation_id"] = raw["observation_id"]
        return payload

    def _renforge_expand_act_input(payload, pairs):
        """Turn act's single ``input`` into what the control takes.

        Text for an input, a number for a bar, ``{"x", "y"}`` for a viewport,
        and a control id for a drag's drop target. The control's own
        operations decide; anything else is refused before any input.
        """
        if "input" not in payload:
            return payload, None
        payload = builtins.dict(payload)
        value = payload.pop("input")
        if value is None:
            return payload, None
        record = next((record for _focus, record in pairs if record.get("id") == payload.get("id")), None)
        if record is None:
            return payload, None  # the normal lookup reports the missing control
        operations = record.get("operations") or ()
        role = _renforge_control_normalize_role(record.get("role"))
        number = _renforge_runtime.interaction.is_real_number(value)
        if "text" in operations and isinstance(value, builtins.str):
            payload["text"] = value
        elif "drop" in operations and isinstance(value, builtins.str):
            payload["drop"] = value
        elif role == "viewport" and isinstance(value, builtins.dict):
            for axis in ("x", "y"):
                if value.get(axis) is not None:
                    payload[axis] = value[axis]
        elif "value" in operations and number:
            payload["value"] = value
        else:
            return payload, "unsupported_input"
        return payload, None

    def _renforge_act_click(focus, result, control):
        """Click a control: run its action, else click a point on it.

        ``result`` is act's success reply (operation, id, interaction,
        screen, action); it gains ``via`` (``action`` or ``pointer``) and,
        for a pointer click, ``x``/``y``, and is returned. Refuses
        ``no_pointer_target`` when no action ran and there is no point to
        click. When the click steers the script, ``result`` rides on the
        exception as ``renforge_result``.
        """
        # A click-only Drag's callback takes the Drag, as Ren'Py passes it.
        is_drag = _renforge_control_normalize_role(control.get("role")) == "drag"
        invoke = _renforge_click_drag if is_drag else _renforge_invoke_focus_action
        try:
            if invoke(focus):
                result["via"] = "action"
                return result
        except Exception as exc:
            if not _renforge_is_script_control_flow(exc):
                raise
            result["via"] = "action"
            setattr(exc, "renforge_result", result)
            raise
        if not _renforge_has_pointer_target(focus, control):
            # No action ran and there is no point to click (a clipped
            # entry or a click-anywhere binding without an action).
            return _renforge_act_refusal("no_pointer_target", result["interaction"], result["id"])
        result["via"] = "pointer"
        try:
            x, y = _renforge_click_focus(focus, control)
        except Exception as exc:
            if not _renforge_is_script_control_flow(exc):
                raise
            pointer = getattr(exc, "renforge_pointer", None)
            if pointer:
                result["x"], result["y"] = pointer
            setattr(exc, "renforge_result", result)
            raise
        result["x"] = x
        result["y"] = y
        return result

    def _renforge_act_text(payload, focus, result):
        """Focus a text input and type ``payload["text"]`` into it, submitting unless ``submit`` is false.

        ``result`` (operation, id, interaction) is added to what typing
        reports, which is returned.
        """
        # guard_act refused a text control without a string.
        text = payload["text"]
        if pygame is None:
            return {"ok": False, "error": "pygame_sdl2 event API is unavailable"}
        widget = getattr(focus, "widget", None)
        force_focus = getattr(renpy.display.focus, "force_focus", None)
        if widget is not None and callable(force_focus):
            try:
                force_focus(widget)
            except Exception:
                pass
        else:
            change_focus = getattr(renpy.display.focus, "change_focus", None)
            if callable(change_focus):
                try:
                    change_focus(focus)
                except Exception:
                    pass
        typed = _renforge_type_input(widget, text, payload.get("submit", True))
        typed.update(result)
        return typed

    def _renforge_act_key(payload, interaction, bridge):
        """Press, hold (``hold: true``) or release (``hold: false``) the physical key ``key``.

        Replies with the key's folded name, ``hold`` and the posted
        ``events``; refuses an unknown key (listing the accepted ones) and a
        ``hold`` that is not a boolean (``unsupported``)."""
        key_value = payload.get("key")
        if not isinstance(key_value, builtins.str) or not key_value.strip():
            return {
                "ok": False,
                "error": "unknown key %r; accepted keys: %s" % (key_value, _RENFORGE_ACT_KEY_LIST),
                "interaction": interaction,
            }
        folded = key_value.strip().casefold()
        attr_name = _RENFORGE_ACT_KEY_ATTRS.get(folded)
        keycode = (
            getattr(pygame, attr_name, None)
            if pygame is not None and attr_name is not None
            else None
        )
        if attr_name is None or isinstance(keycode, bool) or not isinstance(keycode, builtins.int):
            if attr_name is not None and pygame is None:
                return {"ok": False, "error": "pygame_sdl2 event API is unavailable"}
            return {
                "ok": False,
                "error": "unknown key %r; accepted keys: %s" % (folded, _RENFORGE_ACT_KEY_LIST),
                "interaction": interaction,
            }
        if "hold" in payload:
            hold = payload.get("hold")
            if not isinstance(hold, bool):
                return _renforge_act_refusal("unsupported", interaction)
        else:
            hold = None
        event_names = _renforge_post_key(keycode, hold, folded if folded in _RENFORGE_ACT_KEY_LETTERS else "")
        if bridge is not None:
            # By the key's pygame attribute: aliases ("esc", "escape") are one key.
            if hold is True:
                bridge.held_keys.add(attr_name)
            else:
                bridge.held_keys.discard(attr_name)
        return {
            "ok": True,
            "operation": "key",
            "key": folded,
            "interaction": interaction,
            "hold": hold,
            "events": event_names,
        }

    def _renforge_h_act(payload):
        """Operate one control from a recent observe, or press a key.

        Payload: ``interaction``, ``session_id`` and ``observation_id`` from
        the observation, then either ``key`` (with optional ``hold``) or a
        control ``id`` with what it takes: ``text`` (and ``submit``),
        ``value``, ``x``/``y``, ``drop``, or the play tool's single ``input``.
        The control's operations decide: value, drop, click (its action, or
        a pointer click), or text. Replies ``{"ok": True, "operation", "id",
        "interaction", ...}``; refusals carry ``error`` (``stale``,
        ``missing``, ``unsupported``, ``value_required``, ``text_required``,
        ``unsupported_input``, ``no_pointer_target`` and the interaction
        contract's guards). When
        the action steers the script (a Jump), the success reply rides on
        the exception as ``renforge_result``."""
        payload = payload or {}
        contract = _renforge_runtime.interaction
        raw, pairs = _renforge_observe_raw(False, with_pairs=True, include_readout=False)
        payload = _renforge_accept_unchanged_control(payload, raw, pairs)
        # Validate what the caller sent (an ``input`` with an unknown axis,
        # say) before expansion drops it, then what expansion produced.
        refusal = contract.validate_act_payload(payload)
        if refusal is None:
            payload, refusal = _renforge_expand_act_input(payload, pairs)
        if refusal is None:
            refusal = contract.validate_act_payload(payload)
        if refusal:
            return {"ok": False, "error": refusal}
        interaction = raw["interaction"]
        bridge = _renforge_runtime.bridge
        key = payload.get("key")
        # Held keys are tracked by physical key, so "esc" releases "escape".
        releasing = (payload.get("hold") is False and isinstance(key, builtins.str)
                     and _RENFORGE_ACT_KEY_ATTRS.get(key.strip().casefold()) in getattr(bridge, "held_keys", set()))
        # A key we hold must be releasable after it changes the interaction.
        # Session ownership still applies; unrelated key-up requests are guarded.
        if releasing:
            if payload.get("session_id") is not None and payload["session_id"] != raw["session_id"]:
                return _renforge_act_refusal("stale", interaction)
        else:
            refusal = contract.guard_identity(
                raw, payload.get("interaction"), session_id=payload.get("session_id"),
                observation_id=payload.get("observation_id"))
            if refusal:
                return {"ok": False, "error": refusal, "interaction": interaction, "observation": raw}
        if payload.get("key") is not None:
            return _renforge_act_key(payload, interaction, bridge)
        # validate_act_payload left a non-empty control id here.
        wanted = payload["id"]
        match = next(((focus, control) for focus, control in pairs if control.get("id") == wanted), None)
        if match is None:
            return _renforge_act_refusal("missing", interaction, wanted)
        focus, control = match
        snapshot = contract.classify(raw)
        refusal = contract.guard_act(
            snapshot, payload.get("interaction"), wanted,
            text=payload.get("text"), value=payload.get("value"),
            x=payload.get("x"), y=payload.get("y"), drop=payload.get("drop"),
            session_id=payload.get("session_id"), observation_id=payload.get("observation_id"))
        if refusal:
            return {"ok": False, "error": refusal, "interaction": interaction, "id": wanted, "observation": raw}
        operations = control.get("operations") or []
        if "value" in operations or "drop" in operations:
            result = {
                "ok": True,
                "operation": "value" if "value" in operations else "drop",
                "id": wanted,
                "interaction": interaction,
                "screen": control.get("screen"),
                "via": "action",
            }
            if result["operation"] == "value":
                run = lambda: _renforge_act_value(payload, focus, result, control)
            else:
                result["action"] = control.get("action")
                run = lambda: _renforge_act_drop(payload, focus, result, pairs)
            try:
                return _renforge_with_focus_screen(focus, run)
            except Exception as exc:
                if _renforge_is_script_control_flow(exc):
                    setattr(exc, "renforge_result", result)
                raise
        if "click" in operations:
            result = {
                "ok": True,
                "operation": "click",
                "id": wanted,
                "interaction": interaction,
                "screen": control.get("screen"),
                "action": control.get("action"),
            }
            return _renforge_act_click(focus, result, control)
        if "text" in operations:
            return _renforge_act_text(payload, focus, {"operation": "text", "id": wanted, "interaction": interaction})
        return _renforge_act_refusal("unsupported", interaction, wanted)

    _RENFORGE_HANDLERS = {
        "ping": _renforge_h_ping,
        "get_state": _renforge_h_get_state,
        "session_info": _renforge_h_session_info,
        "get_metrics": _renforge_h_get_metrics_handler,
        "get_audio_state": _renforge_h_get_audio_state_handler,
        "inspect_screen": _renforge_h_inspect_screen,
        "eval": _renforge_h_eval,
        "get_var": _renforge_h_get_var,
        "set_var": _renforge_h_set_var,
        "screenshot": _renforge_h_screenshot,
        "observe": _renforge_h_observe,
        "act": _renforge_h_act,
        "dismiss_if": _renforge_h_dismiss_if,
        "progression": _renforge_h_progression,
        "advance": _renforge_h_advance,
        "send_input": _renforge_h_send_input,
        "control": _renforge_h_control,
        "save_slot": _renforge_h_save_slot,
        "load_slot": _renforge_h_load_slot,
        "list_slots": _renforge_h_list_slots,
        "poll_events": _renforge_h_poll_events,
        "list_choices": _renforge_h_list_choices,
        "list_menu_choices": _renforge_h_list_menu_choices,
        "select_choice": _renforge_h_select_choice,
        "list_ui_elements": _renforge_h_list_ui_elements,
        "click_element": _renforge_h_click_element,
        "hover_element": _renforge_h_hover_element,
        "get_ui_element_bounds": _renforge_h_get_ui_element_bounds,
        "click_at": _renforge_h_click_at,
        "hit_test": _renforge_h_hit_test,
        "get_displayable_bounds": _renforge_h_get_displayable_bounds,
        "show_displayable": _renforge_h_show_displayable,
        "scene_tree": _renforge_h_scene_tree,
    }

    def _renforge_skip_stop_reason():
        """Infer why Skip stopped from the current interactive context."""
        bridge = _renforge_runtime.bridge
        if bridge is not None and getattr(bridge, "_skip_reason_hint", None):
            hint = bridge._skip_reason_hint
            bridge._skip_reason_hint = None
            return hint
        try:
            if renpy.get_screen("choice") is not None:
                return "choice"
        except Exception:
            pass
        try:
            # Unseen dialogue policy left skip off after a line the player has not seen.
            prefs = getattr(renpy.store, "_preferences", None)
            if prefs is not None and not bool(getattr(prefs, "skip_unseen", True)):
                return "unseen_dialogue"
        except Exception:
            pass
        try:
            if not renpy.is_in_test() and getattr(renpy.context(), "current", None) is None:
                return "end_of_context"
        except Exception:
            pass
        return "explicit_stop"

    def _renforge_watch_runtime_effects():
        """Emit skip/auto business events when engine state changes."""
        bridge = _renforge_runtime.bridge
        if bridge is None:
            return
        try:
            skipping = getattr(renpy.config, "skipping", None)
        except Exception:
            skipping = None
        prev_skip = bridge.prev_skipping
        progression = getattr(bridge, "progression", None)
        if progression is not None and progression.get("active"):
            # A progression's own skipping is not the player's: no skip.stopped.
            pass
        elif prev_skip and not skipping:
            screen = None
            try:
                if renpy.get_screen("choice") is not None:
                    screen = "choice"
            except Exception:
                pass
            _renforge_emit_business(
                "skip.stopped",
                reason=_renforge_skip_stop_reason(),
                screen=screen,
                previous=prev_skip,
            )
        elif skipping and not prev_skip:
            _renforge_emit_business("skip.started", mode=skipping)
        bridge.prev_skipping = skipping

        try:
            prefs = getattr(renpy.store, "_preferences", None)
            afm = bool(getattr(prefs, "afm_enable", False)) if prefs is not None else None
        except Exception:
            afm = None
        if afm is not None and bridge.prev_afm is not None and afm != bridge.prev_afm:
            _renforge_emit_business("auto.changed", enabled=afm)
        if afm is not None:
            bridge.prev_afm = afm

        history = _renforge_history_index()
        if history is not None:
            bridge.prev_history_index = history

    def _renforge_nested_action_ended(bridge, req, exc=None, result=None):
        """Report how an action answered early (``nested_interaction``) ended.

        A ``nested_action.ended`` event with ``ok`` and the command, and on
        a failure also a ``bridge.error`` event, both carrying the request's
        correlation id. A failure is ``exc`` raised by the handler, or a
        ``result`` it returned with ``ok`` False. Never raises: the drain is
        unguarded.
        """
        try:
            failed_result = (exc is None and isinstance(result, builtins.dict)
                             and result.get("ok") is False)
            data = {"command": req.command, "ok": exc is None and not failed_result}
            if exc is not None or failed_result:
                try:
                    if exc is not None:
                        text = "%s: %s" % (type(exc).__name__, exc)
                    else:
                        text = "%s" % (result.get("error") or "the action failed",)
                except Exception:
                    text = type(exc).__name__ if exc is not None else "the action failed"
                if len(text) > 300:
                    text = text[:297] + "..."
                data["error"] = text
                bridge.push_event("bridge.error", {"where": "nested_action", "command": req.command,
                                                   "error": text})
            bridge.push_event("nested_action.ended", data)
        except Exception:
            pass

    def renforge_drain_bridge():
        """Run queued requests on the MAIN thread (a config.periodic_callbacks entry).

        Every request gets a reply. A script control-flow signal a request
        raises (see _renforge_is_script_control_flow) is answered as success
        and re-raised to the engine; any other BaseException is answered as an
        error and re-raised too. A request whose handler opens a nested
        interaction is answered when that interaction starts. A request that
        leaves a pointer click pending (_renforge_click_pointer) is answered
        when the click finishes (_renforge_pointer_tick); no other request
        runs until then.
        """
        bridge = _renforge_runtime.bridge
        if bridge is None:
            return
        if bridge.stop.is_set():
            _renforge_pointer_tick(cancel=True)
            _renforge_progress_finish("cancelled")
            _renforge_reset_testmouse_state()
            return
        if _renforge_pointer_tick():
            return
        _renforge_progress_tick()
        _renforge_watch_runtime_effects()
        while True:
            try:
                req = bridge.requests.get_nowait()
            except queue.Empty:
                break
            handler = _RENFORGE_HANDLERS.get(req.command)
            correlation = None
            explicit_correlation = None
            propagate = None
            # A request drained inside another's nested interaction (an
            # observe while an action's menu is open) hands the outer
            # request's context back when it ends.
            outer_correlation = getattr(bridge, "current_correlation_id", None)
            outer_request = getattr(bridge, "current_request", None)
            try:
                if handler is None:
                    req.error = "unknown_command: %s" % req.command
                else:
                    explicit_correlation = _renforge_correlation_from_payload(req.payload)
                    correlation = explicit_correlation
                    if correlation is None and req.command in (
                        "control",
                        "click_element",
                        "save_slot",
                        "load_slot",
                    ):
                        # Auto ids keep business events attributable even when
                        # the caller omitted interaction_id; only explicit ids
                        # are echoed on the command reply.
                        bridge.interaction_counter += 1
                        correlation = "%s-%s" % (req.command, bridge.interaction_counter)
                    bridge.current_correlation_id = correlation
                    bridge.current_request = req
                    # A nested interaction the handler opens answers it early
                    # (see _renforge_on_start_interact).
                    outer_nested = getattr(bridge, "nested_reply_request", None)
                    bridge.nested_reply_request = req
                    try:
                        result = handler(req.payload)
                    finally:
                        bridge.nested_reply_request = outer_nested
                    if (
                        isinstance(result, builtins.dict)
                        and explicit_correlation is not None
                    ):
                        result = builtins.dict(result)
                        result.setdefault("interaction_id", explicit_correlation)
                    # A nested interaction may have answered already (the
                    # listener can be sending that reply): leave it alone,
                    # and say how the action ended.
                    if not req.event.is_set():
                        req.result = result
                    else:
                        _renforge_nested_action_ended(bridge, req, result=result)
            except BaseException as exc:
                answered = req.event.is_set()
                if _renforge_is_script_control_flow(exc):
                    preserved_result = getattr(exc, "renforge_result", None)
                    if not answered and isinstance(preserved_result, builtins.dict):
                        preserved_result = builtins.dict(preserved_result)
                        preserved_result["ended_interaction"] = True
                        if explicit_correlation is not None:
                            preserved_result.setdefault("interaction_id", explicit_correlation)
                        req.result = preserved_result
                    elif not answered:
                        req.result = {"ok": True, "ended_interaction": True}
                    else:
                        _renforge_nested_action_ended(bridge, req)
                    propagate = exc
                else:
                    if not answered:
                        req.error = "%s: %s" % (type(exc).__name__, exc)
                    else:
                        # The caller had the early reply: the failure is
                        # an event, which get_errors reports.
                        _renforge_nested_action_ended(bridge, req, exc)
                    if not isinstance(exc, Exception):
                        # SystemExit and the like: answer, then let it through.
                        propagate = exc
            finally:
                bridge.current_correlation_id = outer_correlation
                bridge.current_request = outer_request
                if getattr(bridge, "pointer_click", None) is None:
                    _renforge_reset_testmouse_state()
                    req.event.set()
                elif req.error is not None or propagate is not None:
                    _renforge_pointer_tick(cancel=True)
            if propagate is not None:
                raise propagate
            if getattr(bridge, "pointer_click", None) is not None:
                break

    # --- listener: background thread --------------------------------------

    def _renforge_reply(conn, obj):
        # Local import: the listener thread survives renpy.reload_script(),
        # which wipes the store (the __globals__ of init-python functions).
        # A free-var reference to ``json`` would raise NameError mid-reload.
        # ``import`` reads from sys.modules, which the reload never touches.
        import json as _json
        conn.sendall((_json.dumps(obj) + "\n").encode("utf-8"))

    _RENFORGE_BRIDGE_INFO_MAX_BYTES = 16 * 1024
    _RENFORGE_BRIDGE_STARTUP_ERROR_PREFIX = "RENFORGE_BRIDGE_STARTUP_ERROR="
    _RENFORGE_BRIDGE_STARTUP_PUBLICATION_FAILED = "BRIDGE_MANIFEST_PUBLICATION_FAILED"
    _RENFORGE_BRIDGE_STARTUP_INFO_CONFLICT = "BRIDGE_INFO_CONFLICT"
    _RENFORGE_BRIDGE_STARTUP_IDENTITY_MISMATCH = "BRIDGE_MANIFEST_IDENTITY_MISMATCH"
    _RENFORGE_BRIDGE_INFO_KEYS = (
        "schema_version",
        "protocol_version",
        "state",
        "session_id",
        "project_root",
        "host",
        "port",
        "token",
    )

    def _renforge_bridge_startup_error(code):
        import sys as _sys
        try:
            _sys.stderr.write("%s%s\n" % (_RENFORGE_BRIDGE_STARTUP_ERROR_PREFIX, code))
            _sys.stderr.flush()
        except Exception:
            pass

    def _renforge_bridge_is_session_id(value):
        if not isinstance(value, str) or len(value) != 32:
            return False
        for ch in value:
            if ch not in "0123456789abcdef":
                return False
        return True

    def _renforge_bridge_is_token(value):
        if not isinstance(value, str) or len(value) != 64:
            return False
        for ch in value:
            if ch not in "0123456789abcdef":
                return False
        return True

    def _renforge_bridge_info_path(project_root):
        import os as _os
        return _os.path.join(project_root, ".renforge", "control", "bridge.json")

    def _renforge_bridge_control_dir(project_root):
        import os as _os
        return _os.path.join(project_root, ".renforge", "control")

    def _renforge_bridge_win_create_file(path, access, share_mode, creation_disposition, flags_and_attrs):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        # WinDLL + pointer-width template HANDLE (NULL) avoids 32-bit coercion.
        kernel32 = _ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            _wintypes.LPCWSTR,
            _wintypes.DWORD,
            _wintypes.DWORD,
            _ctypes.c_void_p,
            _wintypes.DWORD,
            _wintypes.DWORD,
            _ctypes.c_void_p,
        ]
        create_file.restype = _wintypes.HANDLE
        handle = create_file(
            str(path),
            access,
            share_mode,
            None,
            creation_disposition,
            flags_and_attrs,
            None,
        )
        invalid_val = getattr(_wintypes, "HANDLE", _ctypes.c_void_p)(-1).value
        if handle == invalid_val or handle is None or handle == 0 or handle == 0xFFFFFFFF or handle == 0xFFFFFFFFFFFFFFFF:
            err = _ctypes.get_last_error()
            raise OSError(err, "CreateFileW failed for %s" % path)
        return handle

    def _renforge_bridge_win_close_handle(handle):
        import ctypes as _ctypes
        if handle is None:
            return
        try:
            _ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass

    def _renforge_bridge_win_get_file_type(handle):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        get_type = _ctypes.windll.kernel32.GetFileType
        get_type.argtypes = [_wintypes.HANDLE]
        get_type.restype = _wintypes.DWORD
        return int(get_type(handle))

    def _renforge_bridge_win_get_handle_attributes(handle):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        class _BY_HANDLE_FILE_INFORMATION(_ctypes.Structure):
            _fields_ = [
                ("dwFileAttributes", _wintypes.DWORD),
                ("ftCreationTime", _wintypes.FILETIME),
                ("ftLastAccessTime", _wintypes.FILETIME),
                ("ftLastWriteTime", _wintypes.FILETIME),
                ("dwVolumeSerialNumber", _wintypes.DWORD),
                ("nFileSizeHigh", _wintypes.DWORD),
                ("nFileSizeLow", _wintypes.DWORD),
                ("nNumberOfLinks", _wintypes.DWORD),
                ("nFileIndexHigh", _wintypes.DWORD),
                ("nFileIndexLow", _wintypes.DWORD),
            ]

        info = _BY_HANDLE_FILE_INFORMATION()
        get_info = _ctypes.windll.kernel32.GetFileInformationByHandle
        get_info.argtypes = [_wintypes.HANDLE, _ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)]
        get_info.restype = _wintypes.BOOL
        if not get_info(handle, _ctypes.byref(info)):
            raise OSError(_ctypes.GetLastError(), "GetFileInformationByHandle failed")
        return int(info.dwFileAttributes)

    def _renforge_bridge_win_read_handle(handle, max_bytes):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        read_file = _ctypes.windll.kernel32.ReadFile
        read_file.argtypes = [
            _wintypes.HANDLE,
            _ctypes.c_void_p,
            _wintypes.DWORD,
            _ctypes.POINTER(_wintypes.DWORD),
            _ctypes.c_void_p,
        ]
        read_file.restype = _wintypes.BOOL

        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            size = min(65536, remaining)
            buf = _ctypes.create_string_buffer(size)
            read_bytes = _wintypes.DWORD(0)
            if not read_file(handle, buf, size, _ctypes.byref(read_bytes), None):
                raise OSError(_ctypes.GetLastError(), "ReadFile failed")
            if read_bytes.value == 0:
                break
            chunks.append(buf.raw[: read_bytes.value])
            remaining -= read_bytes.value
        return b"".join(chunks)

    def _renforge_bridge_win_write_handle(handle, data):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        write_file = _ctypes.windll.kernel32.WriteFile
        write_file.argtypes = [
            _wintypes.HANDLE,
            _ctypes.c_void_p,
            _wintypes.DWORD,
            _ctypes.POINTER(_wintypes.DWORD),
            _ctypes.c_void_p,
        ]
        write_file.restype = _wintypes.BOOL

        written = 0
        while written < len(data):
            to_write = min(65536, len(data) - written)
            buf = _ctypes.create_string_buffer(data[written : written + to_write])
            chunk_written = _wintypes.DWORD(0)
            if not write_file(handle, buf, to_write, _ctypes.byref(chunk_written), None):
                raise OSError(_ctypes.GetLastError(), "WriteFile failed")
            if chunk_written.value == 0:
                raise OSError("short write on Win32 handle")
            written += chunk_written.value

    def _renforge_bridge_win_truncate_handle(handle):
        """Seek to start and truncate so a shorter ready payload does not leave tails."""
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        kernel32 = _ctypes.WinDLL("kernel32", use_last_error=True)
        set_pointer = kernel32.SetFilePointer
        set_pointer.argtypes = [
            _wintypes.HANDLE,
            _ctypes.c_long,
            _ctypes.c_void_p,
            _wintypes.DWORD,
        ]
        set_pointer.restype = _wintypes.DWORD
        set_eof = kernel32.SetEndOfFile
        set_eof.argtypes = [_wintypes.HANDLE]
        set_eof.restype = _wintypes.BOOL
        if set_pointer(handle, 0, None, 0) == 0xFFFFFFFF:
            raise OSError(_ctypes.get_last_error(), "SetFilePointer failed")
        if not set_eof(handle):
            raise OSError(_ctypes.get_last_error(), "SetEndOfFile failed")

    def _renforge_bridge_win_flush_handle(handle):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        flush = _ctypes.windll.kernel32.FlushFileBuffers
        flush.argtypes = [_wintypes.HANDLE]
        flush.restype = _wintypes.BOOL
        if not flush(handle):
            raise OSError(_ctypes.GetLastError(), "FlushFileBuffers failed")

    def _renforge_bridge_win_replace_file(replaced_path, replacement_path, flags=1):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes
        import os as _os

        # Replacing a private (protected-DACL) destination via MoveFileEx
        # REPLACE_EXISTING returns ERROR_ACCESS_DENIED (5) on Windows CI even
        # when the caller owns FA. Clear attributes, remove the destination,
        # then rename the temp into place — same effective outcome as replace.
        kernel32 = _ctypes.WinDLL("kernel32", use_last_error=True)
        set_attrs = kernel32.SetFileAttributesW
        set_attrs.argtypes = [_wintypes.LPCWSTR, _wintypes.DWORD]
        set_attrs.restype = _wintypes.BOOL
        FILE_ATTRIBUTE_NORMAL = 0x80

        for candidate in (replaced_path, replacement_path):
            try:
                set_attrs(str(candidate), FILE_ATTRIBUTE_NORMAL)
            except Exception:
                pass

        if _os.path.lexists(replaced_path) or _renforge_bridge_path_is_symlink(replaced_path):
            try:
                _os.unlink(replaced_path)
            except OSError as exc:
                raise OSError(getattr(exc, "winerror", None) or exc.errno or 5,
                              "failed to remove previous bridge info: %s" % replaced_path) from exc

        move_file = kernel32.MoveFileExW
        move_file.argtypes = [_wintypes.LPCWSTR, _wintypes.LPCWSTR, _wintypes.DWORD]
        move_file.restype = _wintypes.BOOL
        # MOVEFILE_WRITE_THROUGH only — destination is already gone.
        if move_file(str(replacement_path), str(replaced_path), 0x8):
            return True
        err = _ctypes.get_last_error()
        # Fallback: Python's os.replace (MoveFileEx REPLACE_EXISTING).
        try:
            _os.replace(str(replacement_path), str(replaced_path))
            return True
        except OSError:
            pass
        raise OSError(err, "MoveFileExW failed for %s -> %s" % (replacement_path, replaced_path))

    def _renforge_bridge_win_is_reparse(path):
        import os as _os
        try:
            st = _os.lstat(path)
            attrs = getattr(st, "st_file_attributes", None)
            if attrs is not None:
                return bool(attrs & 0x400)
        except OSError:
            pass
        try:
            import ctypes as _ctypes
            from ctypes import wintypes as _wintypes
            get_attrs = _ctypes.windll.kernel32.GetFileAttributesW
            get_attrs.argtypes = [_wintypes.LPCWSTR]
            get_attrs.restype = _wintypes.DWORD
            val = int(get_attrs(str(path)))
            if val != 0xFFFFFFFF:
                return bool(val & 0x400)
        except Exception:
            pass
        return False

    def _renforge_bridge_win_advapi_kernel():
        """Load kernel32/advapi32 with WinDLL so GetLastError is reliable."""
        import ctypes as _ctypes

        kernel32 = _ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = _ctypes.WinDLL("advapi32", use_last_error=True)
        return kernel32, advapi32

    def _renforge_bridge_win_bind_sid_apis(kernel32, advapi32):
        """Declare pointer-width argtypes for SID helpers.

        Without argtypes, ctypes coerces PSID through c_int (32-bit). On
        Windows 64-bit that raises OverflowError and the bridge fails closed
        as BRIDGE_INFO_CONFLICT while validating the private control DACL.
        """
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        if getattr(advapi32, "_renforge_sid_bound", False):
            return

        advapi32.OpenProcessToken.argtypes = [
            _wintypes.HANDLE,
            _wintypes.DWORD,
            _ctypes.POINTER(_wintypes.HANDLE),
        ]
        advapi32.OpenProcessToken.restype = _wintypes.BOOL

        advapi32.GetTokenInformation.argtypes = [
            _wintypes.HANDLE,
            _wintypes.DWORD,
            _ctypes.c_void_p,
            _wintypes.DWORD,
            _ctypes.POINTER(_wintypes.DWORD),
        ]
        advapi32.GetTokenInformation.restype = _wintypes.BOOL

        advapi32.ConvertSidToStringSidW.argtypes = [
            _ctypes.c_void_p,
            _ctypes.POINTER(_wintypes.LPWSTR),
        ]
        advapi32.ConvertSidToStringSidW.restype = _wintypes.BOOL

        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            _wintypes.LPCWSTR,
            _wintypes.DWORD,
            _ctypes.POINTER(_ctypes.c_void_p),
            _ctypes.POINTER(_wintypes.ULONG),
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = _wintypes.BOOL

        # SetFileSecurityW ignores PROTECTED_DACL; SetNamedSecurityInfoW sets it.
        advapi32.SetNamedSecurityInfoW.argtypes = [
            _wintypes.LPWSTR,
            _wintypes.DWORD,
            _wintypes.DWORD,
            _ctypes.c_void_p,
            _ctypes.c_void_p,
            _ctypes.c_void_p,
            _ctypes.c_void_p,
        ]
        advapi32.SetNamedSecurityInfoW.restype = _wintypes.DWORD

        advapi32.GetSecurityDescriptorDacl.argtypes = [
            _ctypes.c_void_p,
            _ctypes.POINTER(_wintypes.BOOL),
            _ctypes.POINTER(_ctypes.c_void_p),
            _ctypes.POINTER(_wintypes.BOOL),
        ]
        advapi32.GetSecurityDescriptorDacl.restype = _wintypes.BOOL

        advapi32.GetNamedSecurityInfoW.argtypes = [
            _wintypes.LPCWSTR,
            _wintypes.DWORD,
            _wintypes.DWORD,
            _ctypes.POINTER(_ctypes.c_void_p),
            _ctypes.POINTER(_ctypes.c_void_p),
            _ctypes.POINTER(_ctypes.c_void_p),
            _ctypes.POINTER(_ctypes.c_void_p),
            _ctypes.POINTER(_ctypes.c_void_p),
        ]
        advapi32.GetNamedSecurityInfoW.restype = _wintypes.DWORD

        advapi32.GetSecurityDescriptorControl.argtypes = [
            _ctypes.c_void_p,
            _ctypes.POINTER(_wintypes.DWORD),
            _ctypes.POINTER(_wintypes.DWORD),
        ]
        advapi32.GetSecurityDescriptorControl.restype = _wintypes.BOOL

        advapi32.GetAce.argtypes = [
            _ctypes.c_void_p,
            _wintypes.DWORD,
            _ctypes.POINTER(_ctypes.c_void_p),
        ]
        advapi32.GetAce.restype = _wintypes.BOOL

        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = _wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [_wintypes.HANDLE]
        kernel32.CloseHandle.restype = _wintypes.BOOL
        kernel32.LocalFree.argtypes = [_ctypes.c_void_p]
        kernel32.LocalFree.restype = _ctypes.c_void_p

        advapi32._renforge_sid_bound = True

    def _renforge_bridge_win_sid_to_string(advapi32, kernel32, sid_ptr):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        if not sid_ptr:
            raise OSError("null SID pointer")
        if not isinstance(sid_ptr, _ctypes.c_void_p):
            sid_ptr = _ctypes.c_void_p(int(sid_ptr))
        string_sid = _wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, _ctypes.byref(string_sid)):
            raise OSError(_ctypes.get_last_error(), "ConvertSidToStringSidW failed")
        try:
            value = string_sid.value
            if not value:
                raise OSError("ConvertSidToStringSidW returned an empty SID")
            return str(value)
        finally:
            if string_sid:
                kernel32.LocalFree(string_sid)

    def _renforge_bridge_win_current_sid():
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        kernel32, advapi32 = _renforge_bridge_win_advapi_kernel()
        _renforge_bridge_win_bind_sid_apis(kernel32, advapi32)

        token = _wintypes.HANDLE()
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(),
            0x0008,  # TOKEN_QUERY
            _ctypes.byref(token),
        ):
            raise OSError(_ctypes.get_last_error(), "OpenProcessToken failed")
        try:
            size = _wintypes.DWORD(0)
            # First call sizes the buffer; ERROR_INSUFFICIENT_BUFFER is expected.
            advapi32.GetTokenInformation(token, 1, None, 0, _ctypes.byref(size))
            if size.value == 0:
                raise OSError(_ctypes.get_last_error(), "GetTokenInformation size query failed")
            buf = _ctypes.create_string_buffer(size.value)
            if not advapi32.GetTokenInformation(token, 1, buf, size.value, _ctypes.byref(size)):
                raise OSError(_ctypes.get_last_error(), "GetTokenInformation failed")

            class _SID_AND_ATTRIBUTES(_ctypes.Structure):
                _fields_ = [("Sid", _ctypes.c_void_p), ("Attributes", _wintypes.DWORD)]

            class _TOKEN_USER(_ctypes.Structure):
                _fields_ = [("User", _SID_AND_ATTRIBUTES)]

            user = _ctypes.cast(buf, _ctypes.POINTER(_TOKEN_USER)).contents
            return _renforge_bridge_win_sid_to_string(advapi32, kernel32, user.User.Sid)
        finally:
            kernel32.CloseHandle(token)

    def _renforge_bridge_win_set_protected_dacl(path):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        kernel32, advapi32 = _renforge_bridge_win_advapi_kernel()
        _renforge_bridge_win_bind_sid_apis(kernel32, advapi32)

        sddl = "D:P(A;;FA;;;%s)(A;;FA;;;SY)(A;;FA;;;BA)" % _renforge_bridge_win_current_sid()
        sd = _ctypes.c_void_p()
        size = _wintypes.ULONG()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, _ctypes.byref(sd), _ctypes.byref(size)
        ):
            raise OSError(
                _ctypes.get_last_error(),
                "ConvertStringSecurityDescriptorToSecurityDescriptorW failed",
            )
        try:
            dacl_present = _wintypes.BOOL(0)
            dacl_defaulted = _wintypes.BOOL(0)
            dacl = _ctypes.c_void_p()
            if not advapi32.GetSecurityDescriptorDacl(
                sd,
                _ctypes.byref(dacl_present),
                _ctypes.byref(dacl),
                _ctypes.byref(dacl_defaulted),
            ):
                raise OSError(_ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
            if not dacl_present or not dacl:
                raise OSError("security descriptor has no DACL")
            # SE_FILE_OBJECT=1; DACL_SECURITY_INFORMATION|PROTECTED_DACL_SECURITY_INFORMATION
            status = advapi32.SetNamedSecurityInfoW(
                str(path),
                1,
                0x00000004 | 0x80000000,
                None,
                None,
                dacl,
                None,
            )
            if status != 0:
                raise OSError(status, "SetNamedSecurityInfoW failed for %s" % path)
        finally:
            if sd:
                kernel32.LocalFree(sd)

    def _renforge_bridge_win_validate_protected_dacl(path):
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        kernel32, advapi32 = _renforge_bridge_win_advapi_kernel()
        _renforge_bridge_win_bind_sid_apis(kernel32, advapi32)

        class _ACL(_ctypes.Structure):
            _fields_ = [
                ("AclRevision", _wintypes.BYTE),
                ("Sbz1", _wintypes.BYTE),
                ("AclSize", _wintypes.WORD),
                ("AceCount", _wintypes.WORD),
                ("Sbz2", _wintypes.WORD),
            ]

        class _ACE_HEADER(_ctypes.Structure):
            _fields_ = [("AceType", _wintypes.BYTE), ("AceFlags", _wintypes.BYTE), ("AceSize", _wintypes.WORD)]

        sd = _ctypes.c_void_p()
        dacl = _ctypes.c_void_p()
        status = advapi32.GetNamedSecurityInfoW(
            str(path),
            1,  # SE_FILE_OBJECT
            0x00000004,  # DACL_SECURITY_INFORMATION
            None,
            None,
            _ctypes.byref(dacl),
            None,
            _ctypes.byref(sd),
        )
        if status != 0:
            raise OSError(status, "GetNamedSecurityInfoW failed for %s" % path)
        try:
            if not dacl:
                raise OSError("missing DACL on %s" % path)
            control = _wintypes.DWORD()
            revision = _wintypes.DWORD()
            if not advapi32.GetSecurityDescriptorControl(
                sd, _ctypes.byref(control), _ctypes.byref(revision)
            ):
                raise OSError(_ctypes.get_last_error(), "GetSecurityDescriptorControl failed")
            if not (control.value & 0x1000):  # SE_DACL_PROTECTED
                raise OSError("DACL is not protected on %s" % path)

            allowed = {_renforge_bridge_win_current_sid(), "S-1-5-18", "S-1-5-32-544"}
            protected = bool(control.value & 0x1000)  # SE_DACL_PROTECTED
            inherited_ace = False
            acl = _ctypes.cast(dacl, _ctypes.POINTER(_ACL)).contents
            for index in range(acl.AceCount):
                ace = _ctypes.c_void_p()
                if not advapi32.GetAce(dacl, index, _ctypes.byref(ace)):
                    raise OSError(_ctypes.get_last_error(), "GetAce failed")
                header = _ctypes.cast(ace, _ctypes.POINTER(_ACE_HEADER)).contents
                if header.AceType != 0:  # ACCESS_ALLOWED_ACE_TYPE
                    raise OSError("unexpected ACE type on %s" % path)
                if header.AceFlags & 0x10:  # INHERITED_ACE
                    inherited_ace = True
                # ACCESS_ALLOWED_ACE: header (4) + Mask (4) + SidStart
                sid_ptr = _ctypes.c_void_p(int(ace.value or 0) + 8)
                sid_text = _renforge_bridge_win_sid_to_string(advapi32, kernel32, sid_ptr)
                if sid_text not in allowed:
                    raise OSError("unexpected trustee on private path %s" % path)
            # Prefer SE_DACL_PROTECTED; accept explicit-only DACLs with no inherited ACEs.
            if not protected and inherited_ace:
                raise OSError("DACL is not protected on %s" % path)
            if not protected and acl.AceCount == 0:
                raise OSError("DACL is not protected on %s" % path)
        finally:
            if sd:
                kernel32.LocalFree(sd)

    def _renforge_bridge_path_is_symlink(path):
        import os as _os
        import stat as _stat

        try:
            st = _os.lstat(path)
            if _stat.S_ISLNK(st.st_mode):
                return True
        except FileNotFoundError:
            return False
        except OSError:
            pass
        if _os.name == "nt":
            return _renforge_bridge_win_is_reparse(path)
        return False

    def _renforge_bridge_validate_control_dir(project_root):
        """Validate existing private control path without creating or repairing it."""
        import os as _os
        import stat as _stat

        renforge_dir = _os.path.join(project_root, ".renforge")
        control_dir = _os.path.join(renforge_dir, "control")
        # Reject symlink/reparse ancestors before accepting control contents.
        if _renforge_bridge_path_is_symlink(renforge_dir):
            raise OSError("renforge directory must not be a symlink")
        if _renforge_bridge_path_is_symlink(control_dir):
            raise OSError("control directory must not be a symlink")
        try:
            st = _os.lstat(control_dir)
        except OSError:
            raise
        if not _stat.S_ISDIR(st.st_mode):
            raise OSError("control directory is not a directory")
        if _os.name == "nt":
            _renforge_bridge_win_validate_protected_dacl(control_dir)
        else:
            if hasattr(_os, "geteuid") and st.st_uid != _os.geteuid():
                raise OSError("control directory is not owned by the current user")
            if (st.st_mode & 0o777) != 0o700:
                raise OSError("control directory mode must be 0700")
        return control_dir

    def _renforge_bridge_validate_private_file_stat(st, path):
        import os as _os
        import stat as _stat

        if not _stat.S_ISREG(st.st_mode):
            raise OSError("bridge info is not a regular file: %s" % path)
        if _os.name == "nt":
            _renforge_bridge_win_validate_protected_dacl(path)
        else:
            if hasattr(_os, "geteuid") and st.st_uid != _os.geteuid():
                raise OSError("bridge info is not owned by the current user: %s" % path)
            if (st.st_mode & 0o777) != 0o600:
                raise OSError("bridge info mode must be 0600: %s" % path)

    def _renforge_bridge_read_starting_info(project_root):
        """Read and validate the reserved starting bridge.json without following links."""
        import json as _json
        import os as _os
        import stat as _stat

        control_dir = _renforge_bridge_validate_control_dir(project_root)
        path = _renforge_bridge_info_path(project_root)
        if _renforge_bridge_path_is_symlink(path):
            raise OSError("bridge info must not be a symlink")

        if _os.name == "nt":
            handle = None
            try:
                handle = _renforge_bridge_win_create_file(
                    path,
                    0x80000000,
                    0x00000001,
                    3,
                    0x00200000,
                )
                if _renforge_bridge_win_get_file_type(handle) != 1:
                    raise OSError("bridge info is not a regular disk file: %s" % path)
                attrs = _renforge_bridge_win_get_handle_attributes(handle)
                if attrs & 0x400:
                    raise OSError("bridge info is a reparse point: %s" % path)
                _renforge_bridge_win_validate_protected_dacl(path)
                payload = _renforge_bridge_win_read_handle(handle, _RENFORGE_BRIDGE_INFO_MAX_BYTES + 1)
            finally:
                if handle is not None:
                    _renforge_bridge_win_close_handle(handle)
        else:
            try:
                st = _os.lstat(path)
            except OSError:
                raise
            _renforge_bridge_validate_private_file_stat(st, path)
            if st.st_size > _RENFORGE_BRIDGE_INFO_MAX_BYTES:
                raise OSError("bridge info exceeds size limit")

            flags = _os.O_RDONLY
            if hasattr(_os, "O_NOFOLLOW"):
                flags |= _os.O_NOFOLLOW
            if hasattr(_os, "O_CLOEXEC"):
                flags |= _os.O_CLOEXEC
            fd = _os.open(path, flags)
            try:
                opened = _os.fstat(fd)
                _renforge_bridge_validate_private_file_stat(opened, path)
                if opened.st_dev != st.st_dev or opened.st_ino != st.st_ino:
                    raise OSError("bridge info identity changed during open")
                payload = _os.read(fd, _RENFORGE_BRIDGE_INFO_MAX_BYTES + 1)
            finally:
                try:
                    _os.close(fd)
                except OSError:
                    pass

        if len(payload) > _RENFORGE_BRIDGE_INFO_MAX_BYTES:
            raise OSError("bridge info exceeds size limit")
        try:
            data = _json.loads(payload.decode("utf-8"))
        except Exception:
            raise OSError("bridge info is not valid JSON")
        if not isinstance(data, builtins.dict):
            raise OSError("bridge info must be an object")
        if set(data.keys()) != set(_RENFORGE_BRIDGE_INFO_KEYS):
            raise OSError("bridge info keys are invalid")
        sv = data.get("schema_version")
        pv = data.get("protocol_version")
        if type(sv) is not int or isinstance(sv, bool) or sv != 1 or type(pv) is not int or isinstance(pv, bool) or pv != 1:
            raise OSError("bridge info version is invalid")
        if data.get("state") != "starting":
            raise OSError("bridge info is not in starting state")
        if data.get("host") != "127.0.0.1":
            raise OSError("bridge info host is invalid")
        port = data.get("port")
        if type(port) is not int or isinstance(port, bool) or port != 0:
            raise OSError("bridge info starting port must be 0")
        session_id = data.get("session_id")
        token = data.get("token")
        recorded_root = data.get("project_root")
        if not _renforge_bridge_is_session_id(session_id):
            raise OSError("bridge info session_id is invalid")
        if not _renforge_bridge_is_token(token):
            raise OSError("bridge info token is invalid")
        if not isinstance(recorded_root, str) or not recorded_root:
            raise OSError("bridge info project_root is invalid")
        if recorded_root != project_root:
            raise OSError("bridge info project_root mismatch")
        return {
            "schema_version": 1,
            "protocol_version": 1,
            "state": "starting",
            "session_id": session_id,
            "project_root": recorded_root,
            "host": "127.0.0.1",
            "port": 0,
            "token": token,
        }

    def _renforge_bridge_fsync_directory(directory):
        import os as _os

        if not hasattr(_os, "O_RDONLY"):
            return
        flags = _os.O_RDONLY
        if hasattr(_os, "O_DIRECTORY"):
            flags |= _os.O_DIRECTORY
        try:
            fd = _os.open(directory, flags)
        except OSError:
            return
        try:
            try:
                _os.fsync(fd)
            except OSError:
                pass
        finally:
            try:
                _os.close(fd)
            except OSError:
                pass

    def _renforge_bridge_write_ready_info(project_root, payload):
        """Atomically publish ready bridge.json into an existing private control dir."""
        import json as _json
        import os as _os
        import secrets as _secrets
        import stat as _stat

        control_dir = _renforge_bridge_validate_control_dir(project_root)
        path = _renforge_bridge_info_path(project_root)
        encoded = _json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _RENFORGE_BRIDGE_INFO_MAX_BYTES:
            raise OSError("ready bridge info exceeds size limit")

        if _renforge_bridge_path_is_symlink(path):
            raise OSError("bridge info destination must not be a symlink")
        if _os.path.lexists(path):
            try:
                st = _os.lstat(path)
            except OSError:
                raise
            _renforge_bridge_validate_private_file_stat(st, path)

        if _os.name == "nt":
            # Overwrite the reserved starting record in place. Unlink/MoveFileEx
            # against a just-validated private file hits ERROR_SHARING_VIOLATION
            # on Windows CI (file still visible to the scanner / prior open).
            import time as _time

            if _renforge_bridge_path_is_symlink(path):
                raise OSError("bridge info destination must not be a symlink")
            if not _os.path.lexists(path):
                raise OSError("starting bridge info is missing")
            _renforge_bridge_win_validate_protected_dacl(path)

            # OPEN_EXISTING + shared access + retries: exclusive CREATE_ALWAYS
            # still races antivirus (errno/winerror 32) on GHA runners.
            handle = None
            last_error = None
            for _ in range(40):
                try:
                    handle = _renforge_bridge_win_create_file(
                        path,
                        0xC0000000,  # GENERIC_READ | GENERIC_WRITE
                        0x00000007,  # FILE_SHARE_READ|WRITE|DELETE
                        3,  # OPEN_EXISTING
                        0x00000080,  # FILE_ATTRIBUTE_NORMAL
                    )
                    break
                except OSError as exc:
                    last_error = exc
                    win_err = getattr(exc, "winerror", None)
                    if win_err is None and exc.args and isinstance(exc.args[0], int):
                        win_err = exc.args[0]
                    if win_err in (5, 32):
                        _time.sleep(0.025)
                        continue
                    raise
            if handle is None:
                raise OSError("failed to open starting bridge info for ready publish") from last_error
            try:
                if _renforge_bridge_win_get_file_type(handle) != 1:
                    raise OSError("bridge info is not a regular disk file")
                _renforge_bridge_win_truncate_handle(handle)
                _renforge_bridge_win_write_handle(handle, encoded)
                _renforge_bridge_win_flush_handle(handle)
            finally:
                _renforge_bridge_win_close_handle(handle)

            _renforge_bridge_win_set_protected_dacl(path)
            _renforge_bridge_win_validate_protected_dacl(path)
            if _renforge_bridge_win_is_reparse(path):
                raise OSError("published bridge info must not be a reparse point")
        else:
            flags = _os.O_WRONLY | _os.O_CREAT | _os.O_EXCL
            if hasattr(_os, "O_NOFOLLOW"):
                flags |= _os.O_NOFOLLOW
            if hasattr(_os, "O_CLOEXEC"):
                flags |= _os.O_CLOEXEC

            temp_path = None
            fd = None
            last_error = None
            for _ in range(32):
                candidate = _os.path.join(
                    control_dir,
                    ".bridge.json.%s.tmp" % _secrets.token_hex(8),
                )
                try:
                    fd = _os.open(candidate, flags, 0o600)
                except FileExistsError as exc:
                    last_error = exc
                    continue
                except OSError as exc:
                    raise OSError("failed to create private temporary bridge info") from exc
                temp_path = candidate
                break
            if fd is None or temp_path is None:
                raise OSError("failed to allocate private temporary bridge info") from last_error

            try:
                opened = _os.fstat(fd)
                _renforge_bridge_validate_private_file_stat(opened, temp_path)
                written = 0
                while written < len(encoded):
                    chunk = _os.write(fd, encoded[written:])
                    if chunk <= 0:
                        raise OSError("short write while publishing bridge info")
                    written += chunk
                _os.fsync(fd)
                opened = _os.fstat(fd)
                _renforge_bridge_validate_private_file_stat(opened, temp_path)
                _os.close(fd)
                fd = None
                if _renforge_bridge_path_is_symlink(path):
                    raise OSError("bridge info destination must not be a symlink")
                _os.replace(temp_path, path)
                temp_path = None
                _renforge_bridge_fsync_directory(control_dir)
            finally:
                if fd is not None:
                    try:
                        _os.close(fd)
                    except OSError:
                        pass
                if temp_path is not None:
                    try:
                        if _os.path.lexists(temp_path) or _renforge_bridge_path_is_symlink(temp_path):
                            _os.unlink(temp_path)
                    except OSError:
                        pass

    def _renforge_publish_ready(bridge, port):
        """Validate reserved starting metadata and publish ready, or fail closed."""
        try:
            starting = _renforge_bridge_read_starting_info(bridge.project_root)
        except Exception:
            _renforge_bridge_startup_error(_RENFORGE_BRIDGE_STARTUP_INFO_CONFLICT)
            return False

        if (
            starting["session_id"] != bridge.session_id
            or starting["token"] != bridge.token
            or starting["project_root"] != bridge.project_root
            or starting["host"] != bridge.host
        ):
            _renforge_bridge_startup_error(_RENFORGE_BRIDGE_STARTUP_IDENTITY_MISMATCH)
            return False

        if type(port) is not int or isinstance(port, bool) or port < 1 or port > 65535:
            _renforge_bridge_startup_error(_RENFORGE_BRIDGE_STARTUP_PUBLICATION_FAILED)
            return False

        ready = {
            "schema_version": 1,
            "protocol_version": 1,
            "state": "ready",
            "session_id": bridge.session_id,
            "project_root": bridge.project_root,
            "host": "127.0.0.1",
            "port": port,
            "token": bridge.token,
        }
        try:
            _renforge_bridge_write_ready_info(bridge.project_root, ready)
        except Exception as exc:
            _renforge_bridge_startup_error(_RENFORGE_BRIDGE_STARTUP_PUBLICATION_FAILED)
            try:
                import sys as _sys
                detail = "%s: %s" % (type(exc).__name__, exc)
                # One line for CI logs; never include secrets (token is not in exc paths).
                _sys.stderr.write("RENFORGE_BRIDGE_STARTUP_DETAIL=%s\n" % detail.replace("\n", " ")[:500])
                _sys.stderr.flush()
            except Exception:
                pass
            return False
        return True

    def _renforge_listener(bridge):
        # The listener thread survives renpy.reload_script(), which restores
        # renpy.config from its post-import backup and *wipes the store* —
        # the __globals__ of init-python functions. A free-var reference to
        # ``socket`` then raises NameError when the 0.5s accept() timeout
        # fires ``except socket.timeout:``, silently killing the thread and
        # leaving the game running with a dead bridge. Local imports read
        # from sys.modules, which reload never touches, so the loop stays
        # alive across reloads. The helpers (_renforge_reply / publish /
        # _RenforgeRequest) are called inside the inner try/except, so a
        # transient NameError there is caught and only drops one connection;
        # they too use local imports for their stdlib references.
        import socket as _socket
        import json as _json
        server = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        server.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        published = False
        try:
            server.bind((bridge.host, bridge.port))
            bridge.port = server.getsockname()[1]
            # Accept connections before advertising a ready record. Publishing
            # first leaves a race where clients observe state="ready" but the
            # socket still rejects connections with ECONNREFUSED.
            server.listen(5)
            # Plain int only — never hang the bridge object off the store.
            setattr(renpy.store, "renforge_bridge_port", bridge.port)
            if not _renforge_publish_ready(bridge, bridge.port):
                bridge.stop.set()
                return
            published = True

            while not bridge.stop.is_set():
                try:
                    server.settimeout(0.5)
                    conn, _ = server.accept()
                except _socket.timeout:
                    continue
                except OSError:
                    # accept() can raise OSError (not just socket.timeout)
                    # on a recycled socket or a transient kernel error; never
                    # let it crash the loop the way a NameError on the bare
                    # ``socket`` name did before the local import.
                    continue

                try:
                    with conn:
                        # Bounded one-shot frame: 1 MiB max, 2s read budget.
                        conn.settimeout(2.0)
                        chunks = []
                        total = 0
                        max_bytes = 1 * 1024 * 1024
                        line = None
                        while True:
                            try:
                                piece = conn.recv(min(4096, max(1, max_bytes - total + 1)))
                            except Exception:
                                piece = b""
                            if not piece:
                                break
                            chunks.append(piece)
                            total += len(piece)
                            joined = b"".join(chunks)
                            if b"\n" in joined:
                                line = joined.split(b"\n", 1)[0]
                                break
                            if total > max_bytes:
                                _renforge_reply(conn, {"ok": False, "error": "authentication_failed"})
                                line = None
                                break
                        if not line:
                            continue
                        try:
                            msg = _json.loads(line.decode("utf-8"))
                        except Exception:
                            _renforge_reply(conn, {"ok": False, "error": "authentication_failed"})
                            continue
                        # builtins.dict: game code may shadow `dict` with a RevertableDict.
                        if not isinstance(msg, builtins.dict) or not isinstance(msg.get("token"), str):
                            _renforge_reply(conn, {"ok": False, "error": "authentication_failed"})
                            continue
                        provided = str(msg.get("token") or "")
                        expected = str(bridge.token or "")
                        try:
                            # Same-length only; mismatched lengths are invalid tokens.
                            token_ok = (
                                len(provided) == len(expected)
                                and _hmac.compare_digest(
                                    provided.encode("utf-8"),
                                    expected.encode("utf-8"),
                                )
                            )
                        except Exception:
                            token_ok = False
                        if not token_ok:
                            _renforge_reply(conn, {"ok": False, "error": "authentication_failed"})
                            continue

                        req = _RenforgeRequest(msg.get("command"), msg.get("payload"))
                        bridge.requests.put(req)
                        if req.event.wait(timeout=15.0):
                            if req.error is not None:
                                _renforge_reply(conn, {"error": req.error})
                            else:
                                _renforge_reply(conn, req.result)
                        else:
                            _renforge_reply(conn, {"error": "timeout_waiting_for_main_thread"})
                except Exception:
                    # One misbehaving connection — typically a client that
                    # timed out and hung up before the reply (the norm while
                    # reload_script blocks the main thread) — must never kill
                    # the accept loop and close the server socket with it.
                    continue
        except Exception:
            if not published:
                _renforge_bridge_startup_error(_RENFORGE_BRIDGE_STARTUP_PUBLICATION_FAILED)
                bridge.stop.set()
        finally:
            try:
                server.close()
            except Exception:
                pass

    def _renforge_older_engine_line():
        """The line a say statement shows, for Ren'Py 8.0-8.2, whose callbacks omit it, as written.

        The statement stores its text on ``_last_raw_what`` before the
        callbacks run. Only sayers that record their line also set
        ``_last_say_what``; ``extend`` does not, and shows the previous line,
        the interjection and its own text. The text is reported as written,
        with ``[...]`` interpolations unsubstituted: substituting it here would
        run the game's expressions again (a ``[next_line_number()]`` would
        advance on every callback), and the engine keeps no copy of the
        substituted line. 8.3+ pass the displayed line as ``what``. None when
        neither is known.
        """
        try:
            recorded = getattr(renpy.store, "_last_say_what", None)
            raw = getattr(renpy.store, "_last_raw_what", recorded)
        except Exception:
            return None
        if not isinstance(raw, builtins.str) or not raw:
            # A Python-driven say can leave the preceding statement in
            # _last_say_what. An explicitly empty raw line is unknown.
            return None
        try:
            node = renpy.game.script.lookup(renpy.game.context().current)
            sayer = getattr(node, "who", None)
        except Exception:
            sayer = None
        extends = sayer == "extend"
        if not extends and isinstance(sayer, builtins.str) and sayer.isidentifier():
            # `define more = extend`: a plain store name bound to the same
            # callable. A lookup only; the sayer expression is never evaluated.
            extend = getattr(renpy.store, "extend", None)
            extends = extend is not None and getattr(renpy.store, sayer, None) is extend
        if extends and isinstance(recorded, builtins.str):
            interjection = getattr(renpy.config, "extend_interjection", "") or ""
            return recorded + interjection + raw
        return raw

    def _renforge_say_who_expr():
        """The sayer of the say statement now running, as written; a lookup that evaluates nothing.

        A Say node's ``who``, and None while another statement runs (a
        Python-driven say) or when the statement cannot be looked up.
        ``_last_say_who`` is not used: a sayer with ``record_say=False``
        leaves it naming the previous speaker.
        """
        try:
            node = renpy.game.script.lookup(renpy.game.context().current)
        except Exception:
            return None
        if node.__class__.__name__ == "Say":
            return getattr(node, "who", None)
        return None

    def _renforge_sayer_is_extend(who_expr):
        """Whether a say statement's sayer is Ren'Py's ``extend`` (or a name bound to it)."""
        if not _renforge_is(who_expr, builtins.str):
            return False
        try:
            extend = vars(renpy.store).get("extend")
        except Exception:
            return False
        if extend is None:
            return False
        found, sayer = _renforge_store_expression(who_expr)
        return found and sayer is extend

    def _renforge_callback_fault(bridge, where, exc):
        """Report a bridge fault in an engine callback as one ``bridge.error`` event.

        The text is cut to 300 characters. Each fault repeated on the
        following interactions is reported once, even while another fault
        alternates with it; after an interaction that starts cleanly it is
        reported again.
        """
        text = _renforge_fault_text(exc)
        reported = getattr(bridge, "callback_faults", None)
        if not isinstance(reported, builtins.set):
            reported = bridge.callback_faults = builtins.set()
        if (where, text) in reported:
            return
        if len(reported) >= 32:
            # Faults whose text changes every time: keep the set small.
            reported.clear()
        reported.add((where, text))
        bridge.push_event("bridge.error", {"where": where, "error": text})

    def _renforge_in_root_gameplay():
        """Whether the game runs its own script: not init, a menu context, the main menu or a replay."""
        context = renpy.context()
        return not (renpy.context_nesting_level() != 0
                    or getattr(renpy, "is_init_phase", lambda: False)()
                    or getattr(context, "init_phase", False)
                    or getattr(context, "_menu", False)
                    or getattr(context, "_main_menu", False)
                    or getattr(renpy.store, "main_menu", False)
                    or getattr(renpy.store, "_in_replay", False))

    def _renforge_answer_nested_request(bridge):
        """Reply now to a request whose action opened a nested interaction.

        A handler whose action opened one (ShowMenu outside the game menu,
        call_in_new_context) would not return until that interaction ends;
        observe shows its state.
        """
        req = getattr(bridge, "nested_reply_request", None)
        if req is None or req.event.is_set():
            return
        bridge.nested_reply_request = None
        early = {"ok": True, "nested_interaction": True, "command": req.command,
                 "note": "the action opened a nested interaction; observe to see it"}
        # Echo an id the caller sent, as the normal reply does;
        # never one the bridge made up.
        explicit = _renforge_correlation_from_payload(getattr(req, "payload", None))
        if explicit is not None:
            early["interaction_id"] = explicit
        req.result = early
        req.event.set()

    def _renforge_install_callbacks(bridge):
        """Register the bridge's label, statement, say, exception, drain, interaction-start, quit and after-load callbacks."""
        # A reload or a fresh start ends any progression the old callbacks ran.
        _renforge_progress_finish("cancelled")
        def _renforge_on_quit():
            """Restore what a running progression changed before the game quits."""
            _renforge_progress_finish("cancelled")
        def _renforge_on_label(name, abnormal):
            """Record the label reached as a ``label`` event; a new start or a load clears any ending."""
            bridge.current_label = name
            bridge.push_event("label", {"label": name})
            if name in ("start", "_after_load", "_after_warp", "_start_replay"):
                bridge.pending_ending = None
                bridge.ending = None

        def _renforge_on_statement(name):
            """Mark a root script ``return`` as a pending ending; clear an ending when gameplay resumes."""
            if name != "return" and bridge.ending is None:
                return
            try:
                if not _renforge_in_root_gameplay():
                    return
                # Start(label) may target any game-defined label. Clear a
                # previous ending when root gameplay resumes, without relying
                # on a label named start or on the host seeing the first frame.
                bridge.ending = None
                if name != "return" or renpy.get_return_stack():
                    return
                filename, line = renpy.get_filename_line()
                bridge.pending_ending = {"reason": "script_return",
                                         "statement": {"file": filename, "line": line}}
            except Exception:
                # Missing lifecycle APIs must not break gameplay or guess an end.
                pass

        def _renforge_on_say(event, **kwargs):
            """Record each line once, as a ``say`` event with its speaker's display name."""
            # Callbacks fire several times per line ("begin"/"show"/"end"); record
            # the text once per line, on the first event that carries it.
            what = kwargs.get("what")
            if what is None and event in ("begin", "show"):
                # 8.3+ pass ``what``; 8.0-8.2 call the same hook without it.
                what = _renforge_older_engine_line()
            if event == "begin":
                bridge.say_id += 1
                bridge.say_recorded = False
                # last_say stays this interaction's dialogue until the line
                # is over; say_stale_from is the first generation that is not.
                bridge.say_stale_from = None
            if event == "end":
                bridge.say_ended_generation = bridge.observe_generation
                # A line shown with interact=False (a menu's caption) stays up
                # for the next interaction; any other line ends with this one.
                held = kwargs.get("interact", True) is False
                bridge.say_stale_from = bridge.observe_generation + (2 if held else 1)
            if event == "interact_done" and kwargs.get("exception"):
                # Rollback or an error left the line without its "end".
                bridge.say_stale_from = bridge.observe_generation + 1
            if event in ("begin", "show") and not what:
                # The line is unknown (a Python-driven say on 8.0-8.2): do not
                # keep reporting the previous one, and do not let observe fall
                # back to ``_last_say_what``, which still holds it.
                bridge.last_say = None
                bridge.say_unknown = True
                return
            if event in ("begin", "show") and not bridge.say_recorded:
                bridge.say_recorded = True
                bridge.say_unknown = False
                previous_say = bridge.last_say
                bridge.last_say = what
                sayer = _renforge_say_who_expr()
                if _renforge_sayer_is_extend(sayer):
                    # `extend` shows its line as the last recorded speaker's
                    # (_last_say_who); it has no name of its own.
                    who = _renforge_store_speaker(bridge)
                else:
                    who = _renforge_character_display_name(sayer)
                if not isinstance(who, builtins.str):
                    who = None
                bridge.last_who = who
                bridge.push_event("say", {"what": what, "who": who, "say_id": bridge.say_id,
                                          "seen": _renforge_seen_current()})
                try:
                    prefs = getattr(renpy.store, "_preferences", None)
                    afm = bool(getattr(prefs, "afm_enable", False)) if prefs is not None else False
                except Exception:
                    afm = False
                if afm:
                    bridge.interaction_counter += 1
                    _renforge_emit_business(
                        "auto.advanced",
                        from_interaction=bridge.interaction_counter - 1,
                        to_interaction=bridge.interaction_counter,
                        previous_dialogue=previous_say,
                        dialogue=what,
                    )

        def _renforge_exception_handler(short_msg, full_msg, traceback_fn):
            """Report a game exception as an ``exception`` event, then defer to the previous handler."""
            bridge.pending_ending = None
            _renforge_progress_finish("crash")
            bridge.push_event("exception", {"short": short_msg, "full": full_msg})
            lines = [line.strip() for line in builtins.str(short_msg or "").splitlines() if line.strip()]
            bridge.last_exception = {"message": lines[-1] if lines else None,
                                     "traceback_file": traceback_fn if isinstance(traceback_fn, builtins.str) else None}
            previous = bridge.prev_exception_handler
            if callable(previous):
                return previous(short_msg, full_msg, traceback_fn)
            return False  # not handled: let Ren'Py show its normal error screen

        def _renforge_on_start_interact():
            """Count the interaction, stamp screens, confirm an ending, answer a nested request.

            The engine calls this unguarded on every interaction, so a bridge
            fault is reported as a ``bridge.error`` event and never reaches
            the game; script control flow passes through.
            """
            # Once per ui.interact, before the redraw loop. restart_interaction
            # stays inside that call and must not change the generation.
            previous_generation = int(getattr(bridge, "observe_generation", 0))
            bridge.observe_generation = previous_generation + 1

            def advance_progression():
                """Count the line renforge_act skipped past; finish at its step limit."""
                operation = bridge.progression
                if operation is not None and operation["active"]:
                    try:
                        # Skipping ends with the line it was turned on for; the next
                        # check turns it on again for the next one.
                        renpy.config.skipping = None
                        if operation["enabled_generation"] == previous_generation:
                            operation["steps"] += 1
                            operation["enabled_generation"] = None
                        if operation["steps"] >= operation["max_steps"]:
                            _renforge_progress_finish("max_steps")
                    except Exception as exc:
                        # As in _renforge_progress_tick: end the progression,
                        # restoring what it changed, with the fault text.
                        if _renforge_is_script_control_flow(exc):
                            raise
                        if operation["active"]:
                            operation["error"] = _renforge_fault_text(exc)
                        _renforge_progress_finish("error")

            def apply_transitions_off():
                """Once per launch, turn transitions off when the launcher asks for it.

                It asks only when the session's preferences are its own, never the player's."""
                if not getattr(bridge, "transitions_applied", False):
                    bridge.transitions_applied = True
                    import os as _os  # a reload_script store wipe removes module globals
                    if _os.environ.get("RENFORGE_BRIDGE_TRANSITIONS") == "off":
                        prefs = getattr(renpy.store, "_preferences", None)
                        if prefs is not None and hasattr(prefs, "transitions"):
                            prefs.transitions = 0

            # Each step on its own: a screen-stamping fault must not keep a
            # root return from being confirmed as an ending.
            faulted = False
            for step in (_renforge_ensure_after_load_hook, advance_progression, _renforge_stamp_screens,
                         _renforge_commit_ending, apply_transitions_off):
                try:
                    step()
                except Exception as exc:
                    if _renforge_is_script_control_flow(exc):
                        raise
                    faulted = True
                    _renforge_callback_fault(bridge, "start_interact", exc)
            try:
                _renforge_answer_nested_request(bridge)
            except Exception as exc:
                faulted = True
                _renforge_callback_fault(bridge, "start_interact", exc)
            if not faulted:
                # A clean interaction ends a run of repeats; a fault is
                # reported again if it comes back.
                bridge.callback_faults = builtins.set()

        # 8.1+ runs the list. 8.0 runs the single ``label_callback`` and has
        # no list; assigning one would not be called.
        label_callbacks = getattr(renpy.config, "label_callbacks", None)
        # `list` in init python is RevertableList, so a config list fails that check.
        if isinstance(label_callbacks, builtins.list):
            label_callbacks.append(_renforge_on_label)
        elif hasattr(renpy.config, "label_callback"):
            previous_label = renpy.config.label_callback

            def _renforge_on_label_compat(name, abnormal=False):
                _renforge_on_label(name, abnormal)
                if callable(previous_label):
                    return previous_label(name, abnormal)

            renpy.config.label_callback = _renforge_on_label_compat
        renpy.config.all_character_callbacks.append(_renforge_on_say)
        statement_callbacks = getattr(renpy.config, "statement_callbacks", None)
        if statement_callbacks is not None and not any(
                getattr(callback, "__name__", "") == "_renforge_on_statement"
                for callback in statement_callbacks):
            statement_callbacks.append(_renforge_on_statement)
        bridge.prev_exception_handler = renpy.config.exception_handler
        renpy.config.exception_handler = _renforge_exception_handler
        renpy.config.periodic_callbacks.append(renforge_drain_bridge)
        start_callbacks = getattr(renpy.config, "start_interact_callbacks", None)
        if start_callbacks is None:
            start_callbacks = []
            renpy.config.start_interact_callbacks = start_callbacks
        already_observing = any(
            getattr(callback, "__name__", "") == "_renforge_on_start_interact"
            for callback in start_callbacks
        )
        if not already_observing:
            start_callbacks.append(_renforge_on_start_interact)
        quit_callbacks = getattr(renpy.config, "quit_callbacks", None)
        if quit_callbacks is None:
            quit_callbacks = []
            renpy.config.quit_callbacks = quit_callbacks
        if not any(getattr(callback, "__name__", "") == "_renforge_on_quit" for callback in quit_callbacks):
            quit_callbacks.append(_renforge_on_quit)
        _renforge_ensure_after_load_hook()

    def renforge_start_bridge():
        existing = getattr(_renforge_runtime, "bridge", None)
        if existing is not None:
            # renpy.reload_script() keeps the process — the listener thread,
            # its socket and this sys.modules entry all survive — but restores
            # renpy.config from its post-import backup before re-running this
            # init block. Every callback registered at first start is wiped
            # with it, so the bridge kept accepting connections that nothing
            # drained. Re-register on the fresh config and reuse the live
            # socket; never bind a second one.
            already_registered = any(
                getattr(callback, "__name__", "") == "renforge_drain_bridge"
                for callback in renpy.config.periodic_callbacks
            )
            if not already_registered:
                _renforge_install_callbacks(existing)
                setattr(renpy.store, "renforge_bridge_port", existing.port)
            return

        # Absent token means the launcher did not request a bridge — stay off.
        raw_token = os.environ.get("RENFORGE_BRIDGE_TOKEN")
        if raw_token is None:
            return

        token = "" if raw_token is None else str(raw_token).strip()
        session_id = os.environ.get("RENFORGE_BRIDGE_SESSION_ID", "")
        session_id = "" if session_id is None else str(session_id).strip()
        project_root = os.environ.get("RENFORGE_BRIDGE_PROJECT_ROOT", "")
        project_root = "" if project_root is None else str(project_root).strip()

        identity_ok = True
        if not _renforge_bridge_is_token(token) or not _renforge_bridge_is_session_id(session_id):
            identity_ok = False
        elif not project_root or not os.path.isabs(project_root):
            identity_ok = False
        else:
            try:
                if _renforge_bridge_path_is_symlink(project_root):
                    identity_ok = False
                elif not os.path.isdir(project_root):
                    identity_ok = False
                else:
                    canonical = os.path.realpath(project_root)
                    if canonical != project_root:
                        # Env must already be the canonical absolute root.
                        identity_ok = False
                    else:
                        project_root = canonical
            except OSError:
                identity_ok = False

        if not identity_ok:
            _renforge_bridge_startup_error(_RENFORGE_BRIDGE_STARTUP_IDENTITY_MISMATCH)
            return

        # Host is fixed to loopback; ignore any alternate host env.
        host = "127.0.0.1"
        try:
            port = int(os.environ.get("RENFORGE_BRIDGE_PORT", "0") or "0")
        except (TypeError, ValueError):
            port = 0
        if port < 0 or port > 65535:
            port = 0

        bridge = _RenforgeBridge(host, port, token, project_root, session_id)
        _renforge_runtime.bridge = bridge

        _renforge_install_callbacks(bridge)

        thread = threading.Thread(
            target=_renforge_listener,
            args=(bridge,),
            daemon=True,
            name="renforge.bridge.listener",
        )
        bridge.thread = thread
        thread.start()

    renforge_start_bridge()
