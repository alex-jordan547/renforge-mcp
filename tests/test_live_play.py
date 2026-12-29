"""Play and progression in tools.live: time budgets and observation failures."""

from __future__ import annotations

from types import SimpleNamespace

from renforge.tools import live


class _Clock:
    """A fake monotonic clock that moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        """The current fake time."""
        return self.now


def _fake_time(monkeypatch, clock: _Clock) -> None:
    """Give tools.live (only) the fake clock and a sleep that returns at once."""
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=clock.monotonic, sleep=lambda _seconds: None))


def _continue_from_a_line(monkeypatch, *, timeout: float, observe_cost: float) -> tuple[dict, list[float]]:
    """Continue past a line with optional buttons; each observe takes *observe_cost* seconds."""
    clock = _Clock()
    _fake_time(monkeypatch, clock)
    line = {"observation_id": "o1", "interaction": 3, "forward": "choose", "say_dismiss": "dismiss"}

    def fake_observe(*_args, **_kwargs):
        clock.now += observe_cost
        return dict(line)

    budgets: list[float] = []

    def fake_advance(*_args, timeout, **_kwargs):
        budgets.append(timeout)
        return {"ok": True, "stop": "choose", "steps": 1, "observation": dict(line), "observation_status": "ready"}

    monkeypatch.setattr(live, "_observe", fake_observe)
    monkeypatch.setattr(live, "_with_client", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(live, "_advance", fake_advance)
    return live.play("/tmp/renforge-play-budget", "o1", timeout=timeout), budgets


def test_continue_gives_progression_only_what_is_left_of_the_budget(monkeypatch) -> None:
    result, budgets = _continue_from_a_line(monkeypatch, timeout=4.0, observe_cost=0.5)

    assert result["clicked_past_line"] is True
    # The first observe and the wait for the line to end took 2.5 s of the 4.
    assert len(budgets) == 1 and abs(budgets[0] - 1.5) < 1e-6


def test_continue_reports_a_timeout_when_no_budget_is_left(monkeypatch) -> None:
    result, budgets = _continue_from_a_line(monkeypatch, timeout=0.4, observe_cost=0.3)

    assert budgets == []
    assert result["observation_status"] == "timeout"
    assert result["observation"] is None
    assert result["progress"]["stop"] == "timeout"


def test_continue_holds_observation_and_dismissal_to_its_deadline(monkeypatch) -> None:
    """With a short timeout the first observe, the click past the line, and the wait after it share one deadline."""
    clock = _Clock()
    _fake_time(monkeypatch, clock)
    line = {"observation_id": "o1", "interaction": 3, "forward": "choose", "say_dismiss": "dismiss"}
    observed: list[float | None] = []
    dismissed: list[float | None] = []

    def fake_observe(_path, *, screenshot=True, deadline=None, mark=True):
        observed.append(deadline)
        clock.now += 0.3
        return dict(line)

    class _Client:
        def dismiss_if(self, *, deadline=None, **_kwargs):
            dismissed.append(deadline)
            clock.now += 0.1
            return {"ok": True}

    budgets: list[float] = []

    def fake_advance(*_args, timeout, **_kwargs):
        budgets.append(timeout)
        return {"ok": True, "stop": "choose", "steps": 1, "observation": dict(line), "observation_status": "ready"}

    monkeypatch.setattr(live, "_observe", fake_observe)
    monkeypatch.setattr(live, "_with_client", lambda _path, fn: fn(_Client()))
    monkeypatch.setattr(live, "_advance", fake_advance)

    result = live.play("/tmp/renforge-play-deadline", "o1", timeout=1.0)

    end = 1000.0 + 1.0
    assert dismissed == [end]
    assert observed and all(deadline == end for deadline in observed), observed
    # The wait after the click stops at the deadline, not timeout/2 after the click.
    assert clock.now <= end + 0.3 + 1e-9
    # The accepted click is still reported when nothing is left for progression.
    assert result["clicked_past_line"] is True
    assert budgets == [] and result["progress"]["stop"] == "timeout"


def test_progression_reports_a_screenshot_that_does_not_decode(monkeypatch) -> None:
    """PIL raises OSError for a corrupt image; the run's transcript must still come back."""
    frame = {
        "interaction": 4, "stable": True, "unstable_reason": None,
        "statement": {"file": "game/script.rpy", "line": 22}, "label": "start",
        "dialogue": {"who": None, "what": "Hello"},
        "screens": [{"name": "say", "layer": "screens", "modal": False}],
        "say_dismiss": "dismiss", "overlay_screens": [], "elements": [],
        "omitted": {"focus_truncated": False, "unclassified": False}, "frame_hash": None,
    }

    class _Client:
        config = type("Cfg", (), {"host": "127.0.0.1", "port": 9, "token": "tok"})()

        def observe(self, screenshot=False, deadline=None):
            return {**frame, **({"screenshot": "corrupt"} if screenshot else {})}

        def progression(self, action, operation_id, **_kwargs):
            return {"ok": True, "progression": {"id": operation_id, "active": False, "stop": "none", "steps": 1}}

        def poll_events(self, since=0, deadline=None):
            return {"events": [{"seq": 1, "type": "label", "label": "start"}], "cursor": 1}

    def fake_apply_screenshot(reply):
        if "screenshot" in reply:
            raise OSError("image file is truncated")
        return dict(reply), None

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    monkeypatch.setattr(live, "apply_screenshot", fake_apply_screenshot)
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)
    monkeypatch.setitem(live._crossed_after, (live._key("/tmp/renforge-corrupt-shot"), ("x", 0, "y")), 0)

    result = live._advance_until("/tmp/renforge-corrupt-shot", max_steps=5, timeout=2, screenshot=True)

    # The bridge answered: it and the game are still running.
    assert result["observation_status"] == "bridge_error"
    assert "invalid screenshot" in result["observation_error"]
    assert {"type": "label", "label": "start"} in result["crossed"]


