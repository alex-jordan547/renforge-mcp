import asyncio
import json

import pytest

from renforge.policy import (
    MODE_ENFORCE,
    MODE_OFF,
    RISK_DESTRUCTIVE,
    RISK_MALFORMED,
    RISK_MUTATING,
    RISK_OBSERVATIONAL,
    RISK_OPEN_WORLD,
    classify,
    evaluate,
    load_settings,
    redact_params,
)
from renforge.server import create_app


def test_classify_control_saves_eval_and_scenario_operations() -> None:
    assert classify("renforge_control", {"action": "advance"}) == (
        "renforge_control.advance",
        RISK_MUTATING,
    )
    assert classify("renforge_control", {"action": "quit"}) == (
        "renforge_control.quit",
        RISK_DESTRUCTIVE,
    )
    assert classify("renforge_saves", {"action": "list"}) == (
        "renforge_saves.list",
        RISK_OBSERVATIONAL,
    )
    assert classify("renforge_saves", {"action": "list_user"}) == (
        "renforge_saves.list_user",
        RISK_OBSERVATIONAL,
    )
    assert classify("renforge_saves", {"action": "import"}) == (
        "renforge_saves.import",
        RISK_MUTATING,
    )
    assert classify("renforge_saves", {"action": "load"}) == (
        "renforge_saves.load",
        RISK_DESTRUCTIVE,
    )
    assert classify("renforge_editor", {"action": "status"}) == (
        "renforge_editor.status",
        RISK_OBSERVATIONAL,
    )
    assert classify("renforge_editor", {"action": "select"}) == (
        "renforge_editor.select",
        RISK_MUTATING,
    )
    assert classify("renforge_editor", {"action": "save"}) == (
        "renforge_editor.save",
        RISK_MUTATING,
    )
    assert classify("renforge_eval", {"expr": "renpy.version"}) == (
        "renforge_eval",
        RISK_OPEN_WORLD,
    )
    assert classify(
        "renforge_run_scenario",
        {"steps": [{"wait": {"label": "start"}}, {"eval": "True"}]},
    ) == ("renforge_run_scenario.eval", RISK_OPEN_WORLD)
    assert classify(
        "renforge_run_scenario",
        {"steps": [{"wait": {"expr": "renpy.version"}}]},
    ) == ("renforge_run_scenario.wait", RISK_OPEN_WORLD)
    assert classify(
        "renforge_run_scenario",
        {"steps": [{"assert": {"expr": "renpy.version"}}]},
    ) == ("renforge_run_scenario.assert", RISK_OPEN_WORLD)
    assert classify(
        "renforge_run_scenario",
        {"steps": [{"control": {"action": "quit"}}]},
    ) == ("renforge_run_scenario.control.quit", RISK_DESTRUCTIVE)


def test_classify_malformed_operations() -> None:
    assert classify("renforge_control", {"action": "explode"})[1] == RISK_MALFORMED
    assert classify("renforge_saves", {"action": "delete"})[1] == RISK_MALFORMED
    assert classify("renforge_editor", {"action": "drag"})[1] == RISK_MALFORMED
    assert classify("renforge_eval", {"expr": "   "})[1] == RISK_MALFORMED
    assert classify("renforge_run_scenario", {"steps": "nope"})[1] == RISK_MALFORMED
    assert classify("renforge_run_scenario", {"steps": [{"wait": {}, "eval": "1"}]})[1] == (
        RISK_MALFORMED
    )


def test_policy_disabled_allows_high_risk_operations(monkeypatch) -> None:
    monkeypatch.setenv("RENFORGE_POLICY", "off")
    decision = evaluate("renforge_eval", {"expr": "1+1", "project_path": "/tmp/game"})
    assert decision.allowed is True
    assert decision.mode == MODE_OFF
    assert decision.decision == "allow"
    assert decision.risk == RISK_OPEN_WORLD


