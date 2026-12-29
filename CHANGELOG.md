# Changelog

All notable RenForge releases are recorded here. Versions follow semantic
versioning.

## Unreleased

### Added

- `renforge_list_ui_elements` also lists controls outside Ren'Py's focus list:
  inputs, bars, viewports, drags, buttons a modal screen hides, a game's own
  displayables that hold Ren'Py actions, `key "mousedown_1"` bindings, and menu
  entries clipped out of view (`semantic: true`, `bounds: null` with a
  `bounds_reason`). Each element gains `control_id` (a canonical
  `screen/...` id that the UI-element tools also accept), `operations`,
  `source` (`file:line`), `occurrences`, and `click_point` when a click point is
  proven. Existing element ids keep their form. A drawn button with no action
  is listed with `enabled: false`.
- `renforge_scene_tree` reports `input_candidates`: custom displayables that
  handle input themselves, with no inferred action. Controls beyond the
  collector's cap of 400 are counted in `omitted.by_reason.max_controls`, and
  menu entries past it in `omitted.by_reason.max_menu_entries`, with
  `truncated: true`; items past the cap that cannot be read are counted in
  `max_menu_entries_unread` instead of stopping the scan.
- `renforge_observe` returns one compact snapshot of the current interaction:
  `session_id`, `interaction`, `observation_id`, stability, dialogue,
  statement and label, `seen`, screens, controls, chrome, readout, key
  bindings, input candidates, `omitted` discovery limits, lifecycle and
  ending evidence, `game_error`, `forward` (`dismiss`, `wait`, `choose` or
  `none`), and an optional PNG (at most 384 KiB) with its `frame` descriptor;
  a requested PNG that cannot be captured is an error.
- `renforge_select_choice` accepts `interaction`, `session_id` and
  `observation_id` from `renforge_observe`, and refuses a choice on a changed
  game (`stale`) or an unsettled screen (`unstable`).
- `renforge_select_choice` and `renforge_click_element` reply early with
  `{"ok": true, "nested_interaction": true, "command", "note"}` when the action
  opens a nested interaction (a menu screen outside the game menu), with the
  caller's `interaction_id` when one was sent; observe to see it. When the
  action ends, a `nested_action.ended` event (`command`, `ok`, `error`) says
  how; a failure, raised or returned, is also a `bridge.error` event for
  `renforge_get_errors`.
- `renforge_poll_events` reports an `ending` event (`reason:
  "script_return"`) once a root script return reaches the main menu, and a
  `bridge.error` event (`where`, `error` cut to 300 characters), which
  `renforge_get_errors` also returns, when the bridge faults in its
  per-interaction callback; the fault no longer reaches the game, and a fault
  repeated on the following interactions is reported once (again if it
  returns after a clean interaction). A fault while stamping
  screens no longer hides an ending.
- `renforge_click_at` accepts a `renforge_observe` `frame` descriptor as
  `expected_frame_id`: screenshot coordinates then refer to the delivered,
  possibly scaled, image, and a descriptor from another session, of another
  capture size, or missing a field is refused. A descriptor is matched by its
  `frame_id` alone, never by a `sha256` added to it.
- `renforge_act(project_path, observation_id, id, value, screenshot, timeout)`
  acts on one control from an observation (with a `value`: text, a number,
  `{x, y}` for a viewport, or a drop target id), presses a `key/<name>`, or
  just continues, then progresses with bounded native skip to the next
  decision. It returns `action_outcome` (`succeeded`, `refused`, `unknown` or
  `none`), the next observation with `observation_status`, and `progress` with
  `stop` (`choose`, `none`, `unsupported`, `loop`, `end`, `main_menu`,
  `error`, `timeout`, `max_steps`, `exited`, `crash`, `transport_error`,
  `bridge_error` or `cancelled`), `steps`,
  `ending`, and `crossed`, the labels and lines passed (`seen: true` on
  repeats). Refusals: `stale`, `unstable`, `missing`, `disabled`, `covered`,
  `value_required`, `text_required`, `unsupported`, `unsupported_input`,
  `key_or_control`, `no_pointer_target`, and an unknown key. A request that
  times out while the game is busy is asked again while the budget remains.
  A requested screenshot the bridge does not capture leaves the settled text
  observation with `observation_status: "bridge_error"`.
- Bridge commands `act`, `progression` (start, poll or stop a leased native
  skip) and `dismiss_if` (dismiss only while a given line is still current).
- The bridge's `observe` reply carries a running progression's
  `progression` record, and each key binding in an observation's `keys` names
  the `key/<name>` that `renforge_act` sends to fire it (`act`).
- `RENFORGE_VSYNC=on` keeps vsync for launched games, and
  `RENFORGE_TRANSITIONS=on` keeps transitions in sessions with isolated
  preferences.

### Changed

- A failed `renforge_validate` that used zero-byte placeholders for project
  media carries a `hint` to retry with `RENFORGE_SHADOW_MEDIA=copy`.
- Launched games run with vsync off unless `RENFORGE_VSYNC=on` or
  `RENPY_GL_VSYNC` is set, and sessions with isolated preferences start with
  transitions off. The launch default never changes the player's own
  preferences.
