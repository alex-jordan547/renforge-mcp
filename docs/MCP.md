# RenForge MCP

RenForge is a [Model Context Protocol](https://modelcontextprotocol.io/) server
for Ren'Py projects. An agent can inspect a project, start a game, observe a
frame, click a control, and verify runtime state without guessing the project's
structure or screen coordinates.

## Installation

The MCP server uses `stdio` and starts with:

```bash
uvx renforge@latest serve
```

The `@latest` suffix makes `uvx` fetch the newest published release on each
start instead of reusing a cached older build, so new tools appear without a
manual `uv cache clean`. Use `uvx renforge serve` to pin the cached build.

For a persistent install:

```bash
# Full — MCP + CLI + web dashboard
pipx install "renforge[ui]"

# Slim — MCP server + CLI only (no dashboard deps)
pipx install renforge
```

Then run `renforge serve` (or `renforge ui` with the full install).
`[ui]` is optional: skip it when the stdio MCP server / CLI is all you need.

To develop RenForge:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[ui,test]"
renforge serve
```

The dashboard is a separate process:

```bash
renforge ui --project /path/to/game
```

When the dashboard is running, a `renforge_launch` request from an MCP client
is delegated to it. This is particularly useful with WSLg or when the MCP
client does not have direct access to a graphical display.

## Client configuration

The command is the same for every client. Example JSON configuration:

```json
{
  "mcpServers": {
    "renforge": {
      "command": "uvx",
      "args": ["renforge@latest", "serve"]
    }
  }
}
```

High-risk live tools are classified at invocation time. The default is
`RENFORGE_POLICY=off` (record only). To enforce denials, set
`RENFORGE_POLICY=enforce` in the MCP server environment and pass
`authorize=true` on destructive or open-world calls, or see
[POLICY.md](POLICY.md).

For Codex CLI:

```bash
codex mcp add renforge -- uvx renforge@latest serve
```

Or add this to `~/.codex/config.toml`:

```toml
[mcp_servers.renforge]
command = "uvx"
args = ["renforge@latest", "serve"]
```

For Claude Code:

```bash
claude mcp add renforge -- uvx renforge@latest serve
```

For VS Code (GitHub Copilot), in `.vscode/mcp.json` inside your workspace:

```json
{
  "servers": {
    "renforge": {
      "command": "uvx",
      "args": ["renforge@latest", "serve"]
    }
  }
}
```

For Zed, in `settings.json`:

```json
{
  "context_servers": {
    "renforge": {
      "source": "custom",
      "command": "uvx",
      "args": ["renforge@latest", "serve"]
    }
  }
}
```

> **Windows / GUI clients:** Desktop apps (Claude Desktop, Cursor, etc.) may not
> inherit your shell `PATH`. If `uvx` is not found, set `command` to the
> absolute path of `uvx` (for example `C:\Users\you\.local\bin\uvx.exe`).

> Don't have `uv`? Run `pipx install renforge`, then replace `uvx renforge@latest`
> with `renforge` in your config (and `pipx upgrade renforge` to update).

Every project-related tool takes `project_path`. Call `renforge_info` first
when possible: it returns `active_project` with a `project_source` explaining
how it was resolved — the dashboard selection, the `serve --project` default,
or a Ren'Py project auto-detected from the current directory. A null
`active_project` only means auto-discovery found nothing: every tool still
accepts `project_path` directly (no dashboard required), so ask the user for
the game's path and continue.

`renforge_info` / `renforge_context` also advertise a structured `live_editor`
capability: the Live Editor is **enabled by default** on `renforge_launch`,
with a short public-tool `agent_workflow` and a pointer to
[docs/LIVE_EDITOR.md](LIVE_EDITOR.md). Use only public MCP tools with the
editor — never private test-only `editor_task0_*` handlers.

## Runtime compatibility

On Ren'Py 8.0-8.2 the character callbacks do not carry the line, so the
bridge reports it as the say statement wrote it: `[...]` interpolations are
left unsubstituted (`"Hello, [name]."`), since substituting them again would
run the game's expressions a second time. For `extend` it reports the
previous line, the interjection and the extension. If a Python call to
`renpy.say` leaves the raw line empty, the bridge omits `dialogue` until it
knows the current line. 8.3 and later report the displayed line.

## Save isolation

Isolation is **opt-in**. Pass `savedir="temporary"` to a launch, or set
`RENFORGE_ISOLATION=temporary` for every launch of a server, and the game does
not read or write the user's normal Ren'Py saves, preferences, or
`$HOME/.renpy`. Without either, launches use the game's normal locations, as
before. The ready payload from
`renforge_launch` / `renforge_launch_status` includes `session_id` and an
`isolation` object (`savedir_mode`, `home_mode`, `persistent_mode`,
`preferences_mode`, resolved paths, and `exposes_user_saves`). A reused game
that another process started has no `session_id`; its `isolation` holds what
its bridge reports (`savedir`, `home`, `save_locations`, `exposes_user_saves`),
and it counts as isolated only when HOME and every save location are inside a
RenForge session root. Copy selected host slots into the isolated session;
never bind-mount the user tree.

There is no MCP-protocol isolation flag and no Roots-based save exposure.
Isolation is tool arguments and the `RENFORGE_ISOLATION` server default.

All bridge launch paths, including the low-level Python launcher, resolve
isolation the same way. One disposable session root owns saves, multipersistent data,
HOME, XDG directories, and temporary files. A `python early` adapter installs a
single Ren'Py save location before persistent/preferences load and keeps it on
subsequent storage initialization and script reload. It excludes the original
`game/saves` and `config.extra_savedirs`; `--savedir` alone does not exclude them.
The adapter uses Ren'Py's file storage and scan lifecycle and is tested against
the supported 8.5.3 SDK. SDK upgrades must pass that real-engine contract.

Persistent data and preferences are isolated through storage selection, not
through deletion or a late reset. Their `auto` modes follow the save directory:
a fresh temporary directory starts empty, while `existing` and explicit paths
retain their state. Requesting `empty` with a reused save directory is rejected
before files are touched. The former marker-only `copy` and `fixture` persistent
modes are removed; import selected save slots explicitly instead.

One-shot SDK commands (dashboard lint, `renforge_validate` shadow lint,
compile dumps for graph inspection, and the translation and dialogue tools)
always run this way, whatever the launch defaults: Ren'Py writes a game's
persistent data whenever it starts, `lint` included, so each run gets a
disposable HOME, a single disposable save location (reapplied before persistent
data loads, so a game whose `python early` sets `config.savedir` still reads
none of the player's), and a disposable `RENPY_MULTIPERSISTENT`, all removed
when the command ends. The save adapter, like the dump adapter, ships as a `.rpe` zip, the
extension form every Ren'Py 8 loads (`.rpe.py` loads only from 8.3).

This is game-state isolation for ordinary Ren'Py operations. It adds no OS
sandbox, namespace, mount, network restriction, or arbitrary-Python containment.
Project source, bytecode, caches, and logs still use the project directory.

### Recipe 1 — isolated session

```text
renforge_launch(project_path=project, savedir="temporary")
  -> session_id, isolation.exposes_user_saves=false
renforge_saves(project_path=project, action="list")
  -> slots in the disposable session savedir only
```

### Recipe 2 — copy one or more user saves into the session

```text
renforge_saves(project_path=project, action="list_user")
  -> host slots under ~/.renpy/<config.save_directory> and game/saves
renforge_launch(project_path=project, savedir="temporary")
renforge_saves(project_path=project, action="import", slots=["1-1", "branch-a"])
  (or pattern="1-*" to take every slot whose name matches the glob)
  -> copies those slot files into the isolated savedir
renforge_saves(project_path=project, action="load", slot="1-1", authorize=true)
```

`list_user` is observational: it writes nothing (not even `.renforge`),
needs no running game, and lists nothing from a save folder swapped for a
link. `import` is mutating, copies files (`.save` and `.save.json`), and is
refused unless the session was launched with `savedir=temporary`.
`list_user` filters only by `pattern`, a glob matched against the whole slot
name (`1-*`, `auto-?`);
`import` selects slots by name (`slot`, `slots`), by `pattern`, or both.
`authorize=true` is needed only for `load`, and only when
`RENFORGE_POLICY=enforce`.

Import failures carry a code: `NO_ISOLATED_SESSION` (no running session, or it
stopped), `SAVE_IMPORT_NOT_ISOLATED` (the session was not launched with
`savedir=temporary`), `SAVE_IMPORT_INVALID` (malformed or oversized `slot`,
`slots` or `pattern`), `NO_MATCHING_SAVE_SLOTS` (nothing was imported; see
`missing` and `refused`), `SAVE_IMPORT_FAILED` (the savedir was unusable, for
example swapped for a link, or a copy failed part-way), and
`PROJECT_PATH_UNAVAILABLE`. When a dashboard owns the session the import runs
there, and its answer, code included, is relayed unchanged; only a dashboard
that cannot be reached gives `DASHBOARD_REQUEST_FAILED`.

### Recipe 3 — run against the user's save tree (the default)

```text
renforge_launch(project_path=project)
```

Without `savedir="temporary"` the game reads and writes the user's normal saves,
as launches always have. The same isolation knobs exist on `renforge_jump` and
`renforge_new_game`.

## Recommended workflow

```text
renforge_info
  -> active_project, live_editor (enabled_by_default, launch_tool, guide)
renforge_launch(project_path)
  -> ready, or starting after at most 20 seconds
  -> Live Editor injected by default (floating RF control in the game window)
renforge_launch_status(project_path)  # while starting
  -> starting, ready, failed, or idle
renforge_screenshot(project_path)          # observe the frame (and editor chrome)
renforge_scene_tree(project_path)          # structured layout in logical coords
renforge_game_state_compact(project_path)  # once ready
  -> current label and bounded state
renforge_game_state(project_path, include=["metrics", "audio"])
  -> optional render/cache/window metrics and per-channel audio state
renforge_inspect_screen(project_path, name="say")
  -> active layer, JSON-safe scope, and passed screen arguments
renforge_list_ui_elements(project_path)
  -> visible controls and frame_id
renforge_editor(project_path, action="status")
  -> selected_widget_id, lock_reason, capabilities, frame_id,
     selected_source_position, preview_position
renforge_editor(project_path, action="select", x=..., y=..., expected_frame_id=frame_id)
  -> overlay hit path (not a game click)
renforge_editor(project_path, action="save", dry_run=True)
  -> unified source diff; no transaction, lint, publish, or reload
renforge_editor(project_path, action="save")
  -> overlay Save: reload + attest, or the lock code
renforge_hover_element(..., expected_frame_id=frame_id)
  -> move over a control without clicking
renforge_click_element(..., expected_frame_id=frame_id)
  -> safe interaction (or renforge_click_at with coordinate_space + frame_id)
renforge_stop(project_path)
  -> clean session teardown
```

Live Editor human and agent detail (editable vs locked, Save vs preview,
source safety): **[LIVE_EDITOR.md](LIVE_EDITOR.md)**.

`renforge_launch(language="schinese")` sets `RENPY_LANGUAGE` for a fresh game
process. Ren'Py's `change_language` writes `preferences.language`, so the
override changes the stored preference used by later launches rather than one
session. For verification, isolate state with `savedir="temporary"` (plus
`persistent="empty"`, which requires an isolated savedir) or restore the
original language afterward. It cannot change an already-running session, and
only `renforge_launch` accepts a language: a later jump/new-game/Warp relaunch
starts without it and returns to the stored preference. Launch results echo
`requested_language`, plus `active_language` read from the bridge when the
session is ready. `language_applied` is `true` only when the bridge reports the
requested language active, `false` when the launch did not apply it, and `null`
when the bridge did not report a language. A reused session that cannot switch
reports `false` with a message, unless the language was already active. A
successful launch with `language` and no isolated `savedir` adds a `warning`,
because the stored preference changed.

After editing a running project's `.rpy` file, hot-reload it and inspect the
result without restarting the game process:

```text
edit game/script.rpy
renforge_control(project_path, action="reload_script")
renforge_screenshot(project_path)
```

For image-driven interaction:

```text
renforge_find_image_on_screen(project_path, template_path)
  -> matches[], coordinate_space="screenshot", frame_id
match = matches[0]
renforge_click_at(
  project_path,
  x=match.center.x,
  y=match.center.y,
  coordinate_space="screenshot",
  expected_frame_id=frame_id,
)
```

`frame_id` protects against clicking a stale frame. If the game changes between
observation and click, RenForge returns a guard error and the agent must inspect
the current frame before trying again.

`renforge_list_ui_elements` returns Ren'Py logical coordinates. Bounds returned
by `renforge_find_image_on_screen` use the captured PNG's coordinates, so pass
its `coordinate_space: "screenshot"` to `renforge_click_at`. RenForge converts
them to logical coordinates, including when WSLg scales the capture.

## GOD-mode edit and branch check

Use real labels and visible choice text from the project in this compact
launch-to-diagnostics loop:

```text
project = "/path/to/game"
renforge_launch(project_path=project)
edit game/script.rpy
renforge_control(project_path=project, action="reload_script")
renforge_wait_until(project_path=project, label="edited_label", timeout=30.0)
renforge_screenshot(project_path=project)
renforge_saves(
    project_path=project,
    action="save",
    slot="branch-a",
    extra_info="after hot reload",
)
renforge_list_choices(project_path=project)
renforge_select_choice(project_path=project, text="Branch B")
renforge_wait_until(project_path=project, label="branch_b", timeout=30.0)
renforge_get_errors(project_path=project)
```

`renforge_screenshot` returns the current frame as an image. Use
`renforge_capture_screenshot(name="idle")` when a PNG path is needed for a
later diff or translation estimate. The save call creates a named checkpoint
before selecting Branch B; use
`renforge_saves(project_path=project, action="load", slot="branch-a")` to return
to it. A successful load reply includes `restored_label` so the agent can
attribute the restored state before polling again. On Ren'Py 8.0 and 8.1 a
load restarts the engine into the save, so the reply carries
`restarting: true` and a null `restored_label`; read the label once the game
answers again. `renforge_wait_until`
accepts exactly one of `label`, `screen`, or `expr`, and `timeout` is capped at
120 seconds.

## Pixel-perfect placement

Positioning a sprite, CG, or overlay to the exact pixel is otherwise a blind
loop: edit the `.rpy`, relaunch, eyeball the offset, repeat. These tools let an
agent *measure* instead of guess, then converge on coordinates live before
writing them back to the script.

```text
renforge_get_displayable_bounds(project_path, tag="eileen")
  -> bounds, center, coordinate_space="logical"
renforge_position_element(project_path, tag="eileen", xpos=960, xanchor=0.5)
  -> new bounds after the nudge (tag keeps its attributes)
renforge_screenshot(project_path, grid=100, rulers=True)
  -> a frame with a labelled coordinate grid to read positions off
renforge_diff_screenshots(project_path, before_path="before.png")
  -> bounding box of every pixel that changed vs the live frame
```

Notes:

- `renforge_position_element` re-shows an already-visible tag through a
  `Transform`, so it needs the game running and the tag on screen; it keeps the
  current image attributes (`show eileen happy` stays happy). It reports the
  bounds the tag actually rendered at, not the values you requested.
- Positions follow Ren'Py's own rule: an **integer** is absolute pixels
  (`xpos=600` is 600px) and a **float** is a fraction of the screen
  (`xpos=0.5` is the centre). Send `xpos=600`, not `xpos=600.0`, for pixels.
- `renforge_get_displayable_bounds` and `renforge_position_element` work in
  Ren'Py **logical** coordinates — the same space as `xpos`/`ypos` in a script,
  so measured values drop straight into the `.rpy`.
- Screenshot overlays (`grid`, `rulers`, `crosshair_x`/`crosshair_y`) are drawn
  in the captured image's pixel space. Capture at the game's logical resolution
  (pass `width`/`height`) so the labels read as logical coordinates.
- `renforge_diff_screenshots` needs same-size frames; `threshold` (0..255)
  absorbs anti-aliasing jitter so only real movement is reported.
- `renforge_get_ui_element_bounds` measures the focus rectangle from
  `renforge_list_ui_elements` and, when the control is an `ImageButton`, the
  alpha-painted bounds of its active state. Use `painted_bounds` as the default
  region for `renforge_estimate_translation` when available; otherwise pass an
  explicit region from `focus_bounds`.
- Translation search is bounded to protect the MCP process. If a large region
  and `max_shift` exceed the work budget, tighten the region around the painted
  content or reduce `max_shift`.

## Whole-scene perception

`renforge_scene_tree` turns the rendered frame into structured data so a
non-multimodal agent can reason about layout without a screenshot. Unlike
`renforge_list_ui_elements` (focusable controls only), it walks every layer and
the active screens, reporting sprites, backgrounds, controls, and text blocks in
logical coordinates.

```text
renforge_scene_tree(project_path)
  -> nodes[] (id, type, bounds, center, zorder, screen), window,
     omitted{by_type,by_layer,by_reason}, truncated,
     limits{max_depth,max_nodes,max_text_chars}
renforge_scene_tree(project_path, include=["color","style","overflow"])
  -> per node: composited color.dominant, declared style (with integer
     xmaximum/ymaximum), and on text/button/input nodes only an overflow verdict
     (overflow is true only when the wrapped height exceeds the inner height;
     horizontal wrapping is reported in overflow_axes.x / wrapped.x, not as
     overflow, integer padding/margins are subtracted, vertical text is not
     measured; available:false + reason when no absolute maximum is declared)
renforge_scene_tree(project_path, format="wireframe")
  -> an ASCII map plus a legend mapping labels to ids/bounds/text
renforge_scene_tree(project_path, save_as="before")   # persist a snapshot
# ...edit a screen or advance the game...
renforge_scene_tree(project_path, diff_against="before")
  -> diff{added, removed, changed[moved|resized|text_changed|color_changed|z_changed]}
renforge_measure(project_path, action="align", targets=["quick_menu.Back","quick_menu.Skip"], tolerance=1)
  -> {result:{left,right,top,bottom,center_x,center_y}, pass}
renforge_measure(project_path, action="contrast", targets=["screens/say.text#0"])
  -> {result:{ratio, aa, aaa, fg, bg}}
```

Notes:

- Coordinates are Ren'Py **logical** pixels (the `xpos`/`ypos` space), so measured
  values drop straight into a `.rpy`. A node's `bounds` may be `null` with
  `bounds_available: false` when a displayable cannot be sized.
- The default `detail="semantic"` returns meaningful leaves and always includes an
  `omitted` count of what was filtered, so widen with `detail="layout"|"raw"`,
  `types=[…]`, or `layers=[…]` only when needed.
- If `truncated` is true, `omitted.by_reason` identifies a traversal cap and
  `limits` reports the effective bound; do not treat that response as a complete
  inventory. `max_controls` counts controls left out by the control collector's
  own cap of 400, which applies whatever `max_nodes` is, and `max_menu_entries`
  counts active-menu entries past that cap, which are not read as menu entries;
  `max_menu_entries_unread` counts items past the cap whose `action` or
  `caption` could not be read, by which that count may be short.
- `max_text_chars` bounds node text, screen names, roles, actions, tags, layers,
  and types; truncated values retain up to that many characters and end with `…`.
  IDs use a fixed 256-character cap so they remain stable across output budgets
  and can be passed unchanged to `renforge_measure`.
- The `overflow` verdict uses pixel maximums only: the effective ceiling is the
  tighter of the widget's int `xmaximum`/`ymaximum` (minus integer padding and
  margins) and the child text's own int maximum. The unwrapped width and the
  wrapped height are compared with that box. `overflow` is true only when the
  wrapped height exceeds the inner height, i.e. the text is actually clipped
  vertically; horizontal wrapping is reported in `overflow_axes.x` and
  `wrapped.x`, not as overflow. `overflow_px` is the vertical clip amount. Float
  (relative) maximums are reported but not compared, and vertical text is not
  measured because `Text.size` does not rotate it. A y verdict requires an
  absolute x maximum to know the wrap width; a y-only request is unavailable.
  An x-only result is `complete: false` with `unmeasured_axes: ["y"]` and null
  `overflow`/`overflow_px`.
  Unavailable verdicts keep `overflow` and `overflow_px` as `null` and add a
  reason.
- When a focusable scan hits `max_nodes`, `covered` and `clickable` are `null` with
  `coverage_reason="max_nodes"` because omitted higher controls may overlap them.
- MCP replies default to `max_items=50`, `max_output_depth=6`, and
  `max_output_bytes=65536`; lower these for tighter resource bounds or raise
  them deliberately for a larger inventory.
- `renforge_measure` targets are `scene_tree` node `id`s (resolved live) or literal
  `{x,y,width,height}` bounds; `center` and `fit` also take a `within` container.
- `color` and `contrast` sample the actual composited frame while `style` reports
  declared values, so requesting both surfaces intent-vs-render mismatches.

## ImageButton idle→hover alignment

For `imagebutton` controls with distinct idle/hover art, prefer measuring the
logical shift from `painted_bounds` before relying on a screenshot diff alone.

```text
renforge_list_ui_elements(project_path)
  -> elements[], frame_id
renforge_get_ui_element_bounds(project_path, element_id=id)
  -> focus_bounds, painted_bounds (idle), state="idle"
renforge_capture_screenshot(project_path, name="idle")
  -> path under .renforge/captures/   # invalidates the previous frame_id
renforge_list_ui_elements(project_path)
  -> fresh frame_id
renforge_hover_element(project_path, element_id=id, expected_frame_id=frame_id)
  -> hovered without click
renforge_get_ui_element_bounds(project_path, element_id=id)
  -> painted_bounds (hover), state="hover"
  # dx = hover.painted_bounds.x - idle.painted_bounds.x (logical pixels)
renforge_capture_screenshot(project_path, name="hover")
renforge_estimate_translation(before_path=idle.path, after_path=hover.path, ...)
  # best on named PNG captures; ambiguous on heavily scaled live frames
```

Re-list UI elements after every capture or screenshot when using `expected_frame_id`
guards: each capture hashes a new frame.

## Control discovery

`renforge_list_ui_elements`, `renforge_hit_test`, `renforge_scene_tree`,
`renforge_hover_element`, `renforge_get_ui_element_bounds`, and
`renforge_list_choices` share one control collector built from Ren'Py's own
render and focus data (`renforge_click_at` is coordinate dispatch and does not
read it). UI-element IDs keep their established form: an explicit
id, else the screen's widget name, else `screen.Action`, else `screen.text`,
with `#2`, `#3` on repeats. Each element also carries `control_id`, a canonical
`screen/...` id, and the UI-element tools accept either.

Menu entries are identified by current engine actions on any active layer,
independently of screen names or caption equality. Only the `MenuEntry` items
that Ren'Py's own menu (`menu`, `nvl_menu`, `renpy.display_menu`) passes its
screen count, so a game screen with an `items` list of its own is not a menu.
Duplicate captions remain distinct. `renforge_list_choices` indices retain the broader textual-control
ordering; use the returned index rather than counting menu rows yourself. A
current menu action whose button viewport clipping hides is still listed by
`renforge_list_ui_elements`, `renforge_list_choices` and `renforge_observe`;
`renforge_list_ui_elements` returns its record with `semantic=true` and
`bounds=null`. `renforge_select_choice` and
`renforge_click_element` run such a semantic control's action rather than
moving the pointer (`via="action"`), once the screen is settled; on an
unsettled screen they refuse with `unstable` and the current `observation`.
A drawn semantic control that another control takes the pointer over (a
non-modal overlay) is refused as covered, as a pointer click there would not
reach it; an entry clipped out of view has no drawn region to check and still
runs.
A pointer click is not held back on an unsettled screen, except by
`renforge_select_choice` when the caller passes `interaction`, `session_id` or
`observation_id`. A matched menu button runs its whole action list, as a click
on it would, and a clipped entry's `observation_id` changes when that list's
other actions change in a way their fingerprint records (an equal rebuilt list
keeps it). The fingerprint keeps plain values and object fields a few levels
deep, then only the class, so a change deeper than that (a list-valued field
of a sibling action going from `[1]` to `[2]`) can leave the
`observation_id` unchanged. `renforge_click_element` names the control's `action` in its
reply, and a quick save, quick load or rollback run this way emits its
business event, as a pointer click does. A pointer click emits it once the
press is delivered, and only when the control under the point at that moment
still names the same action. With `wait_for_effect` and no `interaction_id`,
the tool gives the click its own id and returns it. Only an event carrying
the click's id ends the wait: another click's event, or one the game emits
uncorrelated (a skip it starts itself), does not. When no such event arrives
within `effect_timeout`, the reply can still be `ok: true` with
`effect_wait.error` set to `effect_timeout`: check for `effect` before
treating the effect as confirmed.
When the action opens a nested interaction (a menu screen outside the game
menu), the tool replies early with `{"ok": true, "nested_interaction": true,
"command", "note"}` (plus `interaction_id` when the caller sent one); observe
to see the new interaction. The action has not finished: it ends when that
interaction does, and the bridge then emits a `nested_action.ended` event
(`command`, `ok`, and `error` on a failure, whether the action raised or
returned `ok: false`); a failure is also a
`bridge.error` event, so `renforge_get_errors` reports it. A
`renforge_run_scenario` `select_choice`, `click` or `click_at` step answered
this way is marked `nested_interaction: true`.
Other controls are clicked through the pointer (`via="pointer"` for
`select_choice`), at their proven `click_point` when they have one. A control
with neither an action to run nor a point to click is refused with
`UI element has no pointer target` (`no pointer target` from `select_choice`),
and `renforge_hover_element` refuses a control with neither a focus rectangle
nor bounds the same way.

Geometry comes from the completed frame, with transforms and clipping applied.
`bounds=null` and `bounds_reason` explain unavailable geometry; `occurrences`
preserves repeated placements and render paths. Bounds enclose a region and do
not guarantee every enclosed pixel is interactive. `click_point` is a point
proved eligible by bounded engine focus probes (and, for focus-masked buttons,
one grid of engine hit tests over their bounds). Unproven coverage remains
unknown rather than declaring an entire control covered from its center. A
control on a screen behind a modal screen is covered. `renforge_hit_test`
names what Ren'Py's own hit test would hit: `topmost` is null when the point
hits nothing, and null with `unlisted_receiver: true` when the engine hit a
widget the control list does not hold. Alpha inspection rasterizes completed
renders; it does not re-render game widgets.

Coordinate clicks on unfocused creator-defined displayables rest a synthetic
cursor on the point for 0.1 seconds before mouse-down/up; a displayable whose
hover updates later than that may miss the click. The bridge serializes this
fallback and replies after clearing its cursor/button state; a 0.75-second
lease and an interaction-generation guard prevent delayed clicks from starting
in a different interaction. `expected_frame_id` and `expected_screenshot` are
checked when the request arrives; frame changes within the same interaction
before the delayed press are not re-checked. Ordinary focused controls keep
their immediate dispatch path. Custom displayables may still have no semantic control
ID; an empty control list does not prove that no clickable content exists.

`renforge_scene_tree` reports on-screen custom event handlers whose semantics
are unsupported as input candidates, with their screen/layer and geometry when
established. Handlers with nothing to point at (hidden, or at most one pixel,
such as gamepad and key listeners) are left out. These regions have no inferred
action, label, sensitivity, or clickability. A custom region may render across
the entire frame, so its enclosing bounds can be too broad to locate a specific
hotspot.

`renforge_send_input` text replaces the contents of the focused Ren'Py `Input`
through its input value, so a prefilled name is replaced rather than appended
to, and the input's allow/exclude/length filters apply (a length of 0 is no
limit). An input value or callback that raises is reported as the error.