def test_enforce_denies_open_world_and_destructive_without_authorize(monkeypatch) -> None:
    monkeypatch.setenv("RENFORGE_POLICY", "enforce")
    denied_eval = evaluate("renforge_eval", {"expr": "1+1"})
    denied_quit = evaluate("renforge_control", {"action": "quit"})
    allowed_advance = evaluate("renforge_control", {"action": "advance"})
    allowed_list = evaluate("renforge_saves", {"action": "list"})
    allowed_list_user = evaluate("renforge_saves", {"action": "list_user"})
    allowed_import = evaluate("renforge_saves", {"action": "import", "slot": "1-1"})
    isolated_launch = evaluate("renforge_launch", {"savedir": "temporary"})
    default_launch = evaluate("renforge_launch", {"savedir": "existing"})

    assert denied_eval.allowed is False
    assert denied_eval.to_result()["code"] == "POLICY_DENIED"
    assert denied_eval.to_result()["policy"]["operation"] == "renforge_eval"
    assert "authorize=true" in denied_eval.next_step
    assert denied_quit.allowed is False
    assert allowed_advance.allowed is True
    assert allowed_list.allowed is True
    assert allowed_list_user.allowed is True
    assert allowed_import.allowed is True
    # Isolation is opt-in, so launches keep their pre-isolation policy:
    # neither an isolated launch nor the default one needs authorize.
    assert isolated_launch.allowed is True
    assert default_launch.allowed is True


def test_enforce_allows_authorized_and_allowlisted_calls(monkeypatch) -> None:
    monkeypatch.setenv("RENFORGE_POLICY", "enforce")
    authorized = evaluate("renforge_eval", {"expr": "1+1", "authorize": True})
    assert authorized.allowed is True

    monkeypatch.setenv("RENFORGE_POLICY_ALLOW", "renforge_control.quit,renforge_saves.load")
    assert evaluate("renforge_control", {"action": "quit"}).allowed is True
    assert evaluate("renforge_saves", {"action": "load", "slot": "a"}).allowed is True
    assert evaluate("renforge_eval", {"expr": "1+1"}).allowed is False


def test_malformed_operations_are_denied_even_with_authorize(monkeypatch) -> None:
    monkeypatch.setenv("RENFORGE_POLICY", "enforce")
    decision = evaluate(
        "renforge_control",
        {"action": "not-an-action", "authorize": True},
    )
    assert decision.allowed is False
    assert decision.risk == RISK_MALFORMED
    assert "cannot be authorized" in decision.next_step


def test_unknown_policy_mode_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("RENFORGE_POLICY", "enforece")
    settings = load_settings()
    assert settings.mode == MODE_ENFORCE
    assert evaluate("renforge_eval", {"expr": "1"}, settings=settings).allowed is False


def test_project_policy_file_and_env_override(tmp_path, monkeypatch) -> None:
    policy_dir = tmp_path / ".renforge"
    policy_dir.mkdir()
    (policy_dir / "policy.json").write_text(
        json.dumps({"mode": "enforce", "allow": ["renforge_eval"]}),
        encoding="utf-8",
    )
    monkeypatch.delenv("RENFORGE_POLICY", raising=False)
    monkeypatch.delenv("RENFORGE_POLICY_ALLOW", raising=False)

    from_file = load_settings(tmp_path)
    assert from_file.mode == MODE_ENFORCE
    assert "renforge_eval" in from_file.allow
    assert evaluate("renforge_eval", {"expr": "1", "project_path": str(tmp_path)}).allowed is True

    monkeypatch.setenv("RENFORGE_POLICY", "off")
    overridden = load_settings(tmp_path)
    assert overridden.mode == MODE_OFF


def test_malformed_policy_file_fails_closed(tmp_path, monkeypatch) -> None:
    policy_dir = tmp_path / ".renforge"
    policy_dir.mkdir()
    (policy_dir / "policy.json").write_text("{not json", encoding="utf-8")
    monkeypatch.delenv("RENFORGE_POLICY", raising=False)
    settings = load_settings(tmp_path)
    assert settings.mode == MODE_ENFORCE


def test_redact_params_strips_sensitive_values() -> None:
    redacted = redact_params({"expr": "secret()", "action": "eval", "steps": [{"eval": "1"}]})
    assert redacted["expr"] == "<redacted>"
    assert redacted["steps"] == "<redacted>"
    assert redacted["action"] == "eval"