- While `renforge_act` progresses, the game's skip preferences, text speed,
  transitions, and `config.skip_delay` (set to 0) are changed and restored
  when it stops, including when the game quits, reloads, or raises an
  exception. The end of `renforge_act`'s own skipping is not reported as a
  `skip.stopped` event. A fault in the bridge's own progression check ends
  the progression with stop `error`, `progress.ok: false` and the fault text
  in `progress.error` (cut to 300 characters), restored the same way, instead
  of reaching the game's error screen; the top-level `ok` is the action's.
- `renforge_observe`'s `forward` hints point at `renforge_act`: no `id` for
  `dismiss` and `wait`, a control `id` or key for `choose`.
- `renforge_poll_events` replies carry `oldest_cursor` and `truncated`, which
  is true when events after `since` already left the bounded buffer. Say
  events carry `say_id` and `seen`.
- The UI tools share one control collector built from Ren'Py's own render and
  focus data. Bounds come from the completed frame, with transforms and
  clipping; `covered` and `clickable` follow the engine's own hit test,
  including modal screens and focus-masked buttons (a masked button's bounds
  are the region a click reaches).
- `renforge_hit_test` names what the engine's hit test reaches: `topmost` is
  null when the point hits nothing, and null with `unlisted_receiver: true`
  when the engine hit a widget the control list does not hold.
- `renforge_hover_element` moves to the point a click would use, and refuses a
  control other controls cover with `UI element has no eligible click` (or
  `UI element has no pointer target`).
- `renforge_get_ui_element_bounds` reports `painted_bounds_source:
  "completed-render-alpha"` (was `rendered-alpha`).
- `renforge_list_choices` lists the entries of the active Ren'Py menu on any
  screen and layer, entries clipped out of view and disabled ones included,
  rather than controls on a screen named `choice`. Only items Ren'Py's own
  menu built count, so a game screen with `items` of its own (an inventory)
  is no menu. Duplicate captions stay distinct.
- `renforge_select_choice` and `renforge_click_element` run a menu entry's or
  key binding's action (`via: "action"`) instead of moving the pointer, so
  clipped entries can be chosen; before running an action on an unsettled
  screen they refuse with `unstable` and the current `observation`. A pointer
  click is not held back on an unsettled screen, except by
  `renforge_select_choice` when the caller passes `interaction`, `session_id`
  or `observation_id`. A control with neither an action to run nor a point to
  click is refused with `UI element has no pointer target`, and
  `renforge_hover_element` refuses one with no bounds either.
  `renforge_click_element` names the control's `action` when it runs one, and
  a quick save, quick load or rollback run this way emits its business event
  as a pointer click does, so `wait_for_effect` resolves. A pointer click
  emits it once the press is delivered, if the point still holds a control
  with that action; a waiting click without an `interaction_id` gets its own,
  and only an event carrying the click's id ends the wait. A click whose
  effect never arrives still replies `ok: true`, with
  `effect_wait.error: "effect_timeout"` and no `effect`.
- `renforge_click_element` clicks a control's proven `click_point` when it
  has one.
- `renforge_select_choice` reports refusals as `ok: false` with an `error`
  (`stale`, `unstable`, `ambiguous choice; provide its listed index` with the
  `matches`, `disabled`, `covered`, `no pointer target`) rather than failing;
  `stale` and `unstable` carry the current `observation`. Text sent with its
  listed `index` picks that entry among entries with the same caption.
- `renforge_list_choices` returns the `observation_id` of the frame it listed
  the choices from, to send with a listed index to `renforge_select_choice`.
- A guarded `renforge_select_choice`, or a `renforge_click_at` with a `frame`
  descriptor in either guard field, sent to a game whose bridge predates those guards (a process
  `renforge_launch` reused) is refused with `GUARD_UNSUPPORTED` before it
  reaches the game; the bridge's `ping` names the guards it checks.
- `renforge_click_element` refuses a control listed as `covered` or with
  `clickable: false` with `UI element has no eligible click` instead of
  clicking through to whatever is on top, and returns `unlisted_receiver:
  true` when the engine hit a widget the control list does not hold.
- Live tools called without a running game return `code: "NO_RUNNING_GAME"`
  (start one with `renforge_launch`), or `GAME_STARTING` while it starts.
- Say events carry the speaker's display name as `who` (for `extend`, the
  speaker it continues), and a line shown twice is recorded twice.
- Autopilot selects a menu entry by its caption, and by its listed index
  when the caption repeats, so entries that share a caption are both
  explored. A caption that another listed control (not a menu entry) shares
  is refused as ambiguous and then selected by its index. An index always
  goes with the `observation_id` of the frame the menu was listed from (now
  in the bridge's `list_menu_choices` reply), so an index a vanished control
  shifted is refused as stale instead of selecting another control; autopilot
  then lists the menu again and retries, up to three attempts. A retry
  compares captions only: a changed caption ends the retries, but an action
  changed behind an unchanged caption is not detected. It ends a run whose
  menu choice is refused, or whose menu changed meanwhile, and reports it in
  `choice_errors`.
- `renforge_send_input` text replaces the focused input's text (a prefilled
  name included) and applies its allow/exclude/length filters; the reply
  carries `replaced: true`, and `text=""` clears the input. Text the input
  refuses returns `text_rejected`, and an error raised by the input's value or
  callback is returned, leaving the input's text as it was.
- `renforge_click_at` accepts fractional coordinates, and a point outside the
  screenshot (`coordinate_space="screenshot"`, also for `renforge_hit_test`
  and `renforge_send_input` scroll) returns `point is outside the screenshot`.
  A click on a game displayable that decides hover while rendering is
  delivered after the pointer has rested on it for 0.1 seconds, and the reply
  comes after the click.

