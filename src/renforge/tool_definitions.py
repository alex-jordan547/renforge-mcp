from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from typing_extensions import NotRequired, TypedDict

from .tool_schema import (
    _CAPTURE_NAME_SCHEMA,
    _CONTROL_ACTIONS,
    _SCAN_SECTIONS,
    _SCENARIO_ACTIONS,
    _SCREENSHOT_PARAMETER_SCHEMAS,
    _SCROLL_SCHEMA,
    _SEND_INPUT_ONEOF,
    _STATE_PROFILES,
    _VARIABLE_NAME_SCHEMA,
    _WAIT_UNTIL_ONEOF,
    _enum,
    _limits,
    _oneof_present,
    _scenario_step_schema,
)


class ScrollInput(TypedDict):
    x: float
    y: float
    direction: Literal["up", "down"]
    amount: NotRequired[int]


@dataclass(frozen=True)
class ToolDefinition:
    description: str
    annotations: dict[str, bool]
    parameters: dict[str, str]
    parameter_schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    input_schema: dict[str, Any] = field(default_factory=dict)
    parameter_types: dict[str, Any] = field(default_factory=dict)


def _ann(
    *,
    readOnlyHint: bool,
    idempotentHint: bool,
    destructiveHint: bool,
    openWorldHint: bool,
) -> dict[str, bool]:
    return {
        "readOnlyHint": readOnlyHint,
        "idempotentHint": idempotentHint,
        "destructiveHint": destructiveHint,
        "openWorldHint": openWorldHint,
    }


_ISOLATION_PARAMETERS = {
    "savedir": (
        "Save location. `temporary` isolates the session: saves, persistent data, "
        "preferences, and HOME go to a disposable folder, so the game cannot read "
        "or write the user's normal Ren'Py saves. Omitted, empty, or `auto` follows "
        "`RENFORGE_ISOLATION` (`temporary` to isolate every launch; otherwise the "
        "game's normal save directory, as `existing` or `default` selects). Any other "
        "non-empty value is an arbitrary save directory path that is created if "
        "missing and is never removed by stop. Use `renforge_saves(action=\"import\")` "
        "to copy selected host slots into an isolated session."
    ),
    "persistent": (
        "Persistent state follows the selected save directory. Omitted or `auto` "
        "selects `empty` for a fresh temporary directory and `existing` "
        "for a reused directory. `empty` requires `savedir=temporary`; it never "
        "deletes existing persistent files. Use save import to copy selected slots."
    ),
    "home": (
        "Process HOME for the launched game. Omitted, empty, or `auto` follows "
        "`savedir`: a private directory for `savedir=temporary`, so preferences "
        "and `~/.renpy` writes miss the user's files; the host HOME for "
        "`savedir=existing`; and for a `savedir` path what `RENFORGE_ISOLATION` "
        "selects (the host HOME unless it is `temporary`). "
        "Pass `temporary` or `existing` to choose explicitly. Any other non-empty "
        "value is an explicit HOME path."
    ),
    "preferences": (
        "Preferences share Ren'Py's persistent storage. Omitted or `auto` "
        "selects `empty` for a fresh temporary save directory and `existing` for "
        "a reused directory. `empty` requires `savedir=temporary`; preferences "
        "are isolated by storage selection, without resetting host state."
    ),
}

_ISOLATION_PARAMETER_SCHEMAS = {
    "persistent": _enum("auto", "existing", "empty"),
    "preferences": _enum("auto", "existing", "empty"),
}