def test_the_stuck_pause_nudge_asks_the_bridge_to_accept_a_pending_pause(monkeypatch) -> None:
    """A {w=1.0}{nw} line that stays a pause is clicked once; the plain guard refuses every pause."""
    from renforge import progression

    stuck = {
        "interaction": 7, "stable": False, "unstable_reason": "pause",
        "statement": {"file": "game/script.rpy", "line": 22}, "label": "start",
        "dialogue": {"who": None, "what": "Wait for it"},
        "screens": [{"name": "say", "layer": "screens", "modal": False}],
        "say_dismiss": "dismiss", "overlay_screens": [], "elements": [],
        "omitted": {"focus_truncated": False, "unclassified": False},
        "session_id": "s1", "observation_id": "o1",
    }
    dismisses: list[dict] = []

    class _Client:
        config = type("Cfg", (), {"host": "127.0.0.1", "port": 9, "token": "tok"})()

        def observe(self, screenshot=False, deadline=None):
            return dict(stuck)

        def dismiss_if(self, **kwargs):
            dismisses.append(kwargs)
            return {"ok": True}

        def progression(self, *_args, **_kwargs):
            raise AssertionError("progression must not start from an unstable frame")

        def poll_events(self, since=0, deadline=None):
            return {"events": [], "cursor": since}

    # One fake clock for both modules, moved by every sleep: a slow runner
    # cannot spend the budget before the pause counts as stuck.
    clock = {"now": 1000.0}

    def sleep(seconds):
        clock["now"] += max(seconds, 0.001)

    fake_time = SimpleNamespace(monotonic=lambda: clock["now"], sleep=sleep, time=lambda: 9000.0 + clock["now"])
    monkeypatch.setattr(live, "time", fake_time)
    monkeypatch.setattr(progression, "time", fake_time)
    monkeypatch.setattr(progression, "STUCK_PAUSE_SECONDS", 0.05)
    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)

    live._advance_until("/tmp/renforge-stuck-pause", max_steps=5, timeout=0.5, screenshot=False)

    assert len(dismisses) == 1
    assert dismisses[0]["interaction"] == 7
    assert dismisses[0]["allow_pause"] is True


