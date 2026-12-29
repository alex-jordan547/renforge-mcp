"""Autopilot: replay a Ren'Py story to explore menus and report outcomes.

Each run launches the game fresh and replays a fixed prefix of earlier menu
selections. At the next new menu, Autopilot selects the first choice and queues
the remaining choices as prefixes for later runs. It collects label and dialogue
events after every interaction, records bridge exceptions as crashes, and stops
a run when a story label repeats, the step limit is reached, or the bridge
refuses a choice (reported in ``choice_errors``).

The bridge derives the current story choices from the active menu screen's
``items`` scope and maps actionable item captions to visible controls. This is
the data Ren'Py supplies to standard, custom-named, NVL, and one-item menu
screens. Other ``call_screen`` interactions that do not expose menu ``items``
are not currently explored automatically.

Ren'Py menu screens: https://www.renpy.org/doc/html/menus.html#menu-arguments
"""

from __future__ import annotations

import json
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .bridge.launcher import launch_with_bridge
from .project import RenpyProject
from .scanner import scan_project
from .sdk import RenpySdk


def _story_labels(project_path: str | Path) -> set[str]:
    # Labels authored in the project, excluding Ren'Py-internal (underscore) ones.
    index = scan_project(str(project_path))
    return {label["name"] for label in index.get("labels", []) if not label["name"].startswith("_")}


# A selection the bridge refuses as stale or unstable is listed again and
# retried this many times in all before the run gives up on the menu.
_SELECT_ATTEMPTS = 3


def _menu_listing(client) -> tuple[list[dict], str | None]:
    """The active story-menu controls, in bridge display order, and the
    ``observation_id`` of the frame they were listed from."""
    # TODO: Add an opt-in game-specific adapter hook for custom call_screen
    # interactions that do not expose Ren'Py menu items. Do not infer narrative
    # intent from control count or screen names.
    info = client.list_menu_choices_info()
    choices = [
        choice
        for choice in info.get("choices") or ()
        if isinstance(choice, dict) and choice.get("text")
    ]
    observation_id = info.get("observation_id")
    return choices, observation_id if isinstance(observation_id, str) and observation_id else None


def _select_listed(client, choice: dict, choices: list[dict], observation_id: str | None) -> Any:
    """Select *choice* from the menu listing *choices*.

    A caption no other menu entry shares goes alone: the bridge finds its
    entry by text, even after a control that went away shifted the indexes,
    so it needs no frame guard; many menus (a timed choice's repeating timer,
    a looping button animation) change their frame on every read and would
    always be refused as stale. The bridge matches text among every listed
    control, so a non-menu control with the same caption makes it
    ambiguous; only then, or when the caption repeats among the entries,
    does the listed index pick, and the listing's ``observation_id`` goes
    with it, so the bridge refuses an index from a changed frame instead of
    selecting whatever now holds it.
    """
    text = choice["text"]
    index = choice.get("index")
    has_index = isinstance(index, int) and not isinstance(index, bool)
    caption = str(text).casefold()
    repeated = sum(1 for item in choices if str(item.get("text")).casefold() == caption) > 1
    if not repeated or not has_index:
        reply = client.select_choice(text=text)
        ambiguous = (isinstance(reply, dict) and reply.get("ok") is False
                     and str(reply.get("error") or "").startswith("ambiguous"))
        if not (ambiguous and has_index and observation_id is not None):
            return reply
    request: dict[str, Any] = {"text": text, "index": index}
    if observation_id is not None:
        request["observation_id"] = observation_id
    return client.select_choice(**request)