TOOL_DEFINITIONS: dict[str, ToolDefinition] = {
    "renforge_info": ToolDefinition(
        description=(
            "Call this first. It returns the active project target (dashboard, \"serve_default\" "
            "or cwd), plus local runtime hints and RenForge version. Use this to determine the "
            "project path you should pass to project-scoped tools."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={},
    ),
    "renforge_context": ToolDefinition(
        description=(
            "Return the same full payload as `renforge_info`, including active project discovery, "
            "dashboard/runtime hints, and RenForge version. This is an alias, not a reduced view."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={},
    ),
    "renforge_inspect_image": ToolDefinition(
        description=(
            "Inspect a local image file and optionally crop/zoom it before returning PNG bytes. "
            "Use this for artifact review without launching the game."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "image_path": "Local image path to load and inspect.",
            "crop_x": "Pixel offset from left for the crop rectangle origin.",
            "crop_y": "Pixel offset from top for the crop rectangle origin.",
            "crop_width": "Optional crop width in pixels; 0 keeps full width.",
            "crop_height": "Optional crop height in pixels; 0 keeps full height.",
            "scale": "Scale multiplier applied after crop; > 1 zooms in, < 1 zooms out.",
        },
        parameter_schemas={
            "crop_x": {"minimum": 0},
            "crop_y": {"minimum": 0},
            "crop_width": {"minimum": 0},
            "crop_height": {"minimum": 0},
            "scale": _limits(0.1, 16.0),
        },
    ),
    "renforge_inspect_project": ToolDefinition(
        description=(
            "Read-only static analysis of a Ren'Py project: scan metadata and file structure without "
            "starting the game engine. Use this for safe project triage before runtime actions."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Absolute or relative Ren'Py project root containing `game/`.",
        },
    ),
    "renforge_scan_project": ToolDefinition(
        description=(
            "Search project scripts with bounded output. Use `sections`, `file_glob`, and `symbol` for "
            "focused indexing, then paginate with `offset` and `limit` for stable batches."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root to index for static analysis.",
            "sections": (
                "Optional sections: `files`, `variables`, `graph`, `labels`, `jumps`, `calls`, `menus`, `characters`, "
                "`images`, and `unresolved_targets`."
            ),
            "file_glob": "Optional filename glob filter for targeted scan files.",
            "symbol": "Filter matches for this symbol; empty keeps section-wide scan.",
            "offset": "Zero-based pagination offset for scan results.",
            "limit": "Maximum items per page. Keep values bounded to avoid large payloads.",
        },
        parameter_schemas={
            "sections": {"items": _enum(*_SCAN_SECTIONS)},
            "offset": {"minimum": 0},
            "limit": _limits(1, 1_000),
        },
    ),
    "renforge_find_references": ToolDefinition(
        description=(
            "Find symbol definitions and references across scripts and templates with the same pagination "
            "controls as scan. Useful before editing or renaming project identifiers."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root where symbol references should be resolved.",
            "symbol": "Symbol name to resolve (for example label, define, or python identifier).",
            "file_glob": "Optional glob filter limiting candidate files.",
            "offset": "Zero-based pagination offset for matches.",
            "limit": "Maximum results to return; keep this bounded for large codebases.",
        },
        parameter_schemas={
            "symbol": {"pattern": r"^[A-Za-z_][A-Za-z0-9_]*$"},
            "offset": {"minimum": 0},
            "limit": _limits(1, 1_000),
        },
    ),
    "renforge_parse_lint": ToolDefinition(
        description=(
            "Parse existing Ren'Py lint output text and return normalized diagnostics. This does not run Ren'Py, "
            "does not execute code, and does not touch the runtime."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={"text": "Existing Ren'Py lint output text to parse."},
    ),
    "renforge_validate": ToolDefinition(
        description=(
            "Run Ren'Py `lint` against a clean shadow copy of the project tree: no live session artifacts, optional "
            "staged bytes overlaid, and RenForge never publishes staged or copied bytes into the project. Lint "
            "executes the project's `init python` blocks with your privileges, so the shadow does not sandbox "
            "arbitrary writes made by project code. The shadow "
            "omits RenForge-injected files "
            "using `.renforge/control/artifacts.json` when available plus the known `zzrenforge_*` and "
            "`00renforge_session_*` prefixes. Linked directories are never copied byte-for-byte and are reported in "
            "`skipped_links`; a link under `game/` (case-insensitive) is scanned read-only with an entry cap and time "
            "budget for scripts Ren'Py loads (`.rpy`/`.rpym`, a compiled `.rpyc`/`.rpymc`, or `*_ren.py`), and "
            "`complete`/`ok` are false when one is found or the target cannot "
            "be inspected. A fully scanned source-free linked asset directory is represented by zero-byte placeholder "
            "files for lint (counted as files, not bytes; `degraded=true`), so expected image/audio names still "
            "resolve without copying asset bytes. Media files (images, audio, fonts, video) are also represented by "
            "zero-byte placeholders by default: lint resolves their names, not their contents, and init code that "
            "opens media bytes sees empty files, so a failed result that used placeholders carries a `hint`. Set "
            "`RENFORGE_SHADOW_MEDIA=copy` for a faithful shadow; media bytes "
            "then count toward the byte quota. Other files are copied. Quotas default to 10000 files, "
            "500 MiB, and 50000 directories (media placeholders count as files, not bytes) and are configurable with "
            "`RENFORGE_SHADOW_MAX_FILES`, `RENFORGE_SHADOW_MAX_BYTES`, and `RENFORGE_SHADOW_MAX_DIRS`. Lint "
            "runs with `--error-code`, so reported errors produce a non-zero return code. This may download and cache "
            "the Ren'Py SDK; it uses the requested `version` (or `stable`), and never a launcher found inside the "
            "project being validated. The result reports `sdk_version` and `placeholders` (files materialized by name "
            "only). A timeout or truncated transcript is never "
            "reported as success."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=False,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Ren'Py project root containing `game/`.",
            "version": (
                "Ren'Py SDK version selector: `stable` (default) or an explicit version such as `8.5.3`. "
                "`stable` honors `RENPY_SDK_STABLE_VERSION`. The project tree is never searched for an SDK."
            ),
            "checks": "Optional checks. Only `[\"lint\"]` is supported; any other value is rejected.",
            "staged": (
                "Optional overlay map from a project-relative (`game/script.rpy`) or game-relative (`script.rpy`) "
                "path to UTF-8 text. Staged bytes live only in the temporary shadow and count against shadow quotas."
            ),
            "keep_shadow": "Keep the temporary shadow after validation and return `shadow_path`; cleanup then belongs to the caller.",
            "timeout": (
                "Lint timeout in seconds. `0` derives `min(180, max(1, attestation_timeout*3))` (90 seconds by "
                "default); explicit values are clamped to 1-600."
            ),
        },
        parameter_schemas={
            "checks": {"items": _enum("lint")},
            "staged": {"type": "object", "additionalProperties": {"type": "string"}},
            "timeout": _limits(0, 600),
        },
        parameter_types={"staged": dict[str, str] | None},
    ),
    "renforge_launch": ToolDefinition(
        description=(
            "Start or attach a running game session with Live Editor enabled by default (pass editor=false for non-editor "
            "runtime launch). Launch starts the background startup flow, usually returning while startup is still in progress; "
            "poll `renforge_launch_status` and capture with `renforge_screenshot` before interaction. "
            "Saves and HOME default to the user's own; pass `savedir=temporary` (or set `RENFORGE_ISOLATION=temporary`) "
            "to isolate saves, persistent data, preferences, and HOME so the session does not read or write the user's "
            "normal Ren'Py state. The ready payload includes `session_id` and an `isolation` object (a reused game started "
            "by another process has no `session_id`; its `isolation` is what its bridge reports). "
            "It may download/cache the selected SDK, inject session-owned `.rpy` files and editor assets under `game/`, and "
            "publish authenticated ownership/bridge metadata under `.renforge/control/`. `renforge_stop` removes only owned "
            "session artifacts. Copy selected host slots into an isolated session with "
            "`renforge_saves(action=\"import\")` instead of bind-mounting the user tree."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root passed to the launcher and runtime bridge.",
            "warp": (
                "Optional Ren'Py `file.rpy:line` startup target; this launch tool does not resolve label names. "
                "A warp launch replaces a running game like `renforge_jump`: with every isolation knob omitted or "
                "`auto`, it keeps the saves and HOME isolation of the game it replaces (a fresh session; "
                "imported slots are not carried over)."
            ),
            "language": (
                "Optional Ren'Py language code set as `RENPY_LANGUAGE` for a fresh game process. Ren'Py persists "
                "it as `preferences.language`, so this changes the stored preference, not just one session; for "
                "verification use `savedir='temporary'` (and `persistent='empty'`, which requires an isolated "
                "savedir) or restore the language afterward. It cannot change an already-running session, and only "
                "`renforge_launch` accepts it: a later jump/new-game/Warp relaunch uses the stored preference. "
                "`language_applied` is `true`, `false`, or `null` when the bridge did not report a language; a "
                "successful launch with the default savedir adds a `warning` because it changed the stored preference."
            ),
            "version": "Launcher version selector, either `stable` or an explicit semantic version (for example `8.5.3`).",
            "editor": "Enable/disable live editor injection; default True for interactive work.",
            "display": (
                "Display strategy: `auto`, `native`, `xvfb`, or `external`. The accepted token `none` returns an error because "
                "Ren'Py requires a display surface."
            ),
            "audio": "Audio strategy: `auto`, `native`, `dummy`, or `none`; both `dummy` and `none` use SDL dummy audio.",
            **_ISOLATION_PARAMETERS,
            "cleanup_on_stop": (
                "When true, stop removes only the disposable session directory created for "
                "isolated `savedir`/`home` (saves plus private HOME). Arbitrary save "
                "directories, explicit HOME paths, and existing user files are not deleted."
            ),
            "timeout": (
                "Ren'Py background startup deadline in seconds (0 uses the launcher default). This does not control the MCP "
                "response wait; poll `renforge_launch_status` after a `starting` result."
            ),
        },
        parameter_schemas={
            "display": _enum("auto", "native", "xvfb", "external", "none"),
            "audio": _enum("auto", "native", "dummy", "none"),
            **_ISOLATION_PARAMETER_SCHEMAS,
            "timeout": {"minimum": 0},
            "language": {"maxLength": 64},
        },
    ),
    "renforge_launch_status": ToolDefinition(
        description=(
            "Poll launch progress and return `idle`, `starting`, `ready`, `failed`, `closing`, or `closed`. Use after any "
            "launch start when the first call has not returned an immediate ready state. A ready payload repeats "
            "`session_id` and the `isolation` object from launch (only `isolation` for a game started by another process)."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={"project_path": "Project root currently being launched or running."},
    ),
    "renforge_jump": ToolDefinition(
        description=(
            "Restart into a specific label/file position and keep interacting in a fresh game session. If needed, this may "
            "download and cache the required SDK before restart. Isolation matches `renforge_launch` (opt in with "
            "`savedir=temporary`). With every isolation knob omitted or `auto`, a relaunch that replaces an isolated game this server (or its dashboard) owns stays isolated; it still gets a fresh session, so slots imported into the old one are not carried over. "
            "Use for deterministic positioning before scripted checks."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root containing the target game.",
            "target": "Label name or `file:line` destination for relaunch.",
            "version": "Runtime version to use when restarting at target.",
            **_ISOLATION_PARAMETERS,
        },
        parameter_schemas=dict(_ISOLATION_PARAMETER_SCHEMAS),
    ),
    "renforge_new_game": ToolDefinition(
        description=(
            "Restart at `start` and begin a new story progression. This may download and cache the required SDK before the "
            "fresh launch. Isolation matches `renforge_launch` (opt in with `savedir=temporary`). With every isolation knob omitted or `auto`, a relaunch that replaces an isolated game this server (or its dashboard) owns stays isolated; it still gets a fresh session, so slots imported into the old one are not carried over. "
            "Prefer this for clean scenario entry rather than reusing unstable runtime state."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root containing the game to restart.",
            "version": "Runtime version used for the fresh launch.",
            **_ISOLATION_PARAMETERS,
        },
        parameter_schemas=dict(_ISOLATION_PARAMETER_SCHEMAS),
    ),
    "renforge_stop": ToolDefinition(
        description=(
            "Stop the live runtime and cleanup the launch/session state. Running games may be interrupted, and "
            "active quick-save/lock state should be considered volatile after stop."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=False,
        ),
        parameters={"project_path": "Project root whose active launch should be stopped."},
    ),
    "renforge_game_state": ToolDefinition(
        description=(
            "Read full live state for debugging and monitoring. Use this before/after interactions to verify "
            "state deltas without changing variables directly. Request optional sections such as `metrics` and `audio`."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with an active live session.",
            "include": "Optional sections to include in addition to default state (for example metrics, audio).",
        },
        parameter_schemas={"include": {"items": _enum("metrics", "audio")}},
    ),
    "renforge_game_state_compact": ToolDefinition(
        description=(
            "Read bounded live state with explicit variable limits and payload caps for large sessions. "
            "Use this in loops and scripts to keep responses predictable."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with an active live session.",
            "variable_names": "Restrict output to these variable names.",
            "variable_prefix": "Filter variable names by this prefix.",
            "state_profile": "Compact shape policy: `minimal`, `interaction`, `debug`, or `full`.",
            "max_depth": "Maximum object nesting depth to serialize, from 0 through 20.",
            "max_items": "Maximum variable count before trimming, from 1 through 10000.",
            "max_output_bytes": "Payload cap in bytes, from 64 through 2000000.",
        },
        parameter_schemas={
            "state_profile": _enum(*_STATE_PROFILES),
            "max_depth": _limits(0, 20),
            "max_items": _limits(1, 10_000),
            "max_output_bytes": _limits(64, 2_000_000),
        },
    ),
    "renforge_inspect_screen": ToolDefinition(
        description=(
            "Inspect a named active screen, including layer, scope and arguments. Useful for branch verification "
            "before choosing click or hover selectors."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active game session.",
            "name": "Screen name to inspect in the live bridge state.",
        },
    ),
    "renforge_explain": ToolDefinition(
        description=(
            "Explain where game content is defined and what it does, read from the running game's loaded syntax "
            "trees without evaluating their code; only `id` runs game code, because it finds the control as "
            "renforge_observe does, which asks each button's action whether it is selected or sensitive, as Ren'Py "
            "itself does on every interaction. Works for games that ship only .rpa/.rpyc files. With no selector "
            "it returns labels and screens with file:line, filtered by a case-insensitive `query` name substring, "
            "plus file counts showing how many sources exist on disk. `label` returns the statements of a label, "
            "flattened depth-first with file, line and text. `screen` returns the displayable tree of a screen. "
            "`id` (a control id from renforge_observe) or `source` (a file:line from a control or input candidate) "
            "returns the statement there, its keyword arguments, and the if/for/use conditions enclosing it; "
            "when several `use` paths lead to an `id` control, `conditions` keeps only their shared leading "
            "conditions and `paths` lists each (`paths_truncated` when some were left out). "
            "`search` finds text in every loaded statement (dialogue, Python source, conditions, menu choices, "
            "jump targets) and returns file:line with the enclosing label, e.g. to find what gates a message. "
            "Results for a label, screen, id, or source also carry `values` when any could be read: the current "
            "values of the plain variables their conditions read (`values_truncated` names those cut short). "
            "`variables` reads named "
            "store variables or dotted fields (`player.day`, `persistent.seen_intro`) as data, so what is on screen "
            "can be checked against the state of the playthrough. Values are read without running game code: "
            "attributes come from the instance and class namespaces, so no function, method, property or "
            "`__getattr__` of the game runs; a list, dict or set class the game defines shows its `type` and the "
            "`entries` its base type holds; the variable's own game object comes back as its simple public instance "
            "fields, and objects inside it as `<type>`; a dict key other than a plain string, number, bool or None "
            "shows as `<type>`. Each value lists at most 40 entries per "
            "container, 3 levels deep, 200 characters per string or dict key, and 400 values in all (an int wider "
            "than 1024 bits shows as `<int: N bits>`); a long top-level "
            "container adds `size`, and `truncated` with `cut` names what was cut short (a string key that is a "
            "plain name can be read by path: `flags.scene_a`). A name that cannot be read is an error entry of its own. Output is bounded by `limit`."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active game session.",
            "label": "Label name to explain. Pass at most one of label, screen, id, source, or search.",
            "screen": "Screen name to explain. Pass at most one of label, screen, id, source, or search.",
            "id": "Control id from renforge_observe to trace back to its screen-language statement.",
            "source": "A `file:line` reported as `source` by renforge_observe controls or input candidates.",
            "query": "Index only: case-insensitive substring to filter label and screen names.",
            "search": "Case-insensitive text to find in all loaded statements, including Python source.",
            "variables": (
                "Store variable names or dotted fields to read as data, e.g. [\"day\", \"player.day\"]. "
                "Pass it alone, without label, screen, id, source, search or query. At most 100 names are read, "
                "and reading stops once the values reach 16 MiB encoded; names left out make the reply "
                "`truncated: true`."
            ),
            "limit": "Maximum statements, nodes, or index entries to return (1-2000, default 200).",
        },
        parameter_schemas={
            "label": {"type": "string"},
            "screen": {"type": "string"},
            "id": {"type": "string"},
            "source": {"type": "string"},
            "query": {"type": "string"},
            "search": {"type": "string"},
            "limit": _limits(1, 2000),
        },
    ),
    "renforge_advance": ToolDefinition(
        description=(
            "Advance one dialogue event from the currently active queue. Prefer `renforge_control(action=\"advance\")` "
            "only when you intentionally need control-command consistency with other navigation actions."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={"project_path": "Project root of the running live session."},
    ),
    "renforge_observe": ToolDefinition(
        description=(
            'Look at the running game: one compact snapshot of the current interaction. Read forward first. '
            'dismiss: a line or pause the player clicks past; renforge_advance continues it. wait: a pause that '
            'normally ends by itself (a hard pause with no delay does not); observe again. choose: the game waits for a decision; pick one of controls with '
            'renforge_select_choice or renforge_click_element (by id). none: nothing known moves it on; check '
            'omitted, keys, input_candidates, and the screenshot. dialogue is the current line (who, what). controls '
            'are the gameplay buttons, choices, inputs, bars, and drags, each with its id, text, action, operations '
            '(click, text, value, drop), and source (file:line). chrome is the game\'s interface (quick menu, and '
            'buttons whose only actions open menus, save, skip, or roll back), reduced to id and text; it becomes '
            'controls only when nothing else moves the game on (a disclaimer\'s Continue). Buttons on screens kept '
            'up across lines (kept_up, such as a phone or codex HUD) stay controls, but never stop a line from being '
            'continued. keys lists the screens\' own key bindings ("Press SPACE to go on") with the binding and '
            'its action. readout is other text on screen. stable=false (with unstable_reason transition, pause, or '
            'not_ready) means the screen is still changing: observe again before acting on a control. label is the '
            'label holding the running statement. seen=true means this line, menu, or hub already finished once '
            'since launch, so the playthrough is going in circles. lifecycle.phase is playing, main_menu, ended, or '
            'unknown; ended needs a confirmed root script return, so a main menu alone is not an ending. game_error '
            'is set while Ren\'Py\'s exception screen is up. Pass interaction, session_id, and observation_id to '
            'renforge_select_choice to refuse a stale choice. screenshot=true attaches a PNG, scaled down when large '
            '(frame_hash is its SHA-256; frame describes the capture, and renforge_click_at accepts it as '
            'expected_frame_id). Fields that are empty or at their default are left out; renforge_list_ui_elements '
            'gives every control\'s full record; renforge_explain(id=...) adds the code behind a control. Text tags are removed from dialogue and readout. input_candidates '
            'are custom displayables that handle input themselves; their action is unknown. Without a running game '
            'the reply is ok=false with code NO_RUNNING_GAME, or GAME_STARTING while it starts.'
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root of the running live session.",
            "screenshot": "Attach the current PNG when true. The snapshot is still returned when false.",
        },
        parameter_schemas={"screenshot": {"type": "boolean"}},
    ),
    "renforge_control": ToolDefinition(
        description=(
            "Run a runtime control action (`advance`, `rollback`, `toggle_skip`, `toggle_auto`, `toggle_afm`, `game_menu`, "
            "`hide_windows`, `quick_save`, `quick_load`, `reload_script`, `restart_interaction`, `quit`). "
            "Use `quick_load` with care: it replaces live state. `quit` stops the active game session. "
            "`renforge_advance` is a narrower alternative for pure advance actions. Destructive actions require "
            "`authorize=true` when `RENFORGE_POLICY=enforce`."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root with running live session.",
            "action": "Control verb name to execute.",
            "interaction_id": "Optional interaction correlation id used for safety checks and logs.",
            "wait_for_effect": "Wait until bridge reports visible state effect before returning.",
            "effect_timeout": "Maximum seconds to wait when `wait_for_effect` is enabled.",
            "authorize": (
                "Explicitly authorize destructive actions when `RENFORGE_POLICY=enforce`; "
                "ignored for lower-risk actions."
            ),
        },
        parameter_schemas={"action": _enum(*_CONTROL_ACTIONS)},
    ),
    "renforge_send_input": ToolDefinition(
        description=(
            "Send exactly one input command path (text, key, or scroll object) into the live game. Keep calls scoped and "
            "single-purpose; for deterministic workflows prefer one action per invocation."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "text": "Text for the focused input. It replaces the input's current text (a prefilled name included).",
            "key": (
                "Readable named key such as `enter`, `esc`, an arrow, `pageup`, `pagedown`, `backspace`, `delete`, `home`, "
                "`end`, `space`, `tab`, or a function key."
            ),
            "scroll": (
                "Logical-coordinate object `{\"x\": number, \"y\": number, \"direction\": \"up\"|\"down\", "
                "\"amount\": integer?}`."
            ),
            "submit": "Press Enter after injected text; only valid with text input, not key or scroll.",
        },
        parameter_schemas={"scroll": _SCROLL_SCHEMA},
        input_schema={"oneOf": _SEND_INPUT_ONEOF},
        parameter_types={"scroll": ScrollInput | None},
    ),
    "renforge_saves": ToolDefinition(
        description=(
            "List, load, save, or import named slots in a single command family. `list` reads the running (usually isolated) "
            "session; `list_user` observes host slots in the host Ren'Py save folder and `game/saves` without a running game and never writes. "
            "`import` copies selected host slots into the isolated session savedir (never bind-mounts the user tree) and is "
            "refused unless the session was launched with `savedir=temporary`. `load` replaces live state and `save` can overwrite the chosen slot. "
            "Verify slot names before mutating gameplay progress. `load` requires `authorize=true` when `RENFORGE_POLICY=enforce`."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root of the live game (or of the project whose host saves should be listed or imported).",
            "action": "One of `list`, `list_user`, `import`, `load`, or `save`.",
            "slot": "Slot label used by save/load/import. Import also accepts `slots` or `pattern`.",
            "slots": "Optional list of host slot names to copy for `import` (at most 1000 names of at most 256 characters).",
            "extra_info": "Optional save metadata for save actions.",
            "regexp": "Optional regex filter for `list`, applied by Ren'Py's `renpy.list_slots` in the game.",
            "pattern": (
                "Optional glob for `list_user` or `import`, matched against the whole slot name: `*` any run of "
                "characters, `?` one character, `[ab]` one of a set (for example `1-*` or `auto-?`). At most 256 characters."
            ),
            "authorize": (
                "Explicitly authorize `load` when `RENFORGE_POLICY=enforce`; ignored for list, list_user, import, and save."
            ),
        },
        parameter_schemas={
            "action": _enum("save", "load", "list", "list_user", "import"),
            "slots": {"items": {"type": "string", "minLength": 1, "maxLength": 256}, "maxItems": 1000},
            "pattern": {"maxLength": 256},
        },
        input_schema={
            "oneOf": [
                {
                    "properties": {
                        "action": {"const": "save"},
                        "slot": {"type": "string", "minLength": 1},
                        "regexp": {"type": "null"},
                        "slots": {"type": "null"},
                        "pattern": {"type": "null"},
                    },
                    "required": ["action", "slot"],
                },
                {
                    "properties": {
                        "action": {"const": "load"},
                        "slot": {"type": "string", "minLength": 1},
                        "extra_info": {"type": "null"},
                        "regexp": {"type": "null"},
                        "slots": {"type": "null"},
                        "pattern": {"type": "null"},
                    },
                    "required": ["action", "slot"],
                },
                {
                    "properties": {
                        "action": {"const": "list"},
                        "slot": {"type": "null"},
                        "extra_info": {"type": "null"},
                        "slots": {"type": "null"},
                        "pattern": {"type": "null"},
                    },
                    "required": ["action"],
                },
                {
                    "properties": {
                        "action": {"const": "list_user"},
                        "slot": {"type": "null"},
                        "extra_info": {"type": "null"},
                        "slots": {"type": "null"},
                        "regexp": {"type": "null"},
                    },
                    "required": ["action"],
                },
                {
                    "properties": {
                        "action": {"const": "import"},
                        "extra_info": {"type": "null"},
                        "regexp": {"type": "null"},
                    },
                    "required": ["action"],
                },
            ]
        },
    ),
    "renforge_list_choices": ToolDefinition(
        description=(
            "List current engine menu entries across runtime layers, including entries clipped out of view. Use the returned "
            "indices with renforge_select_choice; they retain legacy textual-control ordering and need not be contiguous. "
            "Duplicate captions remain distinct; sensitivity is checked when selecting. Send the returned observation_id "
            "with an index so the selection is refused as stale if the menu changed since this listing."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={"project_path": "Project root of the running live session."},
    ),
    "renforge_select_choice": ToolDefinition(
        description=(
            "Select a menu choice by case-insensitive text or zero-based index. Text matching prefers an exact match, then "
            "a case-insensitive substring match; text that matches more than one choice is refused, so use the listed index. "
            "A menu entry runs its own action (one clipped out of view included); another control is clicked. A disabled "
            "or covered choice is refused. Passing interaction, session_id or observation_id from renforge_observe "
            "refuses with `stale` when the game has moved on, or `unstable` while the screen is still changing; a "
            "refusal then carries the current `observation`."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root of the running live session.",
            "text": "Visible text to match; preferred over index.",
            "index": "Zero-based choice index from list output when text is omitted.",
            "interaction": "Optional interaction generation from renforge_observe; rejects a stale selection.",
            "session_id": "Optional session identity from renforge_observe.",
            "observation_id": "Optional observation identity from renforge_observe.",
        },
        input_schema={
            "oneOf": [
                _oneof_present(
                    {"text": {"type": "string", "minLength": 1}},
                    extra={"index": {"anyOf": [{"type": "null"}, {"const": -1}]}},
                ),
                _oneof_present(
                    {"index": {"type": "integer", "minimum": 0}},
                    extra={"text": {"anyOf": [{"type": "null"}, {"const": ""}]}},
                ),
            ]
        },
    ),
    "renforge_list_ui_elements": ToolDefinition(
        description=(
            "List supported controls and engine menu actions with canonical IDs, operations, and logical bounds when available. "
            "Clipped menu actions are listed with `semantic=true` and no bounds; click_element and select_choice run their "
            "action, and hover refuses them with `UI element has no pointer target`. Use this first for semantic interaction planning; "
            "it is narrower than a full scene readout and aligned to click/hover workflows."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "screen": "Optional active screen filter.",
            "text": "Optional text filter to narrow focusable candidates.",
            "element_type": "Optional element type/class filter (for example button, label).",
        },
    ),
    "renforge_click_element": ToolDefinition(
        description=(
            "Click a semantic UI element by text/id/screen (preferred); ids from renforge_list_ui_elements and "
            "renforge_observe both work. A menu entry or other semantic control runs its action (`via=action`) once the "
            "screen is settled, else the refusal `unstable` carries the current `observation`. Any other control is "
            "clicked through the pointer, which falls back safely through fresh frame guards and returns focus hints when "
            "another element captures the hit test (`received_by`; null with `unlisted_receiver=true` when the engine hit "
            "a widget the control list does not hold). A control listed as covered or not clickable is refused with "
            "`UI element has no eligible click`, and one with neither an action nor a point with `UI element has no "
            "pointer target`. Use `renforge_click_at` only as coordinate fallback."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "text": "Preferred visible text matcher for the target control.",
            "element_id": "Exact control id override when text is unstable.",
            "screen": "Optional screen name filter to scope semantic lookup.",
            "exact": "Enable strict text matching.",
            "expected_frame_id": "Optional frame id from a recent scene/listing call; when supplied it rejects a stale frame.",
            "interaction_id": "Optional interaction correlation id for logs/troubleshooting.",
            "wait_for_effect": "Wait for a visual effect/state update before returning.",
            "effect_timeout": "How long to wait when `wait_for_effect` is true.",
        },
    ),
    "renforge_hover_element": ToolDefinition(
        description=(
            "Move cursor over a semantic control by text/id/screen. Prefer this before click when checking hover states "
            "or tooltips. Refused with `UI element has no eligible click` when other controls take every point of it "
            "(`UI element has no pointer target` for a menu entry or other control whose action runs without the pointer)."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "text": "Text matcher for the control to hover.",
            "element_id": "Element id matcher for precise targeting.",
            "screen": "Screen filter for ambiguous UI states.",
            "exact": "Require exact text match.",
            "expected_frame_id": "Frame id expected from recent scene/listing calls.",
        },
    ),
    "renforge_get_ui_element_bounds": ToolDefinition(
        description=(
            "Resolve semantic element bounds without clicking. Use this after list output to verify target geometry before "
            "any pointer action."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "text": "Text matcher for the element.",
            "element_id": "Element id matcher for a precise target.",
            "screen": "Optional screen filter for targeted lookup.",
            "exact": "Require exact text matching.",
            "expected_frame_id": "Optional frame guard token for freshness.",
        },
    ),
    "renforge_editor": ToolDefinition(
        description=(
            "Drive the in-game Live Editor with public actions `status`, `select`, and `save`. "
            "`select` uses the overlay hit path in `logical` or `screenshot` coordinates. "
            "`save` is the overlay Save (reload + attest), not a silent source write. "
            "`save` with `dry_run=true` returns a unified source diff and applies nothing: it skips "
            "shadow validation, publish, reload, and attestation, and creates no transaction. "
            "Never call private `editor_task0_*` handlers."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with an active live session and Live Editor.",
            "action": "One of `status`, `select`, or `save`.",
            "x": "Required for `select`. Optional destination for `save` when applying a move.",
            "y": "Required for `select`. Optional destination for `save` when applying a move.",
            "coordinate_space": "`logical` (default) or `screenshot` coordinates.",
            "expected_frame_id": "Optional frame id from a recent screenshot or listing; rejects a stale frame.",
            "dry_run": (
                "`save` only. Preview the source diff without writing, linting, reloading, "
                "or creating a transaction. Cannot be combined with x/y."
            ),
        },
        parameter_schemas={
            "action": _enum("status", "select", "save"),
            "coordinate_space": _enum("logical", "screenshot"),
            "dry_run": {"type": "boolean"},
        },
        input_schema={
            "oneOf": [
                {
                    "properties": {"action": {"const": "status"}},
                    "required": ["action"],
                },
                {
                    "properties": {
                        "action": {"const": "select"},
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                    },
                    "required": ["action", "x", "y"],
                },
                {
                    "properties": {
                        "action": {"const": "save"},
                        "dry_run": {"type": "boolean"},
                    },
                    "required": ["action"],
                },
            ]
        },
    ),
    "renforge_click_at": ToolDefinition(
        description=(
            "Click a coordinate in screenshot or logical space. Use semantic click first (`renforge_click_element`) and fall back "
            "when text/id selectors are unavailable. Combine with coordinate space and frame/state guards."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "x": "Horizontal coordinate in selected coordinate space.",
            "y": "Vertical coordinate in selected coordinate space.",
            "expected_frame_id": (
                "Source frame id, or the complete `frame` descriptor of a renforge_observe snapshot. A descriptor "
                "maps the delivered screenshot's pixels and guards the session, frame and dimensions."
            ),
            "expected_state": "Optional expected runtime state dictionary before click.",
            "coordinate_space": "`logical` (default) or `screenshot` coordinates.",
        },
        parameter_schemas={"coordinate_space": _enum("logical", "screenshot")},
    ),
    "renforge_get_displayable_bounds": ToolDefinition(
        description=(
            "Read placement bounds for a rendered displayable tag by tag name. Use this to diagnose layout changes "
            "or anchor calculations before moving elements."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "tag": "Displayable tag name to resolve.",
            "layer": "Optional Ren'Py layer override.",
        },
    ),
    "renforge_position_element": ToolDefinition(
        description=(
            "Reposition a shown image tag live and return new logical bounds. This mutates runtime placement only; after "
            "converging with scene/measure tools, write the final values into the `.rpy` source."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "tag": "Displayable tag to reposition.",
            "xpos": "X position: an integer is absolute logical pixels; a float is a screen fraction (for example 0.5).",
            "ypos": "Y position: an integer is absolute logical pixels; a float is a screen fraction (for example 0.5).",
            "xanchor": "Anchor point for x placement (0..1).",
            "yanchor": "Anchor point for y placement (0..1).",
            "xalign": "Alternative x alignment offset.",
            "yalign": "Alternative y alignment offset.",
            "xoffset": "Relative x offset in pixels.",
            "yoffset": "Relative y offset in pixels.",
            "zoom": "Scale factor for the displayable.",
            "rotate": "Rotation in degrees.",
            "layer": "Optional Ren'Py layer override.",
        },
    ),
    "renforge_diff_screenshots": ToolDefinition(
        description=(
            "Diff two PNG frames and return whether pixels changed plus the minimal changed rectangle. Use for regression checks "
            "between pre/post actions."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root used for path resolution of before/after images.",
            "before_path": "Path to baseline PNG file.",
            "after_path": "Path to comparison PNG; omit to compare against current live frame.",
            "threshold": "Pixel-difference threshold; higher values reduce sensitivity.",
        },
        parameter_schemas={"threshold": _limits(0, 255)},
    ),
    "renforge_eval": ToolDefinition(
        description=(
            "Evaluate an arbitrary Python expression in the running store namespace. This may call project functions and "
            "mutate runtime state or access the filesystem, start processes, and use the network with the game process's "
            "permissions. Prefer `renforge_get_var` for plain reads and use this only for controlled diagnostics. Pass "
            "`authorize=true` when `RENFORGE_POLICY=enforce`, unless this operation is allowlisted."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "expr": "Python expression to evaluate in the store namespace.",
            "authorize": (
                "Explicitly authorize this open-world expression when `RENFORGE_POLICY=enforce`."
            ),
        },
    ),
    "renforge_set_var": ToolDefinition(
        description=(
            "Write a game variable directly in the live store namespace. This mutates state immediately and should be used "
            "after validating the current state snapshot."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "name": (
                "Store variable to set: a Python identifier that is not a keyword. A dotted name such as `a.b` "
                "is refused."
            ),
            "value": "Value to write to the variable (JSON-compatible serializable object).",
        },
        parameter_schemas={"name": _VARIABLE_NAME_SCHEMA},
    ),
    "renforge_get_var": ToolDefinition(
        description=(
            "Read one named variable from the live store. JSON-safe values are returned as-is; other objects are replaced "
            "by a type label without calling conversion hooks such as `__repr__`. Resolving the name can still run a store "
            "property getter. Prefer this over `renforge_eval` when you only need a named lookup."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={"project_path": "Project root with active live session.", "name": "Variable name to read."},
    ),
    "renforge_poll_events": ToolDefinition(
        description=(
            "Read queued runtime events since a stream index. Use this for deterministic event-driven debugging instead "
            "of polling live UI repeatedly."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "since": "Exclusive cursor position for pagination of event history.",
        },
    ),
    "renforge_get_errors": ToolDefinition(
        description=(
            "Read recent runtime and bridge errors. Run this after risky actions or after a stop to confirm the game did not "
            "crash with hidden diagnostics."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root; this can still read bounded crash files after the runtime stops.",
            "since": "Exclusive cursor for paginating older logs/diagnostics.",
        },
        parameter_schemas={"since": {"minimum": 0}},
    ),
    "renforge_wait_until": ToolDefinition(
        description=(
            "Wait for one stable condition (`label`, `screen`, or `expr`). Prefer `label` or `screen` when possible; "
            "`expr` is arbitrary Python evaluated repeatedly in the store namespace and may mutate game state, access the "
            "filesystem, start processes, or use the network with the game process's permissions. Keep timeout bounded."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "label": "Target label to wait for; provide either label, screen, or expression.",
            "screen": "Target screen name to wait for.",
            "expr": "Expression condition to evaluate and await success. Evaluated repeatedly during waiting.",
            "timeout": "Maximum wait time, a finite value between 0 and 120 seconds.",
            "interval": "Polling interval in seconds.",
            "state_profile": "Returned state shape: `minimal`, `interaction`, `debug`, or `full`.",
            "include": "Optional fields to include in compact state output.",
            "max_depth": "Maximum object nesting depth in compact state, from 0 through 20.",
            "max_items": "Maximum list/map items in compact state, from 1 through 10000.",
            "max_output_bytes": "Payload cap for the result, from 64 through 2000000 bytes.",
        },
        parameter_schemas={
            "timeout": _limits(0, 120),
            "interval": {"minimum": 0},
            "state_profile": _enum(*_STATE_PROFILES),
            "max_depth": _limits(0, 20),
            "max_items": _limits(1, 10_000),
            "max_output_bytes": _limits(64, 2_000_000),
        },
        input_schema={"oneOf": _WAIT_UNTIL_ONEOF},
    ),
    "renforge_hit_test": ToolDefinition(
        description=(
            "Inspect which interactive nodes sit under a coordinate. Use this when click targets look stale or overlays may absorb "
            "events, and prefer semantic selectors once ambiguity is resolved. `topmost` is null with "
            "`unlisted_receiver=true` when the engine hit a widget the control list does not hold."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "x": "X coordinate for hit testing.",
            "y": "Y coordinate for hit testing.",
            "coordinate_space": "Coordinate system for the test point (`logical` or `screenshot`).",
        },
        parameter_schemas={"coordinate_space": _enum("logical", "screenshot")},
    ),
    "renforge_scene_tree": ToolDefinition(
        description=(
            "Inspect a bounded scene inventory with completed-frame logical geometry where established. Beyond "
            "renforge_list_ui_elements it includes non-focusable nodes and uncertain custom input. Use this when "
            "semantic selectors are ambiguous. `save_as` or "
            "`diff_against` may create `.renforge/scenes/`; `save_as` writes and overwrites the named JSON snapshot. Omit both "
            "options for read-only inspection. With `include=[\"overflow\"]` only `text`, `button`, and `input` nodes get an "
            "overflow verdict: the effective ceiling is the tighter of the widget's absolute `xmaximum`/`ymaximum` "
            "(minus integer padding and margins) and the child text's own absolute maximum; the unwrapped width and "
            "the wrapped height are compared with that inner box. `overflow` is true only when the wrapped height "
            "exceeds the inner height (actual vertical clipping); horizontal wrapping is reported in "
            "`overflow_axes.x` and `wrapped.x`, not as overflow. `overflow_px` is the vertical clip amount. A y verdict "
            "requires an absolute x maximum to know the wrap width; a y-only request is unavailable. An x-only result "
            "is `complete: false` with `unmeasured_axes: [\"y\"]` and null `overflow`/`overflow_px`. Relative maximums "
            "are recorded but not compared, and vertical text is not measured. When no absolute maximum is declared "
            "the verdict is `available: false` with a reason."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "detail": "Detail granularity (`semantic`, `layout`, or `raw`) for scene nodes.",
            "layers": "Optional layer filters.",
            "types": "Optional node type filters.",
            "screen": "Optional active screen filter.",
            "ids": "Optional element id filters.",
            "include": "Optional expensive node properties: `color`, `style`, and `overflow`.",
            "format": "Return format (`json` or `wireframe`).",
            "save_as": "Optional snapshot name saved under `.renforge/scenes/<name>.json`; reusing a name overwrites it.",
            "diff_against": "Optional snapshot name for diff context; compare against existing `.renforge/scenes/<name>.json` entry.",
            "max_output_depth": "Maximum traversal depth before truncation, from 0 through 20.",
            "max_items": "Maximum total nodes, from 1 through 10000.",
            "max_output_bytes": "Payload cap, from 64 through 2000000 bytes.",
        },
        parameter_schemas={
            "detail": _enum("semantic", "layout", "raw"),
            "include": {"items": _enum("color", "style", "overflow")},
            "format": _enum("json", "wireframe"),
            "save_as": {"pattern": r"^$|^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"},
            "diff_against": {"pattern": r"^$|^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"},
            "max_output_depth": _limits(0, 20),
            "max_items": _limits(1, 10_000),
            "max_output_bytes": _limits(64, 2_000_000),
        },
    ),
    "renforge_measure": ToolDefinition(
        description=(
            "Measure geometry between scene nodes without visual inspection. `contrast` samples the live frame and reports a "
            "WCAG ratio. Use this to detect layout drift after positional edits."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "action": "One of `align`, `gap`, `distribute`, `center`, `overlap`, `fit`, or `contrast`.",
            "targets": (
                "Scene node `id` strings or literal bounds objects `{\"x\": number, \"y\": number, \"width\": number, "
                "\"height\": number}`."
            ),
            "within": "Optional scene node id or literal `{x,y,width,height}` bounds used as the containing region.",
            "tolerance": "Optional tolerance; adds a pass verdict (for contrast, the minimum WCAG ratio).",
        },
        parameter_schemas={
            "action": _enum("align", "gap", "distribute", "center", "overlap", "fit", "contrast")
        },
    ),
    "renforge_run_scenario": ToolDefinition(
        description=(
            "Run a scripted scenario pipeline of multiple interaction steps in one call and return grouped diagnostics. "
            "`eval`, `assert`, and expression-based `wait` steps execute arbitrary Python that may mutate state, access the "
            "filesystem, start processes, or use the network. Validate expectations and review capture output on failure. "
            "Destructive or open-world steps require `authorize=true` when `RENFORGE_POLICY=enforce`."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root of the live session.",
            "steps": (
                "Ordered action objects. Supported actions: `set`, `eval`, `click`, `click_at`, `advance`, `scroll`, `wait`, "
                "`assert`, `select_choice`, `capture`, `save`, `load`, `control`, and `send_input`. A `set` step maps "
                "store variable names (Python identifiers that are not keywords) to values and writes nothing if any "
                "name is refused."
            ),
            "name": "Scenario name used for logs and output grouping.",
            "timeout": "Total finite wall-time budget from 0 through 600 seconds.",
            "stop_on_failure": "Abort remaining steps when one step fails.",
            "state_profile": "Compact state profile used for captures: `minimal`, `interaction`, `debug`, or `full`.",
            "capture_on_failure": "Capture diagnostics (including image) when step evaluation fails.",
            "authorize": (
                "Explicitly authorize a destructive or open-world step when `RENFORGE_POLICY=enforce`."
            ),
        },
        parameter_schemas={
            "steps": {
                "items": {
                    "oneOf": [
                        _scenario_step_schema(action) for action in _SCENARIO_ACTIONS
                    ]
                }
            },
            "timeout": _limits(0, 600),
            "state_profile": _enum(*_STATE_PROFILES),
        },
    ),
    "renforge_autopilot": ToolDefinition(
        description=(
            "Auto-play branches by stopping any current manual session and launching a fresh session for every replay. It writes "
            "incremental progress to `.renforge/autopilot.json` and may download/cache the required SDK. Best for broad checks; "
            "not deterministic and potentially expensive."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root for the live session.",
            "max_runs": "Maximum scenario runs before stopping.",
            "max_steps": "Maximum steps per run.",
        },
    ),
    "renforge_assets": ToolDefinition(
        description=(
            "Run static asset validation and return missing/orphaned image or audio references. Useful before build and before "
            "submitting translation/build changes."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={"project_path": "Project root to inspect."},
    ),
    "renforge_languages": ToolDefinition(
        description=(
            "List translation languages currently present under `game/tl/`. Use this before generating or exporting localized files."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={"project_path": "Project root for translation inventory."},
    ),
    "renforge_translation_stats": ToolDefinition(
        description=(
            "Compute missing/covered translation stats for a language before generation. Run this first, then gate calls to "
            "translation generation. This may download and cache the required SDK before analysis."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root to analyze.",
            "language": "Language code or name under `game/tl/`.",
        },
    ),
    "renforge_generate_translations": ToolDefinition(
        description=(
            "Generate or update translation files under `game/tl/<language>/`. This may download and cache the SDK before "
            "writing output. It writes files, so treat it as destructive when run against production trees and prefer checking "
            "stats first."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root to write translation files for.",
            "language": "Language code/name to generate.",
        },
    ),
    "renforge_export_dialogue": ToolDefinition(
        description=(
            "Export dialogue for translators or external tooling. This may download and cache the SDK, then writes "
            "and overwrites `dialogue.txt` at the project root."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root whose dialogue should be exported.",
            "language": "Optional language variant to export.",
        },
    ),
    "renforge_web_build": ToolDefinition(
        description=(
            "Run the Ren'Py web build pipeline and write browser assets. It may download/cache the Ren'Py SDK, but requires the "
            "separately installed Web DLC and does not download external toolchains or the Web DLC. Destination controls output."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root for build output.",
            "destination": "Optional output directory override.",
        },
    ),
    "renforge_distribute": ToolDefinition(
        description=(
            "Build desktop distribution packages and write them to destination. This executes packaging toolchains and may "
            "download and cache the SDK; it can be slow or destructive when output paths are reused."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=True,
        ),
        parameters={
            "project_path": "Project root to package.",
            "package": "Package target (for example `pc`, `mac`, `linux`).",
            "destination": "Optional output directory override.",
        },
    ),
    "renforge_search_docs": ToolDefinition(
        description=(
            "Search local Ren'Py documentation snippets by keyword before opening results. Use this to identify canonical topic IDs "
            "before `renforge_get_doc`. This may download and cache the SDK when docs are not already available."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=True,
        ),
        parameters={"query": "Search query for Ren'Py documentation corpus."},
    ),
    "renforge_get_doc": ToolDefinition(
        description=(
            "Read a single Ren'Py documentation topic. For discovery, run `renforge_search_docs` and `renforge_list_docs` first "
            "to avoid guessing IDs. This may download and cache the SDK before resolving doc content."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=True,
        ),
        parameters={"topic": "Topic identifier or slug in the doc catalog."},
    ),
    "renforge_list_docs": ToolDefinition(
        description=(
            "List available Ren'Py documentation topics. Use this as the discovery step before any topic-specific docs read. "
            "This may download and cache the SDK if docs are not already available."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=True,
        ),
        parameters={},
    ),
    "renforge_screenshot": ToolDefinition(
        description=(
            "Capture the current live frame and return an in-memory image response (no persistent file write). Use this to inspect "
            "UI state before clicks or scenario actions."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "width": "Target capture width. Set one axis and keep aspect ratio via runtime logic.",
            "height": "Target capture height. Set one axis and keep aspect ratio via runtime logic.",
            "crop_x": "Crop origin x in logical coordinates.",
            "crop_y": "Crop origin y in logical coordinates.",
            "crop_width": "Crop width; 0 disables cropping in X.",
            "crop_height": "Crop height; 0 disables cropping in Y.",
            "scale": "Scale factor applied after crop/resize.",
            "grid": "Guide overlay grid spacing in pixels.",
            "crosshair_x": "Crosshair x coordinate; both x/y must be set together.",
            "crosshair_y": "Crosshair y coordinate; both x/y must be set together.",
            "rulers": "Draw rulers along frame edges for measurement.",
        },
        parameter_schemas=_SCREENSHOT_PARAMETER_SCHEMAS,
    ),
    "renforge_capture_screenshot": ToolDefinition(
        description=(
            "Persist the current frame under `.renforge/captures/` and return the output path plus hash. This writes disk and may "
            "overwrite an existing name."
        ),
        annotations=_ann(
            readOnlyHint=False,
            idempotentHint=False,
            destructiveHint=True,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "name": "Capture base filename (letters, digits, dot, dash, underscore).",
            "width": "Target capture width.",
            "height": "Target capture height.",
            "crop_x": "Crop origin x in logical coordinates.",
            "crop_y": "Crop origin y in logical coordinates.",
            "crop_width": "Crop width; 0 disables cropping in X.",
            "crop_height": "Crop height; 0 disables cropping in Y.",
            "scale": "Scale factor applied after crop/resize.",
            "grid": "Guide overlay grid spacing in pixels.",
            "crosshair_x": "Crosshair x coordinate; both x/y must be set together.",
            "crosshair_y": "Crosshair y coordinate; both x/y must be set together.",
            "rulers": "Draw rulers along frame edges for measurement.",
        },
        parameter_schemas={
            "name": {
                "pattern": _CAPTURE_NAME_SCHEMA["pattern"],
                "not": _CAPTURE_NAME_SCHEMA["not"],
            },
            **_SCREENSHOT_PARAMETER_SCHEMAS,
        },
    ),
    "renforge_estimate_translation": ToolDefinition(
        description=(
            "Estimate geometric translation between two images for visual text alignment workflows. This is file-only and read-only."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "before_path": "Path to baseline image.",
            "after_path": "Path to comparison image.",
            "region_x": "Optional crop region X origin.",
            "region_y": "Optional crop region Y origin.",
            "region_width": "Optional crop region width.",
            "region_height": "Optional crop region height.",
            "threshold": "Similarity threshold for matching pixels.",
            "max_shift": "Maximum per-axis shift considered during matching.",
        },
        parameter_schemas={
            "region_x": {"minimum": 0},
            "region_y": {"minimum": 0},
            "region_width": {"minimum": 0},
            "region_height": {"minimum": 0},
            "threshold": _limits(0, 255),
            "max_shift": _limits(0, 256),
        },
    ),
    "renforge_find_image_on_screen": ToolDefinition(
        description=(
            "Find a template image on the current frame and return matches with bounds in screenshot coordinates. Use this to "
            "close the control loop after screenshot capture and click fallback."
        ),
        annotations=_ann(
            readOnlyHint=True,
            idempotentHint=True,
            destructiveHint=False,
            openWorldHint=False,
        ),
        parameters={
            "project_path": "Project root with active live session.",
            "template_path": "Template image path relative to project or absolute.",
            "threshold": "Match confidence threshold.",
            "max_matches": "Maximum number of matches to return.",
            "region_x": "Optional region x origin to limit search area.",
            "region_y": "Optional region y origin to limit search area.",
            "region_width": "Optional region width; set width/height together.",
            "region_height": "Optional region height; set width/height together.",
        },
        parameter_schemas={
            "threshold": _limits(0.0, 1.0),
            "max_matches": _limits(1, 100),
            "region_x": {"minimum": 0},
            "region_y": {"minimum": 0},
            "region_width": {"minimum": 0},
            "region_height": {"minimum": 0},
        },
    ),
}