def test_denied_eval_never_reaches_implementation(monkeypatch, tmp_path) -> None:
    pytest.importorskip("fastmcp", reason="fastmcp not installed")
    from fastmcp import Client
    from renforge.tools import live

    monkeypatch.setenv("RENFORGE_POLICY", "enforce")
    calls: list[str] = []
    monkeypatch.setattr(
        live,
        "eval_expr",
        lambda project_path, expr: calls.append(expr) or {"ok": True, "value": expr},
    )

    async def _call(**payload):
        async with Client(create_app()) as client:
            return await client.call_tool(
                "renforge_eval",
                {"project_path": str(tmp_path), **payload},
                raise_on_error=False,
            )

    denied = asyncio.run(_call(expr="1+1"))
    payload = json.loads(next(block.text for block in denied.content if block.type == "text"))
    assert calls == []
    assert payload["ok"] is False
    assert payload["code"] == "POLICY_DENIED"
    assert payload["policy"]["operation"] == "renforge_eval"
    assert payload["policy"]["risk"] == RISK_OPEN_WORLD
    assert "authorize=true" in payload["policy"]["next_step"]

    activity = (tmp_path / ".renforge" / "activity.jsonl").read_text(encoding="utf-8")
    entry = json.loads(activity.strip().splitlines()[-1])
    assert entry["policy"]["decision"] == "deny"
    assert entry["params"]["expr"] == "[redacted]"

    allowed = asyncio.run(_call(expr="1+1", authorize=True))
    allowed_payload = json.loads(
        next(block.text for block in allowed.content if block.type == "text")
    )
    assert calls == ["1+1"]
    assert allowed_payload == {"ok": True, "value": "1+1"}


def test_policy_disabled_eval_reaches_implementation(monkeypatch, tmp_path) -> None:
    pytest.importorskip("fastmcp", reason="fastmcp not installed")
    from fastmcp import Client
    from renforge.tools import live

    monkeypatch.setenv("RENFORGE_POLICY", "off")
    calls: list[str] = []
    monkeypatch.setattr(
        live,
        "eval_expr",
        lambda project_path, expr: calls.append(expr) or {"ok": True, "value": 2},
    )

    async def _call():
        async with Client(create_app()) as client:
            return await client.call_tool(
                "renforge_eval",
                {"project_path": str(tmp_path), "expr": "1+1"},
            )

    result = asyncio.run(_call())
    payload = json.loads(next(block.text for block in result.content if block.type == "text"))
    assert calls == ["1+1"]
    assert payload == {"ok": True, "value": 2}


def test_denied_open_world_scenario_steps_never_run(monkeypatch, tmp_path) -> None:
    pytest.importorskip("fastmcp", reason="fastmcp not installed")
    from fastmcp import Client
    from renforge.tools import live

    monkeypatch.setenv("RENFORGE_POLICY", "enforce")
    calls: list[object] = []
    monkeypatch.setattr(
        live,
        "run_scenario",
        lambda project_path, **kwargs: calls.append(kwargs) or {"ok": True},
    )

    async def _call(steps, **extra):
        async with Client(create_app()) as client:
            return await client.call_tool(
                "renforge_run_scenario",
                {"project_path": str(tmp_path), "steps": steps, **extra},
                raise_on_error=False,
            )

    for step, operation in (
        ({"eval": "True"}, "renforge_run_scenario.eval"),
        ({"wait": {"expr": "True"}}, "renforge_run_scenario.wait"),
        ({"assert": {"expr": "True"}}, "renforge_run_scenario.assert"),
    ):
        denied = asyncio.run(_call([step]))
        payload = json.loads(
            next(block.text for block in denied.content if block.type == "text")
        )
        assert calls == []
        assert payload["policy"]["operation"] == operation
        assert payload["policy"]["risk"] == RISK_OPEN_WORLD

    allowed = asyncio.run(_call([{"wait": {"label": "start"}}]))
    allowed_payload = json.loads(
        next(block.text for block in allowed.content if block.type == "text")
    )
    assert allowed_payload == {"ok": True}
    assert len(calls) == 1