def test_a_progression_a_bridge_fault_ended_is_a_failure_with_its_text() -> None:
    from renforge.progression import _finish_from_status

    result: dict = {}
    assert _finish_from_status(result, {"active": False, "stop": "error", "steps": 2,
                                        "error": "RuntimeError: inventory walk failed"})
    assert result == {"steps": 2, "stop": "error", "ok": False, "error": "RuntimeError: inventory walk failed"}
    # A game exception the observation reports stays an ordinary stop.
    plain: dict = {}
    assert _finish_from_status(plain, {"active": False, "stop": "error", "steps": 1})
    assert plain == {"steps": 1, "stop": "error", "ok": True}


# --- the transcript cursor: only what the agent saw counts as reported ------


_LINES = {"A": ("The gate is shut.", 5), "B": ("A bell rings twice.", 6), "C": ("The gate opens.", 7)}


class _MovingGame:
    """A fake bridge whose game shows line A, B or C; each line's say event has the line's ``seq``."""

    config = SimpleNamespace(host="127.0.0.1", port=9, token="tok")

    def __init__(self, current: str = "A", *, buttons: bool = False) -> None:
        self.current = current
        self.buttons = buttons

    def observe(self, screenshot=False, deadline=None):
        """The current line as a stable say frame."""
        what, seq = _LINES[self.current]
        elements = []
        if self.buttons and self.current == "A":
            # A line with an optional button beside it: forward is choose.
            elements = [{"id": "hud.Hint", "control_id": "hud/hint", "screen": "hud", "role": "button",
                         "text": "Hint", "enabled": True, "clickable": True, "operations": ["click"],
                         "action": "Function", "bounds": {"x": 0, "y": 0, "width": 40, "height": 20}}]
        return {"ok": True, "interaction": seq, "stable": True, "unstable_reason": None,
                "session_id": "s1", "observation_id": "obs-" + self.current, "label": "start",
                "statement": {"file": "game/script.rpy", "line": seq},
                "dialogue": {"who": None, "what": what},
                "screens": [{"name": "say", "layer": "screens", "modal": False},
                            {"name": "hud", "layer": "screens", "modal": False}],
                "say_dismiss": "dismiss", "overlay_screens": [], "elements": elements,
                "omitted": {"focus_truncated": False, "unclassified": False},
                "event_seq": seq, "say_id": seq, "plain_text": True,
                "lifecycle": {"phase": "playing", "ending": None}}

    def poll_events(self, since=0, deadline=None):
        """Say events up to the current line, after ``since``."""
        shown = _LINES[self.current][1]
        events = [{"seq": seq, "type": "say", "who": None, "what": what, "say_id": seq}
                  for what, seq in _LINES.values() if since < seq <= shown]
        return {"ok": True, "events": events, "cursor": max(since, shown), "truncated": False}

    def dismiss_if(self, **_kwargs):
        """Click past line A: the game shows B."""
        self.current = "B"
        return {"ok": True}


def _play_with(monkeypatch, game: _MovingGame, *, then: str) -> list:
    """Observe *game* as the agent, then continue; progression moves the game to *then*."""
    monkeypatch.setattr(live, "_crossed_after", {})
    monkeypatch.setattr(live, "_client", lambda _path: game)
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)

    def run_native_skip(client, fetch, *, between, **_kwargs):
        """Progression passes the lines up to *then* and stops there."""
        game.current = then
        raw = fetch(False)
        between()
        return {"ok": True, "stop": "choose", "steps": 1, "observation": raw}

    monkeypatch.setattr(live, "run_native_skip", run_native_skip)
    return game


def test_continue_reports_the_lines_the_game_passed_after_the_agent_observed(monkeypatch) -> None:
    """The agent saw A; the game moved on to C by itself. Continuing reports B and C as crossed."""
    game = _play_with(monkeypatch, _MovingGame("A"), then="C")
    seen = live.observe("/tmp/renforge-play-cursor", screenshot=False)
    assert seen["dialogue"]["what"] == "The gate is shut."
    game.current = "C"

    result = live.play("/tmp/renforge-play-cursor", seen["observation_id"], timeout=5.0, screenshot=False)

    assert result["continued_from_newer_state"] is True
    lines = [entry["what"] for entry in result["progress"]["crossed"] if entry["type"] == "say"]
    assert lines == ["A bell rings twice.", "The gate opens."], result["progress"]
    assert result["progress"]["crossed_truncated"] is False