### Fixed

- The dashboard returns its structured 400 for a rejected value nested
  deeper than Python's recursion limit.
- `renforge_lint` now reads Ren'Py 8 lint lines (`game/script.rpy:12 message`,
  with no colon after the line number) and reports their file and line.
  Previously such a line was dropped, unless its text happened to contain
  "error", "warning" or "info", in which case it was reported with no file and
  line 0.
- Shadow lint never deletes a shadow folder it did not create, keeps the lint
  verdict when its cleanup fails, and treats a linked folder under `game/`
  that holds compiled or `_ren.py` scripts as incomplete instead of skipping it.
- Linked-directory scans share one time and entry budget per shadow, and a
  lint whose child process keeps the pipes open keeps its output. A lint that
  times out keeps the stderr written before the timeout message.
- On Windows a `staged` key spelled `Game/...` names the project's `game/` file.
- A running game is never treated as isolated when it reports a relative save
  location or HOME, or uses a `renforge-session-*` folder that is a link or
  (on POSIX) belongs to another user.
- Save listing reads `config.save_directory` only from regular scripts in
  `game/`, and save import stops reading a `slots` list one name past the cap.
- Stop and Live Editor receipts name exactly the files deleted or written,
  including after a failed cleanup and for files under `game/game/`.
- No-follow file operations work under an ancestor folder that can be
  traversed but not listed on systems with `O_PATH` or `O_SEARCH`.
- The activity journal keeps its entries and sidecar in two edge cases, and
  `renforge_launch_status` drops a language-mismatch message once it is fixed.
- Dashboard lint, shadow lint, graph dumps, and the translation and dialogue
  tools no longer rewrite the player's persistent data: each run gets a
  disposable HOME, save location, and `RENPY_MULTIPERSISTENT`.
- Graph inspection loads its dump adapter before Ren'Py 8.3 too: the adapters
  now ship as `.rpe` zips, which every Ren'Py 8 loads.
- Saving a game with the bridge injected no longer fails with "cannot pickle
  '_thread.lock' object".
- A game whose store shadows a builtin or one of the bridge's imports (such as
  `define id = Character(...)`) no longer breaks the bridge. Names Ren'Py
  itself rebinds in the store, such as `eval` and `str`, are still read from
  the store.
- Start, Back, Quit, Load, Main Menu, and End Replay buttons clicked through
  `renforge_click_element` or `renforge_click_at`, and
  `renforge_saves(action="load")` on Ren'Py 8.0 and 8.1, reach the engine
  instead of reporting an error.
- The bridge starts on Ren'Py 8.0 and records dialogue on 8.0-8.2.
- The dashboard answers malformed requests with a 400 naming the field
  instead of acting on a coerced value: a boolean, non-numeric or
  out-of-range launch `timeout` (a huge integer was a 500), an unknown
  `display`/`audio` (a typo fetched the SDK before failing), a missing,
  blank or whitespace-only `expr`, a set-var `name` that is not a Python
  identifier or is a keyword, a screenshot size that is not a non-negative integer, a
  choice `index` that is not a non-negative integer or a blank choice
  `text` alone (which matched every choice; beside a valid `index` it is
  ignored), and an unknown control action. `/api/warp` and
  `/api/screenshot` no longer coerce their input: they refuse a `null`,
  empty or non-string `version`/`display`/`audio`, a non-boolean
  `cleanup_on_stop` (`"false"` became true), a numeric-string `timeout`,
  and a `null`, string, float or boolean size, with the same checks as
  `/api/live/launch`. A launch `timeout` of zero or less means the default
  deadline, as for `renforge_launch`, and `{"warp": ""}` on
  `/api/live/launch` no longer restarts the running game.
- `renforge_set_var` refuses a name that is not a Python identifier or is
  a keyword. The bridge stored `""`, a dotted name or `class` under that
  literal name, changed nothing the game reads, and reported success. Its
  schema and the scenario `set` step's declare the rule. A scenario `set`
  step now fails when a write is refused, and writes nothing when any of
  its names is refused; an `advance` step fails on a count outside its
  schema (`"3"`, `0`, `2.9`) or an object with a key other than `count`
  instead of advancing once.
- A launch with `display="none"` is refused with `DISPLAY_UNAVAILABLE` also
  when a running game would be reused; before, only a fresh launch refused
  it, and reuse reported success. The dashboard refuses it up front with
  `launch_display_invalid`.
- Every error code the dashboard server returns has a dashboard message,
  in English and Chinese: 11 existing codes showed the generic "Unexpected
  error", and the 5 codes added above have messages too.