def autopilot(
    sdk: RenpySdk,
    project: RenpyProject,
    *,
    max_runs: int = 16,
    max_steps: int = 60,
    settle: float = 0.4,
    startup_timeout: float = 90.0,
    progress_callback: Callable[[dict], None] | None = None,
) -> dict[str, Any]:
    """Explore the game and return a coverage/crash report.

    After each run a partial report is written to
    ``<project>/.renforge/autopilot.json`` and passed to ``progress_callback``
    (if given), so long explorations can be followed incrementally.
    """
    total_labels = _story_labels(project.root)

    reached: set[str] = set()
    dialogue: set[str] = set()
    crashes: list[dict] = []
    choice_errors: list[dict] = []
    choices_explored = 0

    frontier: deque[list[int]] = deque([[]])
    seen_prefixes: set[tuple[int, ...]] = set()
    runs = 0

    progress_path = project.cache_dir / "autopilot.json"

    def _report(done: bool) -> dict[str, Any]:
        covered = sorted(total_labels & reached)
        return {
            "ok": True,
            "done": done,
            "runs": runs,
            "runs_pending": len(frontier),
            "labels_total": len(total_labels),
            "labels_reached": sorted(reached),
            "labels_covered": covered,
            "labels_unreached": sorted(total_labels - reached),
            "coverage": round(len(covered) / len(total_labels), 3) if total_labels else 1.0,
            "dialogue_lines": len(dialogue),
            "choices_explored": choices_explored,
            "crashes": crashes,
            "choice_errors": choice_errors,
        }

    def _emit(done: bool) -> None:
        report = _report(done)
        try:
            progress_path.write_text(json.dumps(report), encoding="utf-8")
        except OSError:
            pass
        if progress_callback is not None:
            try:
                progress_callback(report)
            except Exception:
                pass

    def _drain(client, cursor: int, run_labels: list[str]) -> int:
        events = client.poll_events(since=cursor)
        for event in events["events"]:
            kind = event.get("type")
            if kind == "label":
                name = event.get("label")
                if name and not name.startswith("_"):
                    reached.add(name)
                    run_labels.append(name)
            elif kind == "say":
                dialogue.add(event.get("what"))
            elif kind == "exception":
                crashes.append({"short": event.get("short"), "full": event.get("full")})
        return events["cursor"]

    while frontier and runs < max_runs:
        prefix = frontier.popleft()
        if tuple(prefix) in seen_prefixes:
            continue
        seen_prefixes.add(tuple(prefix))
        runs += 1

        session = launch_with_bridge(sdk, project, startup_timeout=startup_timeout)
        try:
            cursor = 0
            seq: list[int] = list(prefix)
            seq_pos = 0
            run_labels: list[str] = []

            for _step in range(max_steps):
                cursor = _drain(session.client, cursor, run_labels)

                # Loop guard: a repeated story label means the game cycled back
                # (e.g. returned to the main menu); stop this run so we don't
                # keep re-answering the same menu forever.
                if len(run_labels) != len(set(run_labels)):
                    break

                choices, observation_id = _menu_listing(session.client)
                if choices:
                    # Let the menu's show transition finish so the choice buttons
                    # are at stable positions before we click one.
                    time.sleep(settle)
                    settled, settled_id = _menu_listing(session.client)
                    if settled:
                        choices, observation_id = settled, settled_id
                    if seq_pos < len(seq):
                        idx = seq[seq_pos]
                    else:
                        # New branch point: take choice 0, queue the alternatives.
                        for alt in range(1, len(choices)):
                            frontier.append(seq + [alt])
                        idx = 0
                        seq.append(0)
                    seq_pos += 1
                    idx = min(idx, len(choices) - 1)
                    # A refused choice (covered, disabled) leaves the menu up,
                    # so the run cannot go further down this branch. A stale
                    # or unstable frame (only an indexed selection is guarded)
                    # is listed again; a menu that is no longer the one listed
                    # is not this replay's branch point.
                    reply = _select_listed(session.client, choices[idx], choices, observation_id)
                    attempts = 1
                    while (isinstance(reply, dict) and reply.get("error") in ("stale", "unstable")
                           and attempts < _SELECT_ATTEMPTS):
                        time.sleep(settle)
                        fresh, observation_id = _menu_listing(session.client)
                        if [item["text"] for item in fresh] != [item["text"] for item in choices]:
                            break
                        choices = fresh
                        reply = _select_listed(session.client, choices[idx], choices, observation_id)
                        attempts += 1
                    if isinstance(reply, dict) and reply.get("ok") is False:
                        choice_errors.append({"choice": choices[idx]["text"], "error": reply.get("error")})
                        break
                    choices_explored += 1
                    time.sleep(settle)
                    continue

                session.client.advance()
                time.sleep(settle)

            _drain(session.client, cursor, run_labels)
        finally:
            session.close()

        _emit(done=not frontier or runs >= max_runs)

    return _report(done=True)


__all__ = ["autopilot"]