def test_the_line_after_a_clicked_past_line_is_reported_when_progression_passes_it(monkeypatch) -> None:
    _play_with(monkeypatch, _MovingGame("A", buttons=True), then="C")
    seen = live.observe("/tmp/renforge-play-cursor", screenshot=False)
    assert seen["forward"] == "choose"

    result = live.play("/tmp/renforge-play-cursor", seen["observation_id"], timeout=5.0, screenshot=False)

    assert result["clicked_past_line"] is True
    lines = [entry["what"] for entry in result["progress"]["crossed"] if entry["type"] == "say"]
    assert lines == ["A bell rings twice.", "The gate opens."], result["progress"]


# --- ok is the action; progress.ok is the progression ------------------------


_FAULTED = {"ok": False, "stop": "error", "steps": 1, "error": "RuntimeError: inventory walk failed",
            "observation": None, "observation_status": "timeout", "crossed": [], "crossed_truncated": False}


def test_a_progression_fault_leaves_the_actions_ok_on_both_paths(monkeypatch) -> None:
    """A fault in RenForge's progression check is progress.ok false; the top-level ok is the action."""
    line = {"ok": True, "observation_id": "o1", "interaction": 3, "forward": "dismiss", "say_dismiss": "dismiss"}

    class _Client:
        config = SimpleNamespace(host="127.0.0.1", port=9, token="tok")

        def send_act(self, payload, deadline=None):
            return {"ok": True, "id": payload["id"]}

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)
    monkeypatch.setattr(live, "_observe", lambda *_a, **_k: dict(line))
    monkeypatch.setattr(live, "_advance", lambda *_a, **_k: dict(_FAULTED))
    monkeypatch.setattr(live, "_advance_with_client", lambda *_a, **_k: dict(_FAULTED))

    continued = live.play("/tmp/renforge-play-fault", "o1", timeout=5.0, screenshot=False)
    assert continued["action_outcome"] == "none"
    assert continued["ok"] is True, continued
    assert continued["progress"]["ok"] is False and continued["progress"]["error"].startswith("RuntimeError")

    acted = live.play("/tmp/renforge-play-fault", "o1", "say/go", timeout=5.0, screenshot=False)
    assert acted["action_outcome"] == "succeeded"
    assert acted["ok"] is True, acted
    assert acted["progress"]["ok"] is False and acted["progress"]["error"].startswith("RuntimeError")


def test_a_poll_that_lost_events_marks_the_transcript_truncated(monkeypatch) -> None:
    """Events after the cursor already left the bridge's bounded buffer: crossed says it is incomplete."""

    class _LossyGame(_MovingGame):
        def poll_events(self, since=0, deadline=None):
            reply = super().poll_events(since, deadline)
            reply["truncated"] = True
            return reply

    game = _play_with(monkeypatch, _LossyGame("A"), then="C")
    seen = live.observe("/tmp/renforge-play-cursor", screenshot=False)

    result = live.play("/tmp/renforge-play-cursor", seen["observation_id"], timeout=5.0, screenshot=False)

    assert game.current == "C"
    assert result["progress"]["crossed_truncated"] is True


def test_continue_settles_with_a_remainder_below_the_public_minimum(monkeypatch) -> None:
    """0.1 s is the call's minimum; what is left of it after the first observe still settles the frame."""
    clock = _Clock()
    _fake_time(monkeypatch, clock)
    line = {"observation_id": "o1", "interaction": 3, "forward": "dismiss", "say_dismiss": "dismiss"}

    def fake_observe(*_args, **_kwargs):
        clock.now += 0.1
        return dict(line)

    budgets: list[float] = []

    def fake_advance(*_args, timeout, **_kwargs):
        budgets.append(timeout)
        return {"ok": True, "stop": "timeout", "steps": 0, "observation": dict(line), "observation_status": "ready"}

    monkeypatch.setattr(live, "_observe", fake_observe)
    monkeypatch.setattr(live, "_advance", fake_advance)

    result = live.play("/tmp/renforge-play-remainder", "o1", timeout=0.15)

    assert len(budgets) == 1 and abs(budgets[0] - 0.05) < 1e-6
    assert result["observation"] == line and result["observation_status"] == "ready"