- Project scans no longer follow links out of an untrusted game folder.
  A scan follows a symlink or junction under `game/` only when its target
  resolves inside `game/` and, for a file, its name ends in `.rpy`; every
  other link, and a `game/` that resolves outside the project, to the
  project folder itself or into its `.renforge` state, is skipped.
  This holds for `renforge_scan_project`, `renforge_assets`,
  `renforge_find_references`, `renforge_languages`, the save-folder lookup
  behind `list_user` and `import`, and the dashboard's script list, story
  map, file view and translation strings. `renforge_assets` reads no
  asset, so it lists a linked asset under its link name when the link
  leads to a file inside `game/`, whatever its name; it reports a refused
  `game/` as not scanned rather than missing. `renforge_find_references`
  returned whole lines of the file a linked `.rpy` pointed to. A link from
  `game/` to a script elsewhere in the project, such as a shared folder, is
  no longer read either, so its labels are not found and jumps to them
  show as unresolved; the file view no longer serves an in-`game/` link
  to a file that is not a script. Dangling and looping links are left out of the scan results,
  and each folder is walked once (under its own path when it is also
  reachable without a link), so links cannot multiply a scan's work. The
  junction check is RenForge's own: `os.walk` and pathlib may enter a
  junction, depending on the Python version. Project readers open files
  through directory handles so a replacement link cannot redirect a read.
  Windows scans can list OneDrive placeholders, but reading a script
  requires a local path free of reparse points after resolving links.
  The scans also list only names ending in lower-case
  `.rpy`, as Ren'Py loads them (pathlib's glob matched `Other.RPY` on
  Windows).
- The dashboard story map is rebuilt when `game/`, or a script link in it,
  is pointed at other files of the same size and modification time; it
  showed the previous scripts and labels.