## Observe

`renforge_observe` returns one compact snapshot of the current interaction.
Read its `forward` first:

| `forward` | Meaning | Next call |
| --- | --- | --- |
| `dismiss` | A line or soft pause the player would click past | `renforge_act` with no `id` |
| `wait` | A hard pause with no decision controls; it normally ends by itself, but one with no delay does not | `renforge_act` with no `id` (it waits; nothing is dismissed) |
| `choose` | The game waits for a decision: a menu, editable input, button, modal screen, or hard-pause hub | `renforge_act` with a control `id` (or a key from `keys`); `renforge_select_choice` (by text or index), `renforge_click_element` (the `id` as `element_id`) and, for a text input, `renforge_send_input` also work |
| `none` | Nothing RenForge knows moves the game on, including custom input it could not fully discover | Look at `omitted`, `keys`, `input_candidates`, and the screenshot |

The snapshot carries:

- `session_id`, `interaction` (the `ui.interact` generation) and
  `observation_id` (a hash of the interaction's screens and controls);
- `stable`, with `unstable_reason` `transition`, `pause` or `not_ready` while
  the screen is still changing (observe again before acting on a control). A
  timed `pause` of 5 seconds or less is `unstable_reason="pause"` until it
  ends, because the script moves on by itself; longer pauses are stable. An
  unstable snapshot cannot authorize input on a control;
- `dialogue` (`who`, `what`), the running `statement` (`file`, `line`) and the
  `label` that holds it;
- `screens`, each with `modal` and `kept_up` (shown since an earlier
  interaction, such as a phone or codex HUD);
- `controls`, each with its `id`, `text`, `action`, `operations` (`click`,
  `text`, `value`, `drop`) and `source` (the `file:line` of the
  screen-language statement that built it); `chrome`, the game's interface
  reduced to id and text; input controls report what is typed so far as
  `value`; `readout`, other text on screen (the say window's name and line,
  and text that a viewport has scrolled out of view, are left out); `keys`, the key
  bindings of the screens shown; `input_candidates`, custom displayables that
  handle input themselves; and `omitted`, the discovery limits that were hit;
- `seen`, true when the current statement (a line, menu, or hub) already
  finished once since launch (loading a save does not reset it), which shows a
  playthrough going in circles;
- `lifecycle`: `phase` is `playing`, `main_menu`, `ended`, or `unknown`.
  `ended` needs a confirmed root script `return` followed by the main menu, and
  `ending` then names the returning statement; the evidence stays until a new
  run starts. A main menu alone is not an ending. A confirmed ending also
  emits one `ending` event through `renforge_poll_events`, with
  `reason="script_return"`;
- `game_error`, set while Ren'Py's exception screen (`message`,
  `traceback_file`) or parse-error screen is up.

Defaults and repeats are left out (`null`, `false`, empty lists, a click
point at the centre of its bounds), and Ren'Py text tags are removed from
dialogue and readout. `renforge_list_ui_elements` gives every control's full
record; its `control_id` is the id `renforge_observe` reports, and
`renforge_click_element` accepts either.

`chrome` holds the game's interface: the conventional `quick_menu`, injected
`_renforge_` screens, and buttons whose only actions are Ren'Py interface
actions (opening the game menu, saving, loading, skipping, rolling back,
preferences). When nothing else on the interaction's own screen moves the game
on, those buttons become its controls (a disclaimer whose only buttons are
`MainMenu()` and `Quit()`). Custom overlay screens remain gameplay controls:
overlay registration is a rendering detail, not a reason to ignore a hub.
Buttons on screens kept up across lines never stop a line from being
continued. Readout text never counts as a decision, and readout truncation
alone does not block `forward`. Each
entry of `keys` names its `screen`, `binding`, `action`, and `act`: the
`key/<name>` that `renforge_act` sends to fire it, or null when `act` cannot
press it (a function key, or one that needs a modifier). Mouse bindings and
interface bindings (menus, rollback) are left out.

`screenshot=true` (the default) attaches a PNG, scaled down to at most 384 KiB
of PNG data when large, so large scenes do not exceed MCP event limits; a
capture that fails is an error (`screenshot capture failed`), so observe again
or pass `screenshot=false` for the snapshot alone. `frame_hash` is the SHA-256 of the attached image and
`frame` describes the capture: `frame_id` (the SHA-256 of the full-size
capture), `session_id`, the delivered `width`/`height`, the capture's
`original_width`/`original_height`, and the game's `logical_width`/
`logical_height`. Pass `frame` to `renforge_click_at` as `expected_frame_id`
with `coordinate_space="screenshot"` to click a pixel of the delivered image:
the bridge refuses a descriptor from another session or a capture of another
size, one missing any of these fields, and a frame that changed since. The
descriptor is checked when the request arrives: a click that falls back to the
synthetic cursor is pressed about 0.1 seconds later, and only a new interaction
in that time cancels it, so a redraw within the same interaction that puts
another control under the point is not caught. Bare screenshot-coordinate calls retain
their legacy meaning: pixels in the engine's full capture. Resized, cropped, or
annotated legacy captures do not carry the gameplay descriptor; their delivered
PNG hash and pixels cannot be substituted for a full-capture guard and
coordinates. A string guard must be a source `frame_id`, not a resized image's
`frame_hash`.

`renforge_select_choice` takes `interaction`, `session_id` and
`observation_id` from a snapshot. The interaction number alone does not
identify the session (it starts again with each launch): pass
`observation_id` or `session_id` with it. Given them, a choice on a changed
game is refused with `stale`, and one on an unsettled screen with `unstable`;
the refusal carries the current `observation`. A game started before an
upgrade (which `renforge_launch` can reuse) runs a bridge that cannot check
these guards, or a `frame` descriptor given to `renforge_click_at`: the host
refuses such a request with `GUARD_UNSUPPORTED` before sending it, and
unguarded requests still work. Restart the game to load the current bridge.
Without a running game the
live tools answer `ok=false` with `code="NO_RUNNING_GAME"` (start one with
`renforge_launch`), or `GAME_STARTING` while it starts (poll
`renforge_launch_status`), rather than `bridge metadata failed validation`.

```python
snapshot = renforge_observe(project_path=project, screenshot=False)
if snapshot["forward"] == "choose" and snapshot["controls"]:
    chosen = snapshot["controls"][0]          # the control the agent picked
    renforge_act(project_path=project, observation_id=snapshot["observation_id"],
                 id=chosen["id"])
elif snapshot["forward"] == "choose":
    # No listed control (a modal screen alone): decide from keys, chrome,
    # input_candidates and the screenshot instead.
    ...
elif snapshot["forward"] == "dismiss":
    renforge_act(project_path=project, observation_id=snapshot["observation_id"])
```

`renforge_select_choice` accepts the same `observation_id` guard.
`renforge_click_element` does not take one: its guard is `expected_frame_id`
(the `frame_id` from `renforge_list_ui_elements`), which refuses a frame that
changed. Its `interaction_id` only correlates the business events and the
reply; it guards nothing.

## Act

`renforge_act` is the play step: it acts on one control, a key, or nothing,
then lets the game progress to the next decision, and returns the next
observation. The loop is observe once, then act repeatedly:

```python
snapshot = renforge_observe(project_path=project)
if snapshot["forward"] == "choose" and snapshot["controls"]:
    chosen = snapshot["controls"][0]            # the control the agent picked
    result = renforge_act(project_path=project,
                          observation_id=snapshot["observation_id"],
                          id=chosen["id"])
else:                                           # no id: continue
    result = renforge_act(project_path=project,
                          observation_id=snapshot["observation_id"])
snapshot = result["observation"]                # None when it did not settle
```

It takes the `observation_id` the action was chosen from and one of:

- a control `id` from `controls` or `chrome` (a chrome id presses the game's
  own interface button, which can save, load, open a menu, or quit), with an
  optional `value`: text for an input field (submitted with Enter), a number
  for a bar, `{"x", "y"}` for a viewport, or a control id for a drag's drop
  target (an empty string drops on nothing). A drop checks the target as
  Ren'Py would (a droppable in the source's drag group, not one that moves
  with it, that accepts the drop) and runs the callbacks Ren'Py runs (the
  first joined drag's `dragged`, then the target's `dropped`); it does not
  move a pointer along a trajectory. A drag's `clicked` callback gets the
  drag. A viewport update that ends the
  interaction after its first axis reports `interrupted` and `skipped_axes`;