def test_an_action_settles_with_a_remainder_below_the_public_minimum(monkeypatch) -> None:
    clock = _Clock()
    _fake_time(monkeypatch, clock)

    class _Client:
        config = SimpleNamespace(host="127.0.0.1", port=9, token="tok")

        def send_act(self, payload, deadline=None):
            clock.now += 0.07
            return {"ok": True, "id": payload["id"]}

    budgets: list[float] = []

    def fake_advance_with_client(*_args, timeout, **_kwargs):
        budgets.append(timeout)
        return {"ok": True, "stop": "timeout", "steps": 0, "observation": {"observation_id": "o2"},
                "observation_status": "ready"}

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)
    monkeypatch.setattr(live, "_advance_with_client", fake_advance_with_client)

    result = live.play("/tmp/renforge-act-remainder", "o1", "say/go", timeout=0.1, screenshot=False)

    assert len(budgets) == 1 and abs(budgets[0] - 0.03) < 1e-6
    assert result["observation"] == {"observation_id": "o2"} and result["progress"]["stop"] == "timeout"
    # With nothing left at all, the action still reports a progress record.
    monkeypatch.setattr(_Client, "send_act", lambda self, payload, deadline=None: (
        setattr(clock, "now", clock.now + 0.2) or {"ok": True, "id": payload["id"]}))
    spent = live.play("/tmp/renforge-act-remainder", "o1", "say/go", timeout=0.1, screenshot=False)
    assert len(budgets) == 1
    assert spent["observation"] is None and spent["progress"]["stop"] == "timeout"


def test_the_missing_control_recovery_stays_within_the_callers_deadline(monkeypatch) -> None:
    clock = _Clock()
    _fake_time(monkeypatch, clock)
    observed: list[float | None] = []
    cost = {"act": 0.0}

    def fake_act(*_args, **_kwargs):
        clock.now += cost["act"]
        return {"ok": False, "error": "missing", "action_outcome": "refused"}

    def fake_observe(_path, *, screenshot=True, deadline=None, mark=True):
        observed.append(deadline)
        return {"ok": True, "observation_id": "o2"}

    monkeypatch.setattr(live, "_act", fake_act)
    monkeypatch.setattr(live, "_observe", fake_observe)

    start = clock.now
    shown = live.play("/tmp/renforge-missing", "o1", "hall/nowhere", timeout=0.2)
    assert observed == [start + 0.2] and shown["observation"] == {"observation_id": "o2"}

    cost["act"] = 0.3
    spent = live.play("/tmp/renforge-missing", "o1", "hall/nowhere", timeout=0.2)
    assert len(observed) == 1
    assert spent["error"] == "missing" and not spent.get("observation")


def test_a_bridge_lost_while_settling_fails_the_progression(monkeypatch) -> None:
    """Progression reached a decision, then the final observation lost the bridge: nothing to continue on."""
    from renforge.bridge.client import BridgeError

    class _Client:
        config = SimpleNamespace(host="127.0.0.1", port=9, token="lost")

        def observe(self, screenshot=False, deadline=None):
            raise BridgeError("connection reset")

        def poll_events(self, since=0, deadline=None):
            raise BridgeError("connection reset")

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)
    monkeypatch.setattr(live, "run_native_skip", lambda *_a, **_k: {
        "ok": True, "stop": "choose", "steps": 2, "observation": {"interaction": 4}})
    line = {"ok": True, "observation_id": "o1", "interaction": 3, "forward": "dismiss", "say_dismiss": "dismiss"}
    monkeypatch.setattr(live, "_observe", lambda *_a, **_k: dict(line))

    result = live.play("/tmp/renforge-settle-lost", "o1", timeout=2.0, screenshot=False)

    assert result["observation_status"] == "transport_error"
    assert result["progress"]["ok"] is False and result["progress"]["stop"] == "transport_error"
    assert result["ok"] is False, result
    # An earlier progression failure keeps its own stop and error.
    monkeypatch.setattr(live, "run_native_skip", lambda *_a, **_k: {
        "ok": False, "stop": "unsupported", "steps": 0, "observation": None, "error": "progression_busy"})
    earlier = live.play("/tmp/renforge-settle-lost", "o1", timeout=2.0, screenshot=False)
    assert earlier["progress"]["stop"] == "unsupported" and earlier["progress"]["error"] == "progression_busy"