- A `save` or `load` slot that is a path rather than a slot name (absolute,
  with a drive, a `/` or `\` separator, a NUL, a `:` (on Windows
  `page:name` writes a stream of the file `page`), or `.`/`..`) is refused with
  `SAVE_SLOT_INVALID` before the game is asked, by `renforge_saves` and by
  the bridge itself; a scenario `save` or `load` step fails with the same
  message before the request. Ren'Py joins the slot onto its
  save folder, so such a slot read or wrote any folder, the player's own
  saves included.
- `renforge_generate_translations`, `renforge_translation_stats` and
  `renforge_export_dialogue` refuse a `language` that is not a Ren'Py
  language name with `LANGUAGE_INVALID` before looking up an SDK or running
  Ren'Py, which joins
  it into `game/tl/<language>/` unchecked, so `../..` wrote translation
  files outside the project. The dashboard's translation routes refuse it
  with `translation_language_invalid`, and `renforge_languages` no longer
  lists a `game/tl/` folder with such a name.

## [0.7.6] - 2026-11-18

### Added

- Opt-in launch isolation for `renforge_launch`, `renforge_jump`,
  `renforge_new_game`, and dashboard launches. Pass `savedir=temporary`, or
  set `RENFORGE_ISOLATION=temporary` for every launch of a server; launches
  that don't pass `savedir`, `home`, `persistent` or `preferences` use the
  game's normal saves, as before. An isolated session gets a disposable save
  directory (native `--savedir` plus `RENFORGE_SAVEDIR` /
  `RENPY_PATH_TO_SAVES` / `RENPY_MULTIPERSISTENT`), a private HOME/XDG/temp
  tree (new `home` knob), empty persistent data, and reset preferences (new
  `preferences` knob). Ready payloads include `session_id` and an
  `isolation` object so an agent can see the mode. A launch is refused with
  `SESSION_ISOLATION_MISMATCH` rather than handed a running game that uses
  the user's saves or HOME where the launch isolates them (each checked
  separately), including one started elsewhere (another RenForge process or
  the dashboard). An external game's HOME counts as isolated only when it
  reports one inside a RenForge session root, and its saves only when every
  active save location it reports is inside one; anything else, including a
  bridge that cannot report them, counts as the user's. A reused external
  game's ready and status payloads carry what it reported as `isolation`. A
  launch whose state modes a fresh launch would reject (`empty` without
  `savedir=temporary`) fails with `LAUNCH_STATE_MODE_CONFLICT` before reuse.
  A `renforge_jump`, `renforge_new_game` or dashboard Warp relaunch whose
  isolation knobs are all omitted or `auto` keeps the saves and HOME
  isolation of the game it replaces (resolved by the process that owns the
  game, unless this server's `RENFORGE_ISOLATION=temporary` already isolates
  it); it gets a fresh session, so imported slots are not carried over.
  Mode tokens (`auto`, `existing`, `default`, `temporary`, `empty`) are
  matched case-insensitively, so `savedir=Temporary` isolates instead of
  creating a folder of that name. This is application-layer isolation, not
  an OS sandbox. (#125)
- `renforge_saves` gains `list_user` (observational host listing) and
  `import` (copy selected host slots into the savedir of a session launched
  with `savedir=temporary`, never into a `savedir=<path>` folder; never
  bind-mounts the user tree). `list_user` filters by `pattern`, a glob
  matched against the whole slot name; `import` selects by name, by
  `pattern`, or both; `list` keeps its `regexp`, which Ren'Py applies.
  `pattern` and each slot name are capped at 256 characters and `slots` at
  1000 names (`SAVE_IMPORT_INVALID`, checked before anything is listed).
  Both read only the folder that the game's `config.save_directory` names
  directly under the Ren'Py save root, plus a `game/saves` inside the
  project; they open the game's scripts without following links or
  blocking, skip one over 4 MiB, and list before an import holds the
  session, so a stop never waits on a listing. A save folder swapped for a
  link lists nothing, and `list_user` writes nothing, not even `.renforge`.
  Import resolves none of the session's own folders, so a session root or
  savedir swapped for a link is refused with `SAVE_IMPORT_FAILED` instead of
  followed, and never recreates a stopped session's folders. On every
  platform, folders are listed and slot files read and copied at handles
  that do not follow links or junctions. A slot file import will not copy
  (a link, a FIFO or other non-regular file, one over the size cap, or an
  unreadable one), or a slot whose host folder was swapped for a link, is
  listed in `refused` with a reason, never dropped; a slot counts as
  imported only when its save file was copied, and an import that copied
  nothing fails with `NO_MATCHING_SAVE_SLOTS`.
  Import returns a `files_touched` write receipt (absolute paths of the
  copied files, also on `SAVE_IMPORT_FAILED`). Its other codes are
  `NO_ISOLATED_SESSION`, `SAVE_IMPORT_NOT_ISOLATED` and
  `PROJECT_PATH_UNAVAILABLE`. A stop waits for an import in progress, and an
  import never starts on a stopped session or one whose game has exited.
  Copied slots are removed with a temporary savedir on stop, unless
  `cleanup_on_stop=false` or the cleanup fails. A failed save rescan is
  reported as `rescan_error` instead of leaving a stale slot list
  unexplained. (#125)
- `renforge_saves(action="import")` reaches an isolated session that the
  dashboard launched: the request goes to the dashboard that owns the
  session (new token-checked `POST /api/live/saves/import`), and that
  dashboard's answer, code and shape included, is final; only an unreachable
  dashboard gives `DASHBOARD_REQUEST_FAILED`. The MCP side waits up to 300 s
  for a delegated import (launch and stop keep 45 s). (#125)
- `language` composes with isolation. The "changed the stored preference"
  warning follows the resolved save directory, so an isolated launch (or
  `RENFORGE_ISOLATION=temporary`) does not raise it, and
  `SESSION_ISOLATION_MISMATCH` reports `requested_language` and
  `language_applied: false` like `SESSION_MODE_MISMATCH`. Dashboard launches
  keep forwarding `language`, now together with the isolation options. (#125)

### Changed

- `savedir=temporary` and `savedir=<path>` now pass native `--savedir` and
  keep a single save location (no `game/saves` or `config.extra_savedirs`).
  With `savedir=temporary`, persistent and preferences default to empty,
  and `persistent=existing` means the selected save directory's own state,
  not the player's. `savedir=<path>` also sets `RENPY_PATH_TO_SAVES` and
  `RENPY_MULTIPERSISTENT=<path>/multipersistent`, which it creates. In 0.7.5
  `savedir=temporary` only set `RENFORGE_SAVEDIR`, and `persistent` defaulted
  to `existing`. (#125)
- The `savedir` and `persistent` schema defaults are now `auto` (they were
  `""` and `existing`); with isolation off they resolve exactly as before. (#125)
- Dashboard launch and Warp validate the isolation options: `persistent`
  and `preferences` must be `auto`, `existing` or `empty` (HTTP 400
  `launch_persistent_invalid` / `launch_preferences_invalid`, which now also
  rejects `copy` and `fixture`), `home` must be a string
  (`launch_home_invalid`), and a combination a launch would refuse is a 400
  `launch_state_mode_conflict`. (#125)
- Breaking: `persistent` no longer accepts `copy` or `fixture` (they only set
  an environment marker and copied or loaded nothing); the tool schema
  rejects them, launches return `LAUNCH_STATE_MODE_CONFLICT`, and the
  dashboard answers 400 `launch_persistent_invalid`. Use
  `renforge_saves(action="import")` to bring in real slots. `persistent=empty`
  (like `preferences=empty`) now requires `savedir=temporary`: it selects a
  fresh temporary location and never deletes files, where before it unlinked
  `persistent` in whatever save location the game used. (#125)

### Fixed

### Thanks

- Thanks to @Aaron-Fine for #125.

## [0.7.5] - 2026-11-14

### Added

- Public `renforge_validate` tool: lint a clean shadow copy with optional staged
  text, measured quotas, skipped linked directories, an explicit Ren'Py
  `version`, and the resolved `sdk_version` in the result. (#107, #118)

### Changed

- Shadow lint (validation and editor commit/undo) plans the tree before copying,
  reports quota breaches with measured totals including staged changes and the
  largest contributor, skips linked directories with a recorded reason, and
  mirrors media files as zero-byte placeholders so asset-heavy projects fit the
  default byte quota. (#106, #118)

### Fixed

- `renforge_validate` refuses to report success on reported lint errors,
  timeouts, or truncated transcripts. The lenient editor commit/undo gate still
  fails on timeouts and treats a long transcript as diagnostic; set
  `RENFORGE_SHADOW_STRICT_LINT=1` to make reported lint errors and truncation
  block that gate too. A validation exception marks the editor transaction
  failed. (#106, #107, #118)

### Thanks

- Thanks to @AxelBeary for #118.

## [0.7.4] - 2026-11-12

### Added

- `renforge_launch(language=...)` sets `RENPY_LANGUAGE` for a fresh game
  process. Results report `language_applied` (`true`/`false`, or `null` when the
  bridge does not report a language) and a `warning` when the default savedir
  lets the preference persist. (#112, #121)
- Activity log write receipts: mutating tools report `files_touched` /
  `files_deleted`, `stop` lists the paths it removed, and path lists too large
  for the journal spill to 0600 sidecars capped at the newest 200. (#104, #116)
- Live Editor: `renforge_editor(action="save", dry_run=true)` previews a
  unified source diff without writing files, reloading, or creating a
  transaction. Older bridges fail closed with `DRY_RUN_UNSUPPORTED`. (#119)
- Live Editor: optional `RENFORGE_ALLOW_PATHS` narrows saves and undo to
  game-relative POSIX glob patterns. Out-of-scope targets and invalid patterns
  are refused before a transaction is written. (#120)

### Changed

- `renforge_scene_tree(include=["overflow"])`: dropped the `clipped` alias
  (it duplicated `overflow`), added per-axis `overflow_axes` and `wrapped`
  values, and now reports `overflow` only for actual vertical clipping.
  Horizontal wrapping is reported in `overflow_axes.x` / `wrapped.x`, not as
  overflow. Verdicts also cover text inside `button` and `input` nodes, and
  `include=["style"]` now includes integer `xmaximum`/`ymaximum`.
  (#105, #108, #117)
- MCP documentation covers scripted and non-interactive tool calls through
  the FastMCP CLI, JSON arguments and results, explicit project selection,
  policy authorization, and session ownership. (#122)

### Fixed

- A failed launch no longer reports `language_applied: true` just because the
  requested language was already active in another session. (#112, #121)
- Live Editor Save keeps polling after `reload_script` resets the bridge
  connection, instead of failing the status read with "Connection reset by
  peer". (#123)
- Bridge reload poll deadline test uses a virtual clock instead of the OS
  timer, avoiding flaky failures on Windows. (#124)

### Thanks

- Thanks to @AxelBeary for #116, #117, #119, #120, #121 and #122.

## [0.7.3] - 2026-10-07

### Added

- Public MCP tool `renforge_editor` (`status` / `select` / `save`) so agents
  can drive the Live Editor without private `editor_task0_*` handlers.
  Catalog 54 → 55. (#102)
- Live Editor: select and move a literal one-line `add` or decorative `frame`
  that has a single authored `id` and integer `xpos`/`ypos`, using scene-walk
  hit-testing. Overlapping non-focusable hits stay locked (`AMBIGUOUS_HIT`).
  (#103)
- Live Editor: unlock move and Save for the standard namebox (`say.who`) via
  `gui.name_xpos` / `gui.name_ypos`, on the same style-position path as
  `say.what`. Save writes `gui.rpy` only. (#101)

### Fixed

- Keep `say.who` locked unless the speaker name is nested in the namebox
  window; a matching global `style namebox` does not unlock it. Preview
  applies position to `id "namebox"`, and the live poll survives wrapped
  bridge drops. (#101)
- Reject conditional `xpos`/`ypos` on literal `add` and decorative `frame`
  so Save cannot rewrite one branch of an expression. (#103)
- Drop nested child `add`/`frame` hit candidates regardless of scene-walk
  order. Measurement continues through position-only `Transform` wrappers
  and still stops on rotate, zoom, or crop. (#103)

## [0.7.2] - 2026-09-08

### Added

- Every pull request now runs the broad Ren'Py 8.5.3 SDK integration suite on
  Linux/Xvfb, with SDK caching and diagnostic artifacts.

### Changed

- Autopilot now identifies choices from active Ren'Py menu `items`, including
  custom-named and one-item menus, without inferring narrative intent from
  arbitrary focusable screen controls. The public `list_choices()` contract is
  unchanged.

### Fixed

- Register the live `say.what` suite in the nightly Live editor runner so the
  gate no longer fails with an unlisted suite.
- Recover task0 coordinator echo by `request_id` after the overlay periodic
  drain race so `test_editor_task0_live` no longer flakes with `coordinator
  result never applied`.

### Thanks

- Thanks to [Aaron Fine](https://github.com/Aaron-Fine) for #98: Ren'Py 8.5.3
  engine-integration CI on pull requests and Autopilot menu discovery from
  active Ren'Py `items`.

## [0.7.1] - 2026-08-17

### Added

- Operation-level runtime policy for `renforge_control`, `renforge_saves`,
  `renforge_eval`, and `renforge_run_scenario`. Default remains
  `RENFORGE_POLICY=off` (classify and record, never deny). `enforce` mode
  blocks destructive and open-world operations unless `authorize=true` or an
  allowlist permits them. See [docs/POLICY.md](docs/POLICY.md).

### Changed

- Graph inspection no longer rewrites `renpy/dump.py` inside a discovered or
  cached Ren'Py SDK. `compile --json-dump` injects an isolated `.rpe.py`
  adapter via `RENPY_SEARCHPATH` so Node-keyed `script.namemap` labels
  (Ren'Py 8.4.1+ / 8.5.x) are emitted without mutating shared or read-only
  SDK files. The adapter still normalizes Node keys when upstream `dump.py`
  already unwraps them; string-keyed namemaps stay unchanged. See
  [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
- MCP tool registration is split into domain modules under
  `src/renforge/tool_registration/`. `server.py` only bootstraps the app;
  wrappers, contract metadata, and fail-closed registration live next to each
  other by domain. The public 54-tool MCP API is unchanged.

### Fixed

- Dismiss `say` / `nvl` / `bubble` / `choice` immediately on editor jump so a
  pending hide transition cannot raise `TypeError: missing a required
  argument: 'who'`.

## [0.7.0] - 2026-08-11

### Added

- **Live Editor (headline capability).** Launch with the in-game visual editor
  **enabled by default** (`renforge_launch`): select controls from the canvas
  or scene tree, inspect editable vs locked targets, preview layout changes at
  runtime, and **Save** source-safe edits to guarded `.rpy` files. Locked and
  unsupported targets remain inspectable with clear reasons. Public guide:
  [docs/LIVE_EDITOR.md](docs/LIVE_EDITOR.md). `renforge_info` /
  `renforge_context` advertise a structured `live_editor` capability
  (default-on, launch tool, agent workflow) so agents discover the feature
  without private `editor_task0_*` handlers.
- **Scene perception suite for non-multimodal agents.** `renforge_scene_tree`
  reports the whole frame as structured, logical-coordinate nodes — every layer
  displayable, focusable control, and (unlike `renforge_list_ui_elements`)
  non-focusable text — each with `id`, `type`, `bounds`, `center`, `zorder`,
  and `screen`, plus an `omitted` completeness hint so an agent can widen its
  view precisely. `detail` (`semantic`/`layout`/`raw`), `layers`, `types`,
  `screen`, and `ids` scope the result; `include=["color","style","overflow"]`
  adds composited pixel colour, declared style, and best-effort text overflow;
  `format="wireframe"` renders an ASCII map; `save_as`/`diff_against` persist
  and structurally diff scene snapshots under `<project>/.renforge/scenes/`.
- `renforge_measure` computes pixel relationships between scene nodes (by `id`)
  or literal bounds without vision: `align`, `gap`, `distribute`, `center`,
  `overlap`, `fit`, and WCAG `contrast`. Returns logical-pixel deltas and, when
  a `tolerance` is given, a `pass` verdict.
- Complete Simplified Chinese (`zh-CN`) coverage for the dashboard, including
  localized runtime status messages, project-browser roots, and Story Map node
  types.

### Changed

- Dashboard bundles are now generated once by CI and release workflows, remain
  untracked in Git, and are validated inside both wheels and source archives.
  PyPI and `uvx` users continue to receive a ready-to-run dashboard without
  needing Node.js.

### Fixed

- Conflict-preserving source publication: commits and rollbacks exchange source
  files with an atomic CAS primitive, retain original/staged/displaced evidence
  on conflict, and never fall back to unconditional overwrite.
- Private bridge and artifact lifecycle: schema-3 ownership manifests, authenticated
  quit, deferred teardown with `SHUTDOWN_INCOMPLETE`, and dashboard/direct launch
  as a single lifecycle owner.
- Live editor interactions: status codes with localized HUD text, clear-selection,
  intent-based unsaved counts, effective inspector properties, structural z-order
  mutex, responsive layout metrics, tree truncation, and shipped editor assets.
- Bridge readiness is now published only after the listener accepts connections,
  eliminating a startup race that could surface as intermittent connection refusals.
- `renforge_launch` keeps the Live Editor enabled by default while honoring an
  explicit `editor=false` opt-out across dashboard and direct launch paths.
- Live Editor tree selection now highlights only the exact runtime representation;
  live-proof runners preserve structured reload codes and target focusable button
  padding when validating locks, eliminating false failures in the 21-suite gate.
- The working-tree Live Editor launcher now reads and atomically restamps schema-3
  artifact manifests instead of the removed editor-session manifest.
- Windows TEMP dashboard discovery now uses a process-stable user digest, and
  Windows source CAS fails closed if `ReplaceFileW` is unavailable.
- The `test` extra now installs `httpx2>=2.0.0`, the client backend required by
  current Starlette `TestClient`, instead of falling back to deprecated `httpx`
  compatibility and emitting `StarletteDeprecationWarning`.
- Missing dashboard assets now return a stable, actionable HTTP 503 response
  instead of a generic 404.

### Thanks

- Thanks to [@AxelBeary](https://github.com/AxelBeary) for the complete
  Simplified Chinese dashboard translation and the related i18n fixes.

## [0.6.6] - 2026-07-24

### Fixed

- Pointer operations now use one shared bridge input layer. Native hover prefers
  `renpy.set_mouse_pos(..., duration=0)`, clicks synchronously deliver balanced
  test-marked mouse-button events to the focused displayable, and fallbacks always
  release `testmouse` state so physical input immediately reclaims hover control.
- Runtime discovery now prefers validated project-local Ren'Py SDKs and safely
  falls back to compatible managed SDKs with locked, atomic cache repair.
- Concurrent RenForge servers now isolate bridge ownership per project,
  preserve dashboard-owned sessions, and retain locks through incomplete
  teardown so one launch cannot overwrite another session's artifacts.

## [0.6.5] - 2026-07-21

### Fixed

- Long Windows startups no longer outlive the MCP request budget.
  `renforge_launch` returns `status="starting"` after at most 20 seconds while
  startup continues in the background; `renforge_launch_status` reports the
  final state, `renforge_stop` cancels an in-progress launch cleanly, and a
  competing launch returns `LAUNCH_IN_PROGRESS` instead of dropping its parameters.

## [0.6.4] - 2026-07-20

### Fixed

- `launch_with_bridge` no longer returns prematurely when `ping()` returns
  `{"error": "timeout_waiting_for_main_thread"}`. On Windows or during heavy asset
  loading / script compilation, Ren'Py can take 30–40s before `periodic_callbacks`
  starts draining on the main thread. Previously `client.ping()` returned the dict without
  raising, causing `launcher.py` to declare the session `ready` prematurely while the
  game was still in `init python`. Subsequent MCP tool calls then timed out or failed.
  `launch_with_bridge` now strictly verifies `reply.get("pong") is True` and retries
  until Ren'Py reaches its main interaction loop, with default `startup_timeout`
  increased from 60s to 90s.

## [0.6.3] - 2026-07-20

### Fixed

- Bridge listener no longer dies with `NameError: name 'socket' is not
  defined` after `renpy.reload_script()`. The listener thread survives a
  script reload, but the reload wipes the Ren'Py store — the `__globals__`
  of `init python:` functions — so the bare `except socket.timeout:` in the
  accept loop raised `NameError` on the next 0.5s timeout and silently
  killed the thread. The game kept running with a dead bridge until the
  process was eventually closed. The listener and its helpers now use
  function-local imports (read from `sys.modules`, which reload never
  touches), and the accept loop also tolerates non-timeout `OSError`.

## [0.6.2] - 2026-07-19

### Fixed

- Ren'Py **8.5** support: read button/choice labels via `_tts_all(raw=False)`
  (8.5 made `raw` required; the old no-arg call failed open and blanked every
  control label, breaking choice selection and autopilot).
- Repair Ren'Py 8.5 `--json-dump` label emission when discovering/installing an
  SDK: unwrap Node-keyed `script.namemap` entries that upstream `dump.py` still
  filters with `isinstance(name, str)`.

### Changed

- Default pinned Ren'Py SDK is now **8.5.3** (was 8.3.7).

## [0.6.1] - 2026-07-19

### Changed

- Public-launch polish: install-first README with light/dark dashboard
  screenshots, architecture and client-config details moved to `docs/`,
  English-only dashboard labels.
- Published to the official MCP Registry (`io.github.alex-jordan547/renforge`):
  `server.json` manifest and PyPI ownership marker.

## [0.6.0] - 2026-07-16

### Added

- Compact live-state profiles (`minimal` / `interaction` / `debug` / `full`) with
  serialization limits on `renforge_wait_until` and `renforge_game_state_compact`.
- `renforge_launch` strategies: `display=auto`, `audio=auto`, structured launch
  errors (`code` / `phase` / `suggested_fix`), and `savedir=temporary` isolation.
- `renforge_hit_test` for interactive focus-stack inspection; UI elements now
  report `action`, `zorder`, `covered`, `clickable`, and logical coordinates.
- `renforge_run_scenario` to batch set/click/wait/assert steps with automatic
  failure diagnostics.
- Structured business events (`quick_save.completed`, `quick_load.completed`,
  `skip.started`/`skip.stopped`, `auto.changed`/`auto.advanced`,
  `rollback.completed`) with `correlation_id` / `interaction_id`.
- `wait_for_effect` on `renforge_control` and `renforge_click_element` to block
  until the matching business event is observed.

### Changed

- `renforge_wait_until` returns a compact interaction-profile state by default
  and a structured `matched` object (`type` + `value`).
- Clicks report the element that actually received the event (`received_by`)
  when another control covers the target.
- Bridge `poll_events` entries include `timestamp` and optional
  `correlation_id` for attribution.

### Fixed

- Translation estimation discards pixels shifted outside the search region
  instead of wrapping them around the opposite edge.
- Live save/load verification now enforces the documented `restored_label`
  response contract.

## [0.5.0] - 2026-07-13

### Added

- Added `renforge_hover_element` to move the pointer over visible controls
  without clicking, with stale-frame protection.
- Added `renforge_capture_screenshot` for reusable named PNG captures and
  `renforge_estimate_translation` for measuring visual movement between them.
- Added `renforge_get_ui_element_bounds` to report focus bounds and the
  alpha-painted bounds of the active `ImageButton` state.

### Changed

- ImageButton hover now dispatches Ren'Py's focus mouse handler before
  restarting the interaction, so hover state updates reliably without a player
  interaction loop.

## [0.4.1] - 2026-07-13

### Added

- `renforge_info`/`renforge_context` now resolve `active_project` without the
  dashboard: they fall back to the `serve --project` default, then to a Ren'Py
  project auto-detected from the current directory, and report the winning
  source in a new `project_source` field. When nothing matches, the payload
  carries an explicit `hint` so agents pass `project_path` directly instead of
  stalling.

### Changed

- `renforge_screenshot` accepts a single `width` or `height` and derives the
  other dimension from the game's aspect ratio (previously both were required
  together).

## [0.4.0] - 2026-07-12

### Added

- Added grouped runtime controls through `renforge_control`, including hot
  script reload, rollback, quicksave/quickload, skip, auto-forward, and menu
  actions.
- Added named save slots with `renforge_saves` and grouped text, key, and scroll
  input with `renforge_send_input`.
- Added `renforge_get_errors` for recent bridge exceptions and bounded crash-file
  diagnostics, plus `renforge_wait_until` for bounded label, screen, or expression
  waits.
- Added `renforge_inspect_screen` for active screen scope and argument
  introspection.

### Changed

- Extended `renforge_game_state` with opt-in `include=["metrics", "audio"]`
  sections while preserving its default response shape.
- Expanded the README and MCP reference with the complete edit, hot-reload,
  save, branch, and diagnostics workflow.

## [0.3.0] - 2026-07-10

- Added pixel-perfect screenshot, displayable measurement, live positioning,
  and screenshot-diff tools.