- `key/<name>` for a physical key (a-z, arrows, escape, return, space, tab),
  with `value` true to hold or false to release (omit it for a tap);
- no `id`, to continue from the observed state.

Acting on a control in a changed game refuses with `error="stale"` and returns
the current observation; an unsettled screen refuses with `unstable`, an id the
screen does not list with `missing`. An action chosen from a recent
observation still stands when only unrelated parts of the screen changed (the
same session and interaction, and the same widget with the same action and
availability; a drop's target must be unchanged too). Other refusals: `disabled`, `covered`, `value_required`,
`text_required`, `unsupported`, `unsupported_input` (a `value` the control
cannot take, or any `value` for a control that takes none), `key_or_control`, and `no_pointer_target` (a control with neither
an action to run nor a point to click). An unknown key is refused with the list
of accepted keys. Continuing (no `id`) is never refused: it cannot choose
anything, so it proceeds from the current state and reports
`continued_from_newer_state`. On a line the player could click past that
stopped only for optional buttons beside it, continuing clicks past it
(`clicked_past_line`); this click is guarded by the bridge's `dismiss_if`
command, which posts the dismiss only while that line is still current. When
nothing can continue because the game waits for one of its controls, or a
line waits under a modal screen, the result says so in `hint`.

`ok` describes whether the action succeeded and `action_outcome` is
`succeeded`, `refused`, `unknown`, or `none` (when continuing). When continuing
(no `id`), `ok` is `progress.ok`, except that a fault in RenForge's progression
check leaves `ok` true, with `progress.ok: false`, `stop: "error"` and the text
in `progress.error`. `progress.ok` is false when the game or its bridge was lost
(`stop` `exited`, `crash` or `transport_error`), when the bridge answered an
observation during progression with an error (`stop: "bridge_error"`; the game
is still running, and the same reply while settling leaves `progress.ok` true
with `observation_status: "bridge_error"`), when a
request timed out with no budget left to ask again, and when progression could
not start or be polled (`stop: "unsupported"` with the bridge's reason, such as
`already_skipping` or `progression_busy`, in `progress.error`). The follow-up
is reported separately in `observation_status`: `ready`, `timeout`,
`transport_error` (the connection was lost), `bridge_error` (the bridge
answered with an error, or a screenshot that does not decode or was not
captured), `exited`, or
`crash`. `action_outcome=unknown` with
`retry_safe=false` marks a lost input reply: observe before deciding whether to
retry. A successful action must not be repeated merely because its follow-up
failed. `timeout` (default 30 seconds, 0.1 to 120) budgets the action and its
progression. Without a running game the reply is `code="NO_RUNNING_GAME"`, or
`GAME_STARTING` while it starts.

After the input, `renforge_act` progresses with bounded native Ren'Py skip,
unread lines included. The bridge stops skipping at every new interaction and
resumes only after it has checked a line the player would click past; it stops
before choices, inputs, custom actionable screens, or interactions it cannot
classify, and never chooses a control itself. Pauses and transitions are
skipped as Ren'Py's own skip does. A line that stays a short pause for more
than six seconds is clicked once. A game that turns skipping off (`_skipping =
False`) has each line clicked instead. Buttons on screens kept up across lines
(a phone or codex HUD) never stop a line. A screen that keeps changing within
one interaction (a timer rebuilding its buttons) settles after a few stable
reads. While the game's main thread is busy (decoding a new scene, say), a
request that timed out is asked again while the budget remains.

Skip-unseen, skip-after-choices, text-speed, and transition preferences, and
the game's `config.skip_delay` (set to 0), are changed only for the operation
and restored when it stops, including when the game quits, reloads its
scripts, or raises an exception. An in-engine lease enforces the time and step
bounds even if the host disconnects; a stalled main thread cannot clean up
until it resumes, and a lost connection reports
`cleanup="lease_expiry_pending"`. A concurrent progression or a skip the player
started is refused. The time budget includes cleanup, the final observation,
and transcript retrieval. While an operation runs, the bridge's raw `observe`
reply carries its `progression` record (`id`, `active`, `stop`, `steps`).

`progress` reports `ok` (whether progression itself succeeded), `error` (what
failed, when it did), `stop`, `steps`, `elapsed_ms`, `ending`, and `crossed`:
the labels entered and the lines passed, in order, with `seen: true` on lines
already read since launch. `crossed_truncated` reports gaps in the bridge's
bounded event buffer or a failed retrieval. `stop` is:

- `choose`, `none`, or `unsupported` at the next decision, a screen nothing
  known moves on, or custom input RenForge could not classify;
- `loop` when progression comes back to a line it already passed in this call
  (the same statement and words, called from the same place; a scripted loop
  whose words change moves on), so the agent can break the loop;
- `end` after a confirmed root script `return` (`ending` names it), or
  `main_menu` for a menu without that evidence;
- `error` when the game raised an exception: the observation carries
  `game_error`, and Ren'Py's Rollback, Ignore, and Quit buttons are its
  controls; a fault in RenForge's own progression check also stops with
  `error`, with `progress.ok: false` and the fault text in `progress.error`
  (the top-level `ok` describes the action, and is true when continuing), and
  the game keeps running;
- `timeout` or `max_steps` when the budget ran out, `exited` or `crash` when the
  game process this server launched ended, `transport_error` when the bridge
  connection was lost, `bridge_error` when the bridge answered an observation
  with an error during progression, and `cancelled` when the operation was
  stopped.

`observation` is the current frame when there is one, and null only when
there is no usable current frame: the final frame did not settle, or settling
lost the bridge or the game. Then `last_observation` is the last one read,
marked historical; it is never proof of an ending. A present `observation`
is not always a settled one: when the budget ends inside a pause or
transition, that frame stays current (`stable: false` with its
`unstable_reason`; continuing waits it out), and when the bridge answers the
final screenshot request with an error or without the image, the settled text
observation stays current with `observation_status: "bridge_error"` and
`progress.observation_error`.
Check `observation_status` and `stable` even when `observation` is present.

Launched games run with vsync off: skipping draws at least one frame per line,
and a hidden or locked-screen window can throttle each frame, so vsync would
cap progression at a few lines a second. `RENFORGE_VSYNC=on` keeps it, and an
explicit `RENPY_GL_VSYNC` always wins. Sessions whose preferences are their own
(an isolated `savedir`, or `preferences="empty"`) also start with transitions
off, since they only slow an agent down and leave half-drawn frames to wait
out; `RENFORGE_TRANSITIONS=on` keeps them. The launch default never changes
the player's own preferences; `renforge_act` changes skip, text-speed and
transition preferences only while it progresses and restores them (see above).

## Tool catalogue

### Discovery and static analysis

| Tool | Purpose |
| --- | --- |
| `renforge_info` | Version, dashboard status, active project, and the structured `live_editor` capability (enabled by default, launch tool, agent workflow, guide). Call this first. |
| `renforge_context` | Same discovery payload as `renforge_info` (active project + `live_editor`). |
| `renforge_inspect_project` | Lightweight Ren'Py project summary. |
| `renforge_scan_project` | Scan scripts, labels, links, and metadata. Use filters and pagination for large projects. |
| `renforge_find_references` | Exact Ren'Py definitions and usages, including text interpolations. |
| `renforge_parse_lint` | Parse `renpy lint` output. |
| `renforge_validate` | Lint a clean shadow copy of the project with optional staged bytes; reports the resolved `sdk_version`, shadow measurements, quota limits, and skipped linked directories. Media files are zero-byte placeholders, so asset-heavy projects lint without copying media bytes. |
| `renforge_inspect_image` | Inspect a local image, with optional crop and zoom. |

### Game lifecycle

| Tool | Purpose |
| --- | --- |
| `renforge_launch` | Start or reuse a game with the **Live Editor enabled by default** and inject the temporary bridge. After launch, poll `renforge_launch_status`, observe with `renforge_screenshot` / `renforge_scene_tree`, then use guarded clicks — see [LIVE_EDITOR.md](LIVE_EDITOR.md). The call waits at most 20 seconds, then returns `status=starting` while startup continues in the background. A competing launch returns `code=LAUNCH_IN_PROGRESS` instead of discarding its parameters. `warp` accepts `file:line`; `display`/`audio` default to `auto`. Pass `savedir=temporary` (or set `RENFORGE_ISOLATION=temporary`) to **isolate saves, preferences, and HOME** in a disposable folder so the session does not read or write the user's normal Ren'Py state (`~/.renpy` / `game/saves` / host preferences); without it, launches use them as before. Ready payloads include `session_id` and an `isolation` object; a reused game started by another process (another RenForge server or the dashboard) has no `session_id`, and its `isolation` is what its bridge reports. A launch is refused with `SESSION_ISOLATION_MISMATCH` rather than handed a running game that uses the user's saves or HOME where the launch isolates them. Use `renforge_saves(action="import")` to copy selected host slots into an isolated session. `language` sets `RENPY_LANGUAGE` for a fresh game process (Ren'Py persists it as `preferences.language`, so it changes the stored preference rather than one session; isolate with `savedir=temporary` or restore the language afterward; it cannot change a running session, and only this tool forwards it, so a later jump/new-game/Warp relaunch uses the stored preference). Isolation is different: a jump/new-game/Warp relaunch, or a `renforge_launch` with `warp`, with every isolation knob omitted or `auto` that replaces a game this server (or its dashboard) owns keeps that game's saves and HOME isolation, resolved by the process that owns the game (unless this server's `RENFORGE_ISOLATION=temporary` already isolates it, in which case this server resolves it); it gets a fresh session, so slots imported into the old one are not carried over. Pass the knobs explicitly to choose otherwise. `timeout` controls the background startup deadline. |
| `renforge_launch_status` | Report `starting`, `ready`, `failed`, or `idle` for the latest launch. While cancellation is pending it keeps `status=starting` and sets `cancel_requested=true`. Ready payloads repeat `session_id` and `isolation` (only `isolation` for a game started by another process). |
| `renforge_jump` | Restart at a label or `file:line`; it uses the same non-blocking launch lifecycle and the same isolation knobs as `renforge_launch`. With every knob left `auto`, it keeps the saves and HOME isolation of the game it replaces, unless this server's `RENFORGE_ISOLATION=temporary` isolates more (a fresh session: imported slots are not carried over). |
| `renforge_new_game` | Start a fresh process at the `start` label through the same non-blocking lifecycle and isolation knobs as `renforge_launch`. With every knob left `auto`, it keeps the saves and HOME isolation of the game it replaces, unless this server's `RENFORGE_ISOLATION=temporary` isolates more (a fresh session: imported slots are not carried over). |
| `renforge_stop` | Stop a running game or cancel an in-progress launch. Uses authenticated bridge quit when a session is owned; may return `SHUTDOWN_INCOMPLETE` with deferred cleanup while the process/artifacts finish tearing down. When another launch holds the project lock, reports `replacement_running`. An uninterruptible startup phase may return `launch_cancel_requested=true`; poll launch status until it becomes `failed` or `closed`. |
| `renforge_game_state` | Complete state, including variables. Pass `include=["metrics", "audio"]` to add compact render/cache/window metrics and registered-channel audio state. Omitting `include` preserves the default response. Optional `state_profile` filters the store. |
| `renforge_game_state_compact` | Bounded state (`state_profile=interaction` by default); select variables by name or prefix; supports serialization limits. |
| `renforge_advance` | Advance the current dialogue. |
| `renforge_control` | Run one action: `advance`, `rollback`, `toggle_skip`, `toggle_auto`, `toggle_afm`, `game_menu`, `hide_windows`, `quick_save`, `quick_load`, `reload_script`, `restart_interaction`, or `quit`. Emits correlated business events; `wait_for_effect=true` waits for the matching event. |
| `renforge_send_input` | Send exactly one `text`, named `key`, or logical-coordinate `scroll` operation. Text replaces the contents of a focused Ren'Py `Input` (falling back to character events when needed); `submit=true` presses Enter. Supported keys include `enter`, `esc`, arrows, `pageup`, `pagedown`, `backspace`, `delete`, `home`, `end`, `space`, `tab`, and `f1`-`f12`. Scroll uses `{"x": ..., "y": ..., "direction": "up"|"down", "amount": 1}`. |
| `renforge_saves` | Run `save`, `load`, `list`, `list_user`, or `import` for named slots. `list` reads the running session; `list_user` observes host slots without a running game; `import` copies selected host slots (`slot`, `slots`, or a glob `pattern`) into a session launched with `savedir=temporary` (any other session, including `savedir=<path>`, is refused with `SAVE_IMPORT_NOT_ISOLATED`). `import` returns `imported` (`name`, `files`, `directory` per slot), `missing` (requested names with no host slot), and `refused` (`name`, `file`, `reason`) for each slot file it would not copy: `reason` is `link`, `not_regular`, `too_large`, or `unreadable`, and `file` is null when the slot's whole host folder was refused because it was swapped for a link. A slot counts as imported only when its save file was copied (its `.save.json` sidecar is copied only with it), and `ok` is false with `NO_MATCHING_SAVE_SLOTS` when nothing was. Save/load require `slot`, a slot name such as `1-1` or `quick-1`: one that is a path (absolute, with a drive, a `/` or `\` separator, a `:` (Windows stream syntax), or `.`/`..`) is refused with `SAVE_SLOT_INVALID` before the game is asked, since Ren'Py would join it onto its save folder; save accepts optional `extra_info`; load returns `restored_label`; `list` accepts an optional `regexp` (applied by Ren'Py) and `list_user` an optional glob `pattern`; both return `name`, `extra_info`, and `mtime` without screenshots. |
| `renforge_screenshot` | Capture a frame; width, height, crop, scale, and `grid`/`rulers`/`crosshair` overlays are optional. Passing only one of `width`/`height` keeps the game's aspect ratio. |

### Choices and user interface

| Tool | Purpose |
| --- | --- |
| `renforge_observe` | Read one interaction: identities, stability, dialogue, label, `seen`, lifecycle and ending evidence, controls, chrome, readout, key bindings, uncertain input candidates, completeness flags, `game_error`, and an optional bounded PNG with its frame descriptor. Compact; see [Observe](#observe). |
| `renforge_act` | Act on one control (with an optional `value`), a `key/<name>`, or nothing, from the observation named by `observation_id`, then progress with bounded native skip to the next decision. Returns `action_outcome`, the next compact observation, `observation_status`, and `progress` (`stop`, `steps`, `crossed`, `ending`). See [Act](#act). |
| `renforge_list_choices` | Current engine menu entries across layers, entries clipped out of view included. Use the returned indices; they retain legacy textual-control ordering. The reply's `observation_id`, sent to `renforge_select_choice` with an index, refuses the index as `stale` once the menu changed. Sensitivity is checked when selecting. |
| `renforge_select_choice` | Select a choice by text, preferably, or index. Text that matches more than one choice is refused; pass the index. A menu entry runs its action, another control is clicked; a disabled or covered choice is refused. Optional `interaction`, `session_id`, and `observation_id` from `renforge_observe` refuse a stale (`stale`) or unsettled (`unstable`) choice. |
| `renforge_list_ui_elements` | Supported controls and engine menu actions with canonical IDs, operations, visibility/coverage, logical bounds when available, and a source `frame_id`. A clipped menu action is listed with `semantic=true` and no bounds; `renforge_click_element` and `renforge_select_choice` run its action, and hover refuses it with `UI element has no pointer target`. Coordinates are logical Ren'Py space. |
| `renforge_hover_element` | Move the pointer over a control by ID or text without clicking, at the point a click would use. Supports `exact`, `screen`, and `expected_frame_id`. Refused with `UI element has no eligible click` when other controls take every point of it (`UI element has no pointer target` for a menu entry or other control whose action runs without the pointer). |
| `renforge_get_ui_element_bounds` | Report `focus_bounds` and, for `ImageButton` controls, rendered `painted_bounds` for the active state. Returns `painted_bounds_available: false` with a reason when the painted content cannot be measured. |
| `renforge_click_element` | Click a control by ID (from `renforge_list_ui_elements` or `renforge_observe`) or text. Supports `exact`, `screen`, `expected_frame_id`, `interaction_id`, and `wait_for_effect`. A semantic control (a menu entry, one clipped out of view included) runs its action (`via="action"`) once the screen is settled, else the refusal `unstable` carries the current `observation`. Other controls are clicked through the pointer; `received_by` names another control that owns the hit point, and is null with `unlisted_receiver: true` when the engine hit a widget the control list does not hold. A control listed as `covered` or with `clickable: false` (under a modal screen, or with no point the engine's hit test reaches) is refused with `UI element has no eligible click`, without moving the pointer. A control with neither an action to run nor a point to click is refused with `UI element has no pointer target`. |
| `renforge_editor` | Public Live Editor: `status`, `select` (overlay hit path), and `save` (reload + attest). `save` with `dry_run` returns a unified source diff without writing, linting, reloading, or creating a transaction; it rejects `x`/`y` and older bridges without dry-run support (`DRY_RUN_UNSUPPORTED`). Locked targets return the lock code. Never call private `editor_task0_*` handlers. |
| `renforge_click_at` | Click `logical` or `screenshot` coordinates, with `expected_frame_id` and `expected_state` guards. `expected_frame_id` may be a `renforge_observe` `frame` descriptor: screenshot coordinates then refer to the delivered (possibly scaled) image, and the descriptor must match the session and the current capture's size. |
| `renforge_hit_test` | Inspect the interactive focus stack at a point (`topmost` + `underneath`) to diagnose overlays that intercept clicks. `topmost` is null with `unlisted_receiver: true` when the engine hit a widget the control list does not hold. |
| `renforge_capture_screenshot` | Persist the current frame as a named PNG under `<project>/.renforge/captures/` and return `path`, `relative_path`, SHA-256, and dimensions for later diff/translation tools. |
| `renforge_estimate_translation` | Estimate `dx`/`dy` between two saved PNGs with Pillow, returning `confidence`, `support`, and explicit unavailability when the measure is ambiguous. Search work is bounded; use a tighter region or lower `max_shift` when needed. |
| `renforge_find_image_on_screen` | Locate a local PNG template in the current frame and return confidence, bounds, center, and frame guard. |
| `renforge_get_displayable_bounds` | Report the logical bounds and center where a shown image tag was rendered. |
| `renforge_position_element` | Reposition a shown image tag live (`xpos`, `ypos`, anchors, align, offsets, `zoom`, `rotate`) and return its new bounds. |
| `renforge_diff_screenshots` | Diff two frames (or a saved PNG against the live frame) and return the changed region's bounding box. |
| `renforge_scene_tree` | Inspect a bounded scene inventory with completed-frame logical geometry — layer displayables, supported controls, and text — with `id`, `type`, `bounds`, `center`, `zorder`, `screen`, and an `omitted` completeness hint. Beyond `renforge_list_ui_elements` (supported controls/menu actions) it also reports non-focusable text and images. `detail` is `semantic` (default), `layout`, or `raw`; `layers`/`types`/`screen`/`ids` scope it; `include=["color","style","overflow"]` adds composited colour, declared style (including integer `xmaximum`/`ymaximum`), and a text overflow verdict on `text`/`button`/`input` nodes only (`overflow` means actual vertical clipping; horizontal wrapping is reported in `overflow_axes.x`/`wrapped.x`, integer padding/margins are subtracted, vertical text is not measured; absent or relative maximums return `available: false` with a reason); `format="wireframe"` adds an ASCII map; `save_as`/`diff_against` persist and diff snapshots under `<project>/.renforge/scenes/`. |
| `renforge_measure` | Measure pixel relationships between scene nodes (by `id`) or literal bounds without vision: `align`, `gap`, `distribute`, `center`, `overlap`, `fit`, and WCAG `contrast`. Returns logical-pixel deltas and, with `tolerance`, a `pass` verdict. |

### State and controlled execution

| Tool | Purpose |
| --- | --- |
| `renforge_eval` | Evaluate a Python expression in `store`. Use for diagnosis and development only. Open-world: requires `authorize=true` when `RENFORGE_POLICY=enforce`. |
| `renforge_inspect_screen` | Inspect whether a screen is active and, when shown, return its layer, JSON-safe scope, and passed arguments. |
| `renforge_get_var` | Read a store variable. |
| `renforge_set_var` | Write a store variable; the name must be a Python identifier that is not a keyword. |
| `renforge_poll_events` | Read label, dialogue, exception, and business events (`quick_save.completed`, `skip.stopped`, …) from a cursor. Events may carry `correlation_id` and `timestamp`. |
| `renforge_get_errors` | Read recent bridge errors or bounded crash-file tails with mtimes and exit code when tracked. |
| `renforge_wait_until` | Wait for exactly one `label`, `screen`, or `expr` condition with bounded `timeout` (maximum 120 seconds) and polling `interval`. Returns compact state by default (`state_profile=interaction`); pass `include` for extra fields and `state_profile=full` only when needed. |
| `renforge_run_scenario` | Execute a multi-step live scenario (`set`, `click`, `wait`, `assert`, …) in one call; captures diagnostics on failure. |
| `renforge_autopilot` | Explore choices backed by active Ren'Py menu `items` across fresh replays, including custom-named and one-item menus; report label coverage and crashes. Custom `call_screen` interactions that do not expose Ren'Py menu `items` are not currently explored automatically. |

### Project, translation, builds, and Ren'Py documentation

| Tool | Purpose |
| --- | --- |
| `renforge_assets` | Find orphaned or missing image and audio assets. |
| `renforge_languages` | List languages under `game/tl/`. |
| `renforge_translation_stats` | Report translation progress and missing strings for one language. |
| `renforge_generate_translations` | Generate or update `game/tl/<language>/`. Writes to the project. |
| `renforge_export_dialogue` | Export dialogue as plain text. |
| `renforge_web_build` | Create a browser build; requires the SDK web DLC. |
| `renforge_distribute` | Build desktop distributions (`pc`, `mac`, `linux`, and more). |
| `renforge_search_docs` | Search the offline Ren'Py documentation. |
| `renforge_get_doc` | Read an offline Ren'Py documentation page. |
| `renforge_list_docs` | List available offline documentation pages. |

### Shadow validation

`renforge_validate` runs `renpy lint` against a **clean shadow copy** of the
project tree. It never publishes to project sources and does not create an
editor transaction. The shadow excludes ignored caches and compiled files, and
omits RenForge-injected session artifacts: manifest names from
`.renforge/control/artifacts.json` when that manifest is available, but only
when they carry the known `zzrenforge_*` or `00renforge_session_*` prefixes. A
crafted or stale manifest therefore cannot hide user source. The result
describes this clean tree, not a live session.

`staged` overlays UTF-8 text into the shadow without touching the project. Keys
may be project-relative (`game/script.rpy`) or game-relative (`script.rpy`);
absolute paths, `..`, and duplicate normalized paths are rejected. Staged bytes
count against the shadow quotas.

Shadow quotas default to **10,000 files**, **500 MiB**, and **50,000
directories**. Media files
(images, audio, fonts, and video) are represented by **zero-byte placeholders**
by default, so an asset-heavy project lints without copying media bytes; lint
resolves names, not contents, and `init python` code that opens media bytes sees
empty files. Media placeholders count as files but not bytes. Other files are
copied and count normally. Set `RENFORGE_SHADOW_MEDIA=copy` when a caller needs
a faithful shadow: media bytes are then copied and count toward the byte quota.
The result reports `placeholders`, the number of files materialized by name
only. Lint runs the project's `init` code before it checks anything, so a
project whose `init` code reads an image or font can fail in the shadow and not
in the game; a failed result with media placeholders therefore carries a
`hint` naming `RENFORGE_SHADOW_MEDIA=copy`, unless that mode is already set or
every placeholder is in a linked directory, which copy mode does not reach. Override
the limits with positive integers in the server's environment, for example by
exporting them in the shell that then runs `renforge serve` (or in the MCP
client's `env` for the server):

```bash
export RENFORGE_SHADOW_MAX_FILES=25000
export RENFORGE_SHADOW_MAX_BYTES=2147483648  # 2 GiB
export RENFORGE_SHADOW_MAX_DIRS=100000
renforge serve
```

Invalid values fail closed with `SHADOW_QUOTA_INVALID` rather than silently
using the defaults. A quota breach returns `SHADOW_QUOTA_EXCEEDED` with
`files`, `bytes`, `directories`, `max_files`, `max_bytes`, `max_dirs`, the
`offending_path`/size that crossed the ceiling, and the `largest_path`/size
top-level contributor (`game/images`, `game`, or `.` for project-root files).
File and byte totals cover the whole walked tree, so they remain accurate after
the first entry that crosses a limit. A staged replacement can shrink the final
byte total, so the byte verdict is taken after applying staged text; the file
and directory verdicts cannot be reduced by a staged replacement.

Linked directories (symlinks/junctions) are **never copied byte-for-byte**.
Each skip is recorded in `skipped_links` with a reason. A linked directory under
`game/` (matched case-insensitively) is scanned read-only for scripts Ren'Py
loads (`.rpy`/`.rpym` source, an orphan `.rpyc`/`.rpymc`, or `*_ren.py`): the
scan never reads file contents, and all linked directories of one shadow share
a cap of 50,000 entries and a 5-second budget checked between entries. The cap is
fixed (the `RENFORGE_SHADOW_MAX_*` quotas do not raise it): a link scanned after
it runs out reports `linked_directory_uninspectable`, even one whose target is
empty, so a project whose linked folders hold more cannot pass the
source-complete gate. A hung network/UNC
operation may still block until the OS call returns. If any
source is found the reason is `linked_directory_with_source` and
`complete=false` (and `ok=false`). If the target cannot be fully scanned (broken
link, nested link or special file, unreadable subtree, entry cap, or timeout)
the reason is `linked_directory_uninspectable` and `complete` is also false.
When the target is fully scanned and contains no source, the shadow mirrors its
directory structure and creates **zero-byte placeholder files** for its regular
files, so lint still sees the expected image/audio names without copying any
bytes; the reason is `linked_directory_assets_placeholders`, `complete` stays
true, and `degraded=true`. Placeholders count as files but contribute zero
bytes to the quota, and none are created for caches (`.rpyb`, `.pyc`, `.pyo`).
Links outside `game/` cannot affect source lint, so they never clear
`complete`; their reason is `linked_directory_not_followed`. Linked regular
files and other special files remain fatal (`SHADOW_SPECIAL_FILE`). The Live
Editor commit and undo gates refuse a shadow with skipped source directories
(`SHADOW_SOURCE_INCOMPLETE`); a source-free linked asset directory stays
eligible because its placeholders let lint validate references.

`checks` currently accepts only `["lint"]`. `version` selects the Ren'Py SDK:
`stable` (default, honoring `RENPY_SDK_STABLE_VERSION`) or an explicit version
such as `8.5.3`; the result reports the resolved `sdk_version`. `timeout=0`
derives
`min(180, max(1, attestation_timeout*3))` (90 seconds with the default 30-second
attestation budget); explicit values are clamped to 1-600 seconds. Lint runs
with `--error-code`, so reported lint errors produce a non-zero return code.
`ok` is false for a timeout. `renforge_validate` also reports `ok=false` for a
truncated transcript, because it always uses `--error-code` and a report it
cannot show is not a verdict it can return. Reported lint errors fail the tool.
The Live Editor commit/undo gate keeps the legacy exit code by default so
pre-existing lint errors do not block unrelated edits; in that lenient mode a
long transcript is recorded as `truncated` but does not fail the commit by
itself. Set `RENFORGE_SHADOW_STRICT_LINT=1` to make that gate strict as well. Set
`keep_shadow=true` to retain the temporary tree and receive its
`shadow_path` (the caller owns cleanup). The tool may download and cache the
Ren'Py SDK. It uses the requested `version` or the managed cache, never a
launcher discovered inside the project being validated: a project-controlled
fake SDK must not become executable code. Linting is not a sandbox: like
`renforge_launch`, `renpy lint` executes the project's `init python` blocks with
the current user's privileges, so validating a project you would not run runs
its code. The shadow isolates writes, not execution. Project sources are unchanged, but runtime state may be created:
`RenpyProject` initialization can create `.renforge/`, and the tool wrapper
appends `.renforge/activity.jsonl`. Errors use the standard tool shape:
`ok=false` with a string `error` and top-level `code`/`details`.

## Writes and safety

These tools change game or project state: `renforge_launch`, `renforge_jump`,
`renforge_new_game`, `renforge_stop`, `renforge_advance`, `renforge_act`,
`renforge_control`, `renforge_send_input`, `renforge_saves`,
`renforge_select_choice`, `renforge_click_*`, `renforge_run_scenario`,
`renforge_position_element`, `renforge_set_var`,
`renforge_generate_translations`, `renforge_web_build`, and
`renforge_distribute`.

`renforge_validate` does not publish to project sources: it builds a temporary
clean shadow and never records an editor transaction, but runtime state and the
SDK cache may be created (`.renforge/`, including the wrapper's
`.renforge/activity.jsonl`, and the downloaded SDK cache). This guarantee covers
RenForge, not the project's own code: lint executes `init python` with the
caller's privileges, so a project that writes an absolute path can still
change files.

`renforge_send_input` is also stateful: supply exactly one mode per call. Text
input fails explicitly when Ren'Py cannot verify a focused `Input`, so refresh
the screen or focus the field before retrying; a successful response means the
events were queued on the game thread, not that an unrelated screen consumed
them.

`renforge_game_state` is read-only. Its optional `include` list accepts only
`metrics` and `audio`; an unknown value is rejected so a typo cannot silently
change the response. Metrics report `render_time_ms`, an FPS estimate,
`image_cache_size`, and logical/physical window sizes. Audio reports every
registered channel with its playing filename, volume, and pause state when
Ren'Py exposes them.

`renforge_inspect_screen` is read-only and reports `active=false` clearly when
the requested screen is not shown. There is intentionally no separate style
tool yet: use `renforge_eval` as the controlled style-introspection escape
hatch when the active screen's resolved style needs investigation. Treat
`renforge_eval` as arbitrary Python execution and use it only on a trusted
local project. When `RENFORGE_POLICY=enforce`, `renforge_eval`, destructive
`renforge_control` / `renforge_saves` actions, and matching
`renforge_run_scenario` steps are denied unless `authorize=true` or an
allowlist permits them. See [POLICY.md](POLICY.md) for the operation-level
model, its relationship to MCP `ToolAnnotations`, and the compatibility plan. Launches are not gated: isolation is chosen with `savedir=temporary` (see
[Save isolation](#save-isolation)); without it a launch uses the user's
`savedir=existing` saves, as before.

`renforge_scene_tree` is read-mostly: it never changes game state, but `save_as`
writes a JSON snapshot under `<project>/.renforge/scenes/` for later diffing.
`renforge_measure` is read-only. Requesting `include=["style"]` on
`renforge_scene_tree` is the structured alternative to the `renforge_eval` style
escape hatch above.

### Write receipts

Mutating tools that can enumerate their outputs report a write receipt:
`files_touched` lists the files or directories written, and cleanup tools also
return `files_deleted`. A cleanup that fails part-way still lists the paths that
are actually gone, and `failed` names the resource it could not finish. Paths inside the project are project-relative POSIX
(for example `game/screens.rpy`, `game/tl/french`, or `dialogue.txt`); paths
outside the project (an external build destination or Ren'Py's savedir) stay
absolute. A tool that cannot enumerate its outputs — `renforge_launch`, lint
analysis, a failed build or translation, or a build that used Ren'Py's default
destination because no `destination` was passed — omits the key instead of
returning an empty list, so an empty list always means "wrote nothing". The
journal's `files_touched_recorded` flag tells those two cases apart without
having to remember which tools are which.
`renforge_saves` additionally labels the external savedir with `savedir`.
`renforge_saves(action="import")` lists each slot file it copied into the
session savedir (absolute paths), including on `SAVE_IMPORT_FAILED`, where it
names what was already written; a refused or failed import that wrote nothing
returns an empty list.
Because that directory is outside the project, its receipt path is absolute and
can contain the user's home directory; the journal is 0600 and project-local.

Each `.renforge/activity.jsonl` entry carries `files_touched_recorded` and
`files_deleted_recorded` (true only when the result supplied a non-null
explicit list) plus `files_touched_truncated` (true when only a compact list is
stored). Entries keep at most 32 paths, and a path longer than 512 characters
counts as truncated. On truncation the full lists are spilled to
`files_touched_file` — a 0600 JSON sidecar under `.renforge/activity-files/`
shaped `{"files_touched": [...], "files_deleted": [...]}` with the same path
base rules. Only the newest 200 sidecars and at most 50 MiB are kept; older
ones are pruned after each write, the newest receipt is always kept, and files
that do not match the sidecar name pattern are never touched. If the sidecar
cannot be written safely, the compact entry is
still recorded and `files_touched_file` is omitted. On overflow, verbose params
and result details are dropped first, never the write receipt.

Recommended practices:

- prefer `renforge_game_state_compact` to the full state;
- bound `renforge_scan_project` with `file_glob`, `symbol`, `offset`, and
  `limit`;
- use a copy or branch before generating translations or distributions;
- list the UI before clicking and always pass `frame_id`;
- after a guard error, capture or list the current screen instead of replaying
  the same click.

## Troubleshooting

| Symptom | Likely cause and resolution |
| --- | --- |
| `no running game` | If launch status is `starting`, wait and call `renforge_launch_status` again. Otherwise call `renforge_launch` or start the dashboard with `renforge ui`. |
| No `active_project` | Provide `project_path` explicitly (every tool accepts it), run the server from the game's directory, or select a project in the dashboard. |
| `expected_frame_id guard failed` | The screen changed; call `renforge_list_ui_elements` or `renforge_find_image_on_screen` again. |
| A click lands at the wrong place under WSLg | Reuse the `coordinate_space` returned by visual search. |
| The MCP client cannot open a display | Start `renforge ui --project …`; launch requests are delegated to the display-owning process. |
| An MCP tool is missing | Update RenForge, then restart the MCP session to reload its catalogue. |

## Quick verification

After configuration, ask the agent:

> Call `renforge_info`, inspect my Ren'Py project, then list the visible game
> controls.

A successful response contains the active project, a project summary, and
controls with bounds and a `frame_id`.

## Scripted / non-interactive use

For scripts and CI, call tools through the FastMCP CLI instead of an
interactive MCP client. `--command` starts the stdio server, `--target` names
the tool, `--input-json` passes the arguments as a JSON object, and `--json`
prints FastMCP's result envelope.

The primary install is `uvx renforge@latest serve`, so use the same launcher as
your client config in place of `renforge serve`. If `renforge` is not on
`PATH`, substitute the matching launcher. The `fastmcp` CLI ships with the
`fastmcp` package, a RenForge dependency; install it if the command is not on
your `PATH`.

```bash
fastmcp call --command "renforge serve" --target renforge_info --json
```

`--json` prints FastMCP's envelope, not just the tool payload: `content` (the
result blocks), `is_error`, and `structured_content`. Read the tool payload from
`structured_content`, or from the first text block when it is absent; the
command exits 1 when `is_error` is true.

```bash
fastmcp call --command "renforge serve" --target renforge_inspect_project \
  --input-json '{"project_path": "/path/to/game"}' --json
```

Plain `key=value` tokens are not usable with `--command`: they bind to the
server-spec positional and the call is rejected, so pass arguments with
`--input-json`.

`renforge serve --project /path/to/game` only seeds the `active_project` that
`renforge_info` reports (a dashboard selection wins). It does not supply a
default project for tool calls: most project tools require `project_path`, so
pass it explicitly on every project-scoped call, as in the second example.

Under `RENFORGE_POLICY=enforce`, destructive and open-world calls are denied
unless the arguments include `"authorize": true` in `--input-json`, for example
`--input-json '{"project_path": "/path/to/game", "authorize": true}'`. See
[POLICY.md](POLICY.md). With `RENFORGE_POLICY=off` (the default) the flag is
unnecessary.

A long-lived MCP stdio client is the other documented route. Each
`fastmcp call` starts a fresh server process, so in-process state — including
launch ownership — is not shared between calls; use one stdio session for
multi-step launches that must stay under the same server's control. The
dashboard's `/api/*` endpoints are a UI surface, not a documented scripting API.

`renforge.server.create_app()` is used by the test suite to build the server
in-process, but it is not a declared stable public API and no module-level app
instance is provided; scripts should use the stdio/CLI route.

> **Version note:** These flags were checked against FastMCP 4.0.5.
> `pyproject.toml` only requires `fastmcp>=2.0.0`, so CLI flags may differ on
> other releases; check `fastmcp call --help`.