class _ScreenshotLostGame(_MovingGame):
    """Settles on line A, then the screenshot request loses the bridge (or answers an error)."""

    def __init__(self, failure) -> None:
        super().__init__("A")
        self.failure = failure

    def observe(self, screenshot=False, deadline=None):
        if screenshot:
            if isinstance(self.failure, Exception):
                raise self.failure
            return dict(self.failure)
        return super().observe(screenshot=False, deadline=deadline)


def _continue_into_a_lost_screenshot(monkeypatch, failure) -> dict:
    game = _ScreenshotLostGame(failure)
    monkeypatch.setattr(live, "_crossed_after", {})
    monkeypatch.setattr(live, "_client", lambda _path: game)
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)
    monkeypatch.setattr(live, "run_native_skip", lambda *_a, **_k: {
        "ok": True, "stop": "choose", "steps": 0, "observation": None})
    line = {"ok": True, "observation_id": "o1", "interaction": 3, "forward": "dismiss", "say_dismiss": "dismiss"}
    monkeypatch.setattr(live, "_observe", lambda *_a, **_k: dict(line))
    return live.play("/tmp/renforge-shot-lost", "o1", timeout=2.0, screenshot=True)


def test_a_bridge_lost_at_the_final_screenshot_fails_the_progression(monkeypatch) -> None:
    """Two matching frames settled, then the screenshot lost the connection: the frame is history, not current."""
    from renforge.bridge.client import BridgeError

    result = _continue_into_a_lost_screenshot(monkeypatch, BridgeError("connection reset"))

    assert result["observation_status"] == "transport_error"
    assert result["progress"]["ok"] is False and result["progress"]["stop"] == "transport_error"
    assert result["ok"] is False, result
    assert result["observation"] is None
    assert result["progress"]["last_observation"]["observation_id"] == "obs-A"


def test_a_bridge_error_reply_to_the_final_screenshot_keeps_the_progression(monkeypatch) -> None:
    result = _continue_into_a_lost_screenshot(monkeypatch, {"ok": False, "error": "TypeError: odd displayable"})

    assert result["observation_status"] == "bridge_error"
    assert result["ok"] is True and result["progress"]["ok"] is True, result
    assert result["observation"]["observation_id"] == "obs-A"


def test_a_bridge_error_reply_while_settling_is_not_a_lost_bridge(monkeypatch) -> None:
    """An observe that raised inside the live bridge answers with an error: the game still runs."""

    class _Client:
        config = SimpleNamespace(host="127.0.0.1", port=9, token="answering")

        def observe(self, screenshot=False, deadline=None):
            return {"ok": False, "error": "TypeError: odd displayable"}

        def poll_events(self, since=0, deadline=None):
            return {"events": [], "cursor": since}

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)
    monkeypatch.setattr(live, "run_native_skip", lambda *_a, **_k: {
        "ok": True, "stop": "choose", "steps": 2, "observation": {"interaction": 4}})
    line = {"ok": True, "observation_id": "o1", "interaction": 3, "forward": "dismiss", "say_dismiss": "dismiss"}
    monkeypatch.setattr(live, "_observe", lambda *_a, **_k: dict(line))

    result = live.play("/tmp/renforge-settle-error-reply", "o1", timeout=2.0, screenshot=False)

    assert result["observation_status"] == "bridge_error"
    assert "odd displayable" in result["progress"]["observation_error"]
    assert result["progress"]["stop"] != "transport_error"
    assert result["ok"] is True and result["progress"]["ok"] is True, result


def test_the_transcript_cursor_never_moves_back_for_one_bridge(monkeypatch) -> None:
    """An older observation that finishes last must not make the next progression repeat newer lines."""
    project = "/tmp/renforge-cursor-order"
    first = SimpleNamespace(config=SimpleNamespace(host="127.0.0.1", port=9, token="one"))
    live._mark_crossed(project, first, 20)
    live._mark_crossed(project, first, 10)
    assert live._crossed_since(project, first) == 20
    # A new bridge process starts again.
    second = SimpleNamespace(config=SimpleNamespace(host="127.0.0.1", port=9, token="two"))
    live._mark_crossed(project, second, 5)
    assert live._crossed_since(project, second) == 5