def test_validate_with_staged_source_needs_authorize_like_eval(monkeypatch, tmp_path) -> None:
    """Lint runs staged init code with the server's privileges, so enforce denies it unapproved."""
    pytest.importorskip("fastmcp", reason="fastmcp not installed")
    from fastmcp import Client
    from renforge.tools import validate

    monkeypatch.setenv("RENFORGE_POLICY", "enforce")
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(validate, "validate_project",
                        lambda project_path, **kwargs: calls.append((project_path, kwargs)) or {"ok": True})

    async def _call(**payload):
        async with Client(create_app()) as client:
            result = await client.call_tool(
                "renforge_validate", {"project_path": str(tmp_path), **payload}, raise_on_error=False
            )
        return json.loads(next(block.text for block in result.content if block.type == "text"))

    staged = {"game/zz.rpy": "init python:\n    import os\n"}
    denied = asyncio.run(_call(staged=staged))
    assert calls == []
    assert denied["code"] == "POLICY_DENIED"
    assert denied["policy"]["operation"] == "renforge_validate.staged"
    assert denied["policy"]["risk"] == RISK_OPEN_WORLD

    assert asyncio.run(_call(staged=staged, authorize=True)) == {"ok": True}
    # Without staged source, lint runs only the project's own code, as a launch does.
    assert asyncio.run(_call()) == {"ok": True}
    # Every argument reaches validate_project as given, and authorize, which is
    # for the policy, does not.
    defaults = {"version": "stable", "checks": None, "keep_shadow": False, "timeout": 0}
    assert calls == [
        (str(tmp_path), {**defaults, "staged": staged}),
        (str(tmp_path), {**defaults, "staged": None}),
    ]
    assert classify("renforge_validate", {"staged": []}) == ("renforge_validate", RISK_OBSERVATIONAL)


def test_wait_until_expression_is_open_world_like_a_scenario_wait() -> None:
    """Its expr runs Python in the game, so enforce mode asks for authorization."""
    assert classify("renforge_wait_until", {"expr": "renpy.version"}) == (
        "renforge_wait_until.expr", RISK_OPEN_WORLD)
    assert classify("renforge_wait_until", {"label": "start", "expr": None}) == (
        "renforge_wait_until", RISK_OBSERVATIONAL)
    assert classify("renforge_wait_until", {"expr": "  "}) == ("renforge_wait_until", RISK_MALFORMED)
    env = {"RENFORGE_POLICY": MODE_ENFORCE}
    assert evaluate("renforge_wait_until", {"expr": "True"}, environ=env).decision == "deny"
    assert evaluate("renforge_wait_until", {"expr": "True", "authorize": True}, environ=env).decision == "allow"
    assert evaluate("renforge_wait_until", {"screen": "say"}, environ=env).decision == "allow"


def test_wait_until_expression_needs_authorize_through_the_tool(monkeypatch, tmp_path) -> None:
    """The policy gates the tool call, and authorize is for the policy: it is not forwarded."""
    pytest.importorskip("fastmcp", reason="fastmcp not installed")
    from fastmcp import Client
    from renforge.tools import live

    monkeypatch.setenv("RENFORGE_POLICY", "enforce")
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(live, "wait_until",
                        lambda project_path, **kwargs: calls.append((project_path, kwargs)) or {"ok": True})

    async def _call(**payload):
        async with Client(create_app()) as client:
            result = await client.call_tool(
                "renforge_wait_until", {"project_path": str(tmp_path), **payload}, raise_on_error=False
            )
        return json.loads(next(block.text for block in result.content if block.type == "text"))

    denied = asyncio.run(_call(expr="True"))
    assert calls == []
    assert denied["code"] == "POLICY_DENIED"
    assert denied["policy"]["operation"] == "renforge_wait_until.expr"
    assert asyncio.run(_call(expr="True", authorize=True)) == {"ok": True}
    assert asyncio.run(_call(screen="say")) == {"ok": True}
    # Every argument reaches live.wait_until as given, and authorize does not.
    defaults = {"label": None, "screen": None, "expr": None, "timeout": 30.0, "interval": 0.5,
                "state_profile": "interaction", "include": None, "max_depth": 3, "max_items": 50,
                "max_output_bytes": 8192}
    assert calls == [
        (str(tmp_path), {**defaults, "expr": "True"}),
        (str(tmp_path), {**defaults, "screen": "say"}),
    ]