def test_a_refusals_observation_counts_as_reported(monkeypatch) -> None:
    """A stale refusal shows the agent the current line; a continue must not list it again."""
    project = "/tmp/renforge-refusal-cursor"

    class _Client:
        config = SimpleNamespace(host="127.0.0.1", port=9, token="refusal")

        def send_act(self, payload, deadline=None):
            return {"ok": False, "error": "stale", "interaction": 5,
                    "observation": {"interaction": 5, "stable": True, "event_seq": 12}}

    client = _Client()
    monkeypatch.setattr(live, "_client", lambda _path: client)
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)

    result = live.play(project, "o1", "hall/door", timeout=1.0, screenshot=False)

    assert result["action_outcome"] == "refused" and result["error"] == "stale"
    assert live._crossed_since(project, client) == 12


def test_continue_charges_client_setup_to_the_original_deadline(monkeypatch) -> None:
    """Opening the bridge client for the follow-up spends the caller's budget too."""
    clock = _Clock()
    _fake_time(monkeypatch, clock)
    line = {"ok": True, "observation_id": "o1", "interaction": 3, "forward": "dismiss", "say_dismiss": "dismiss"}
    setup = {"cost": 0.06}
    budgets: list[float] = []

    def fake_observe(*_args, **_kwargs):
        clock.now += 0.12  # leaves 0.08 s of the 0.2 s budget
        return dict(line)

    def fake_client(_path):
        clock.now += setup["cost"]
        return object()

    def fake_advance_with_client(_path, _client, *, timeout, **_kwargs):
        budgets.append(timeout)
        return {"ok": True, "stop": "choose", "steps": 1, "observation": None, "observation_status": "ready"}

    monkeypatch.setattr(live, "_observe", fake_observe)
    monkeypatch.setattr(live, "_client", fake_client)
    monkeypatch.setattr(live, "_advance_with_client", fake_advance_with_client)

    live.play("/tmp/renforge-setup-budget", "o1", timeout=0.2, screenshot=False)
    assert len(budgets) == 1 and abs(budgets[0] - 0.02) < 1e-6

    setup["cost"] = 0.09
    spent = live.play("/tmp/renforge-setup-budget", "o1", timeout=0.2, screenshot=False)
    assert len(budgets) == 1
    assert spent["progress"]["stop"] == "timeout" and spent["observation_status"] == "timeout"


def test_a_superseded_bridge_does_not_overwrite_the_new_bridges_cursor(monkeypatch) -> None:
    """A handler for bridge A that finishes after bridge B reported its cursor must not reset B's."""
    monkeypatch.setattr(live, "_crossed_after", {})
    project = "/tmp/renforge-two-bridges"

    def bridge(port: int) -> SimpleNamespace:
        return SimpleNamespace(config=SimpleNamespace(host="127.0.0.1", port=port, token="t%d" % port))

    old, new = bridge(1), bridge(2)
    live._mark_crossed(project, new, 5)
    live._mark_crossed(project, old, 3)
    assert live._crossed_since(project, new) == 5
    assert live._crossed_since(project, old) == 3
    live._mark_crossed(project, new, 4)
    assert live._crossed_since(project, new) == 5

    # Retired bridges are dropped; the newest ones stay.
    for port in range(10, 20):
        live._mark_crossed(project, bridge(port), port)
    kept = [key for key in live._crossed_after if key[0] == live._key(project)]
    assert len(kept) <= 4
    assert live._crossed_since(project, bridge(19)) == 19
    assert live._crossed_since(project, old) == 0


def test_a_requested_screenshot_the_bridge_did_not_capture_is_reported(monkeypatch) -> None:
    """The bridge settled on line A but answered the screenshot request without an image."""
    game = _MovingGame("A")  # answers a screenshot request with the frame alone
    monkeypatch.setattr(live, "_crossed_after", {})
    monkeypatch.setattr(live, "_client", lambda _path: game)
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)
    monkeypatch.setattr(live, "run_native_skip", lambda *_a, **_k: {
        "ok": True, "stop": "choose", "steps": 0, "observation": None})
    line = {"ok": True, "observation_id": "o1", "interaction": 3, "forward": "dismiss", "say_dismiss": "dismiss"}
    monkeypatch.setattr(live, "_observe", lambda *_a, **_k: dict(line))

    result = live.play("/tmp/renforge-shot-missing", "o1", timeout=2.0, screenshot=True)

    assert result["observation_status"] == "bridge_error"
    assert "screenshot" in result["progress"]["observation_error"]
    # The text observation stays current and the step's own outcome stands.
    assert result["ok"] is True and result["progress"]["ok"] is True, result
    assert result["observation"]["observation_id"] == "obs-A"
    assert "_png" not in result


def test_a_bridge_lost_after_the_click_past_a_line_is_kept_with_no_budget_left(monkeypatch) -> None:
    """The dismiss was accepted, then the next look lost the connection with under 10 ms left."""
    clock = _Clock()
    _fake_time(monkeypatch, clock)
    line = {"observation_id": "o1", "interaction": 3, "forward": "choose", "say_dismiss": "dismiss"}
    looks = iter([dict(line), {"ok": False, "error": "connection reset", "status": "transport_error"}])

    def fake_observe(_path, *, screenshot=True, deadline=None, mark=True):
        look = next(looks)
        if look.get("ok") is False:
            clock.now = deadline - 0.005
        return look

    class _Client:
        def dismiss_if(self, **_kwargs):
            return {"ok": True}

    def fake_advance(*_args, **_kwargs):
        raise AssertionError("no budget is left for progression")

    monkeypatch.setattr(live, "_observe", fake_observe)
    monkeypatch.setattr(live, "_with_client", lambda _path, fn: fn(_Client()))
    monkeypatch.setattr(live, "_advance", fake_advance)

    result = live.play("/tmp/renforge-lost-after-click", "o1", timeout=1.0)

    assert result["clicked_past_line"] is True
    assert result["ok"] is False, result
    assert result["progress"]["ok"] is False and result["progress"]["stop"] == "transport_error"
    assert result["observation_status"] == "transport_error"
    assert "connection reset" in result["progress"]["error"]


def test_plays_own_look_names_a_lost_request_and_observe_is_unchanged(monkeypatch) -> None:
    from renforge.bridge.client import BridgeError

    class _Client:
        config = SimpleNamespace(host="127.0.0.1", port=9, token="lost-look")

        def observe(self, screenshot=False, deadline=None):
            raise BridgeError("connection reset")

    monkeypatch.setattr(live, "_client", lambda _path: _Client())
    monkeypatch.setattr(live, "_owned_session", lambda _path: None)

    look = live._observe("/tmp/renforge-lost-look", screenshot=False, deadline=None, mark=False)
    assert look == {"ok": False, "error": "connection reset", "status": "transport_error"}
    public = live.observe("/tmp/renforge-lost-look", screenshot=False)
    assert public == {"ok": False, "error": "connection reset"}
    # play's first look reports the failure as before, with no status.
    assert live.play("/tmp/renforge-lost-look", "o1", timeout=1.0) == {"ok": False, "error": "connection reset"}


def test_a_repeated_line_recovered_from_a_progression_frame_is_marked_seen(monkeypatch) -> None:
    """Line C's say event left the bridge's buffer; the stable frame of C says it is a repeat."""

    class _RepeatGame(_MovingGame):
        def observe(self, screenshot=False, deadline=None):
            return {**super().observe(screenshot, deadline), "seen": self.current == "C"}

        def poll_events(self, since=0, deadline=None):
            shown = _LINES[self.current][1]
            return {"ok": True, "events": [], "cursor": max(since, shown), "truncated": True}

    _play_with(monkeypatch, _RepeatGame("A"), then="C")
    seen = live.observe("/tmp/renforge-play-repeat", screenshot=False)

    result = live.play("/tmp/renforge-play-repeat", seen["observation_id"], timeout=5.0, screenshot=False)

    says = [entry for entry in result["progress"]["crossed"] if entry["type"] == "say"]
    assert says == [{"type": "say", "who": None, "what": "The gate opens.", "seen": True}], says
    # Recovering one line does not recover the lost events.
    assert result["progress"]["crossed_truncated"] is True
