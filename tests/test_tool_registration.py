import asyncio
import inspect
import json
from pathlib import Path

import pytest

import renforge.sdk as sdk_module
from renforge.server import create_app
from renforge.tool_definitions import TOOL_DEFINITIONS
from renforge.tool_registration import DOMAIN_MODULES
from renforge.tool_registration.registry import ToolRegistrar
from renforge.tool_registration.wrappers import build_tool_wrappers

CONTRACT_SNAPSHOT = (
    Path(__file__).resolve().parent / "snapshots" / "mcp_public_tool_contract.json"
)


class _MetadataToolRegistry:
    def __init__(self) -> None:
        self.tools = {}

    def tool(self, *, description=None, annotations=None):
        def register(fn):
            self.tools[fn.__name__] = fn
            return fn

        return register


def _public_contract() -> dict:
    tools = asyncio.run(create_app().list_tools())
    contract = {}
    for tool in tools:
        if not tool.name.startswith("renforge_"):
            continue
        annotations = tool.annotations
        contract[tool.name] = {
            "description": tool.description,
            "annotations": {
                key: getattr(annotations, key, None)
                for key in (
                    "readOnlyHint",
                    "idempotentHint",
                    "destructiveHint",
                    "openWorldHint",
                )
            },
            "parameters": tool.parameters,
        }
    return contract


def test_domain_modules_partition_the_public_tool_catalog() -> None:
    names = [name for domain in DOMAIN_MODULES for name in domain.TOOL_NAMES]

    assert len(names) == len(set(names)) == 56
    assert set(names) == set(TOOL_DEFINITIONS)


def test_registration_does_not_mutate_wrapper_annotations_or_docstring() -> None:
    app = _MetadataToolRegistry()
    wrapper = build_tool_wrappers(app)["renforge_send_input"]
    annotations_before = dict(wrapper.__annotations__)
    doc_before = wrapper.__doc__

    registered = ToolRegistrar(app).register(wrapper)

    assert wrapper.__annotations__ == annotations_before
    assert wrapper.__doc__ == doc_before
    assert registered is not wrapper


def test_server_bootstrap_no_longer_owns_tool_wrapper_bodies() -> None:
    from renforge import server

    functions = {
        name
        for name, value in vars(server).items()
        if name.startswith("renforge_") and inspect.isfunction(value)
    }

    assert functions == set()


def test_public_tool_contract_matches_agent_safe_baseline() -> None:
    contract = _public_contract()
    snapshot = json.loads(CONTRACT_SNAPSHOT.read_text(encoding="utf-8"))

    assert len(contract) == 56
    assert set(contract) == set(TOOL_DEFINITIONS)
    assert contract == snapshot


def test_launch_marks_language_not_reported_by_an_old_dashboard(tmp_path, monkeypatch) -> None:
    from renforge import dashboard_client

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    monkeypatch.setattr(
        dashboard_client,
        "launch_game",
        lambda *_args, **_kwargs: {
            "ok": True,
            "ready": True,
            "already_running": False,
            "current_label": "start",
            "via": "dashboard",
        },
    )
    launch = build_tool_wrappers(_MetadataToolRegistry())["renforge_launch"]

    result = launch(str(project), language="german")

    assert result["ok"] is True
    assert result["requested_language"] == "german"
    assert result["language_applied"] is False
    assert "did not report language support" in result["message"]
    assert result["via"] == "dashboard"


def test_launch_warns_when_a_delegated_language_uses_the_default_savedir(tmp_path, monkeypatch) -> None:
    from renforge import dashboard_client

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    monkeypatch.setattr(
        dashboard_client,
        "launch_game",
        lambda *_args, **_kwargs: {
            "ok": True,
            "ready": True,
            "requested_language": "german",
            "active_language": "german",
            "language_applied": True,
        },
    )
    launch = build_tool_wrappers(_MetadataToolRegistry())["renforge_launch"]

    default_savedir = launch(str(project), language="german")
    isolated = launch(str(project), language="german", savedir="temporary")

    assert "warning" in default_savedir
    assert "warning" not in isolated


def test_failed_delegated_launch_never_claims_a_language(tmp_path, monkeypatch) -> None:
    from renforge import dashboard_client

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    monkeypatch.setattr(
        dashboard_client,
        "launch_game",
        lambda *_args, **_kwargs: {
            "ok": False,
            "ready": False,
            "error": "dashboard refused",
            "language_applied": True,
        },
    )
    launch = build_tool_wrappers(_MetadataToolRegistry())["renforge_launch"]

    result = launch(str(project), language="german")

    assert result["ok"] is False
    assert result["language_applied"] is False
    assert "did not report language support" not in str(result.get("message", ""))


def test_reused_delegated_session_skips_the_persistence_warning(tmp_path, monkeypatch) -> None:
    from renforge import dashboard_client

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    monkeypatch.setattr(
        dashboard_client,
        "launch_game",
        lambda *_args, **_kwargs: {
            "ok": True,
            "ready": True,
            "already_running": True,
            "requested_language": "german",
            "active_language": "english",
            "language_applied": False,
        },
    )
    launch = build_tool_wrappers(_MetadataToolRegistry())["renforge_launch"]

    result = launch(str(project), language="german")

    assert result["already_running"] is True
    assert "warning" not in result


def test_old_dashboard_result_skips_the_persistence_warning(tmp_path, monkeypatch) -> None:
    from renforge import dashboard_client

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    monkeypatch.setattr(
        dashboard_client,
        "launch_game",
        lambda *_args, **_kwargs: {
            "ok": True,
            "ready": True,
            "already_running": False,
            "current_label": "start",
            "via": "dashboard",
        },
    )
    launch = build_tool_wrappers(_MetadataToolRegistry())["renforge_launch"]

    result = launch(str(project), language="german")

    assert "did not report language support" in result["message"]
    assert "warning" not in result


def test_delegated_launch_warns_for_default_savedir_sentinels(tmp_path, monkeypatch) -> None:
    from renforge import dashboard_client

    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    monkeypatch.setattr(
        dashboard_client,
        "launch_game",
        lambda *_args, **_kwargs: {
            "ok": True,
            "ready": True,
            "requested_language": "german",
            "active_language": "german",
            "language_applied": True,
        },
    )
    launch = build_tool_wrappers(_MetadataToolRegistry())["renforge_launch"]

    for sentinel in ("existing", "default"):
        result = launch(str(project), language="german", savedir=sentinel)
        assert "warning" in result, sentinel


def _fake_sdk(tmp_path: Path):
    from renforge.sdk import RenpySdk

    sdk_root = tmp_path / "sdk"
    sdk_root.mkdir()
    (sdk_root / "renpy.py").write_text(
        "import sys\nraise SystemExit(0)\n",
        encoding="utf-8",
    )
    return RenpySdk(version="8.5.3", root=sdk_root)


def _validate_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text(
        "label start:\n    return\n",
        encoding="utf-8",
    )
    return project


def test_validate_wrapper_normalizes_staged_paths(monkeypatch, tmp_path) -> None:
    import shutil

    project = _validate_project(tmp_path)
    sdk = _fake_sdk(tmp_path)
    monkeypatch.setattr(
        sdk_module,
        "get_or_install_sdk",
        lambda *args, **kwargs: sdk,
    )
    wrapper = build_tool_wrappers(_MetadataToolRegistry())["renforge_validate"]

    for staged_path in ("script.rpy", "game/script.rpy"):
        result = wrapper(
            str(project),
            staged={staged_path: "label start:\n    return\n# staged\n"},
            keep_shadow=True,
        )
        assert result["ok"] is True, result
        assert result["files"] == 1
        shadow_root = Path(result["shadow_path"])
        staged_file = shadow_root / "game" / "script.rpy"
        assert staged_file.read_text(encoding="utf-8").endswith("# staged\n")
        assert (project / "game" / "script.rpy").read_text(encoding="utf-8") == (
            "label start:\n    return\n"
        )
        assert not (project / ".renforge" / "editor-transactions").exists()
        shutil.rmtree(shadow_root, ignore_errors=True)


def test_validate_reports_media_placeholder_count(monkeypatch, tmp_path) -> None:
    import renforge.tools.validate as validate_tool

    project = _validate_project(tmp_path)
    (project / "game" / "bg.png").write_bytes(b"x" * 100)
    sdk = _fake_sdk(tmp_path)
    monkeypatch.setattr(
        sdk_module,
        "get_or_install_sdk",
        lambda *args, **kwargs: sdk,
    )

    result = validate_tool.validate_project(str(project))

    assert result["ok"] is True, result
    assert result["files"] == 2
    assert result["placeholders"] == 1
    assert result["bytes"] == (project / "game" / "script.rpy").stat().st_size


def test_validate_failure_with_placeholders_says_the_shadow_was_approximate(
    monkeypatch, tmp_path
) -> None:
    """Init code that reads media sees an empty file, so a failure names that cause."""
    import renforge.tools.validate as validate_tool
    from renforge.sdk import RenpySdk

    project = _validate_project(tmp_path)
    (project / "game" / "bg.png").write_bytes(b"x" * 100)
    sdk_root = tmp_path / "sdk"
    sdk_root.mkdir()
    # Stands in for a project whose init code rejects an empty image.
    (sdk_root / "renpy.py").write_text(
        "import pathlib, sys\n"
        "image = pathlib.Path(sys.argv[1]) / 'game' / 'bg.png'\n"
        "raise SystemExit(0 if image.stat().st_size else 1)\n",
        encoding="utf-8",
    )
    sdk = RenpySdk(version="8.5.3", root=sdk_root)
    monkeypatch.setattr(sdk_module, "get_or_install_sdk", lambda *args, **kwargs: sdk)

    monkeypatch.delenv("RENFORGE_SHADOW_MEDIA", raising=False)
    failed = validate_tool.validate_project(str(project))
    assert failed["ok"] is False and failed["placeholders"] == 1
    assert "RENFORGE_SHADOW_MEDIA=copy" in failed["hint"]

    monkeypatch.setenv("RENFORGE_SHADOW_MEDIA", "copy")
    faithful = validate_tool.validate_project(str(project))
    assert faithful["ok"] is True, faithful
    assert faithful["placeholders"] == 0
    assert "hint" not in faithful


def test_validate_cleanup_failure_after_a_failed_lint_still_gives_the_hint(
    monkeypatch, tmp_path
) -> None:
    """The lint verdict kept in `details.lint` gets the same hint as a normal result."""
    import renforge.editor.shadow as shadow
    import renforge.tools.validate as validate_tool
    from renforge.editor.exceptions import EditorError
    from renforge.sdk import RenpySdk

    project = _validate_project(tmp_path)
    (project / "game" / "bg.png").write_bytes(b"x" * 100)
    sdk_root = tmp_path / "sdk"
    sdk_root.mkdir()
    (sdk_root / "renpy.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    sdk = RenpySdk(version="8.5.3", root=sdk_root)
    monkeypatch.setattr(sdk_module, "get_or_install_sdk", lambda *args, **kwargs: sdk)
    monkeypatch.delenv("RENFORGE_SHADOW_MEDIA", raising=False)

    def _cleanup(_root: Path) -> None:
        raise EditorError("SHADOW_CLEANUP_FAILED", "could not remove the validation shadow project")

    monkeypatch.setattr(shadow, "remove_shadow_project", _cleanup)

    failed = validate_tool.validate_project(str(project))

    assert failed["code"] == "SHADOW_CLEANUP_FAILED"
    assert failed["details"]["lint"]["ok"] is False
    assert failed["details"]["lint"]["placeholders"] == 1
    assert "RENFORGE_SHADOW_MEDIA=copy" in failed["hint"]


def test_validate_hint_is_not_given_when_only_linked_files_are_placeholders(
    monkeypatch, tmp_path
) -> None:
    """Copy mode cannot replace linked-directory placeholders, so it is not suggested."""
    import os

    import pytest

    import renforge.editor.shadow as shadow
    import renforge.tools.validate as validate_tool
    from renforge.editor.exceptions import EditorError
    from renforge.sdk import RenpySdk

    project = _validate_project(tmp_path)
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "bg.png").write_bytes(b"x" * 100)
    try:
        os.symlink(assets, project / "game" / "images", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory links are unavailable")
    sdk_root = tmp_path / "sdk"
    sdk_root.mkdir()
    (sdk_root / "renpy.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    sdk = RenpySdk(version="8.5.3", root=sdk_root)
    monkeypatch.setattr(sdk_module, "get_or_install_sdk", lambda *args, **kwargs: sdk)
    monkeypatch.delenv("RENFORGE_SHADOW_MEDIA", raising=False)

    failed = validate_tool.validate_project(str(project))
    assert failed["ok"] is False and failed["placeholders"] == 1
    assert "hint" not in failed

    def _cleanup(_root: Path) -> None:
        raise EditorError("SHADOW_CLEANUP_FAILED", "could not remove the validation shadow project")

    monkeypatch.setattr(shadow, "remove_shadow_project", _cleanup)
    cleanup_failed = validate_tool.validate_project(str(project))
    assert cleanup_failed["details"]["lint"]["placeholders"] == 1
    assert "hint" not in cleanup_failed


def test_validate_hint_is_not_given_when_media_is_already_copied(monkeypatch) -> None:
    """In copy mode only linked-directory placeholders remain, and copy cannot reach them."""
    from renforge.editor.shadow import ShadowLintResult
    from renforge.tools.validate import _result_payload

    failed = ShadowLintResult(
        ok=False, returncode=1, timed_out=False, stdout="", stderr="", truncated=False, placeholders=2
    )
    monkeypatch.setenv("RENFORGE_SHADOW_MEDIA", "copy")
    payload = _result_payload(failed, checks=[], keep_shadow=False, sdk_version="8.5.3")
    assert payload["placeholders"] == 2
    assert "hint" not in payload


def test_validate_project_does_not_create_project_state(monkeypatch, tmp_path) -> None:
    import shutil

    import renforge.tools.validate as validate_tool

    project = _validate_project(tmp_path)
    sdk = _fake_sdk(tmp_path)
    monkeypatch.setattr(
        sdk_module,
        "get_or_install_sdk",
        lambda *args, **kwargs: sdk,
    )

    result = validate_tool.validate_project(str(project), keep_shadow=True)

    assert result["ok"] is True, result
    # Validation is read-only for the project: the SDK cache and the shadow
    # live elsewhere, so it must not create .renforge/ either.
    assert not (project / ".renforge").exists()
    shutil.rmtree(Path(result["shadow_path"]), ignore_errors=True)


def test_validate_wrapper_excludes_manifest_owned_artifacts(monkeypatch, tmp_path) -> None:
    from renforge.util.files import atomic_write_private_json, ensure_private_directory

    project = _validate_project(tmp_path)
    injected_name = "zzrenforge_custom_inject_deadbeef.rpy"
    (project / "game" / injected_name).write_text(
        "init python:\n    pass\n",
        encoding="utf-8",
    )
    nested = project / "game" / "scenes"
    nested.mkdir()
    (nested / injected_name).write_text(
        "init python:\n    pass\n# user file\n",
        encoding="utf-8",
    )
    control_dir = ensure_private_directory(project / ".renforge" / "control")
    atomic_write_private_json(
        control_dir / "artifacts.json",
        {
            "schema_version": 3,
            "session_id": "a" * 32,
            "project_root": str(project.resolve()),
            "bridge_info": "bridge.json",
            "sources": [
                {
                    "role": "bridge",
                    "basename": injected_name,
                    "sha256": "b" * 64,
                    "generated_siblings": [
                        injected_name + "c",
                        injected_name + "c.bak",
                    ],
                }
            ],
            "asset_tree": None,
        },
        max_bytes=1024 * 1024,
    )
    sdk = _fake_sdk(tmp_path)
    monkeypatch.setattr(
        sdk_module,
        "get_or_install_sdk",
        lambda *args, **kwargs: sdk,
    )
    wrapper = build_tool_wrappers(_MetadataToolRegistry())["renforge_validate"]

    result = wrapper(str(project), keep_shadow=True)

    assert result["ok"] is True, result
    # The injected root file is excluded; the nested user file with the same
    # basename must survive.
    assert result["files"] == 2
    shadow_root = Path(result["shadow_path"])
    assert (shadow_root / "game" / "scenes" / injected_name).is_file()
    # The returned path is the temporary root itself, so deleting it leaves no
    # empty RenForge directory behind.
    assert shadow_root.name.startswith("renforge-validate-")
    import shutil

    shutil.rmtree(shadow_root, ignore_errors=True)


def test_validate_never_uses_a_project_local_sdk(monkeypatch, tmp_path) -> None:
    from renforge.sdk import EngineRecord

    project = _validate_project(tmp_path)
    sdk = _fake_sdk(tmp_path)
    captured: dict[str, object] = {}

    def fake_sdk(version="stable", **kwargs):
        captured["version"] = version
        captured.update(kwargs)
        return sdk

    monkeypatch.setattr(sdk_module, "get_or_install_sdk", fake_sdk)
    wrapper = build_tool_wrappers(_MetadataToolRegistry())["renforge_validate"]

    result = wrapper(str(project))

    assert result["ok"] is True, result
    assert result["sdk_version"] == "8.5.3"
    # The game's recorded engine still picks the minor; SDKs inside the project never run.
    assert captured == {"version": "stable", "project_root": project.resolve(), "project_sdks": False,
                        "engine": EngineRecord(None)}

    captured.clear()
    explicit = wrapper(str(project), version="8.5.3")

    assert explicit["ok"] is True, explicit
    assert explicit["sdk_version"] == "8.5.3"
    assert captured == {"version": "8.5.3", "project_root": project.resolve(), "project_sdks": False,
                        "engine": EngineRecord(None)}


def test_validate_does_not_log_staged_source_text(monkeypatch, tmp_path) -> None:
    project = _validate_project(tmp_path)
    sdk = _fake_sdk(tmp_path)
    monkeypatch.setattr(sdk_module, "get_or_install_sdk", lambda *args, **kwargs: sdk)
    wrapper = build_tool_wrappers(_MetadataToolRegistry())["renforge_validate"]
    secret = "SECRET_STAGED_SOURCE_MUST_NOT_APPEAR"

    result = wrapper(
        str(project),
        staged={"script.rpy": f"label start:\n    '{secret}'\n    return\n"},
    )

    assert result["ok"] is True, result
    activity = (project / ".renforge" / "activity.jsonl").read_text(encoding="utf-8")
    assert secret not in activity
    assert "script.rpy" in activity


def test_validate_invalid_project_returns_structured_error(tmp_path) -> None:
    from renforge.tools.validate import validate_project

    result = validate_project(str(tmp_path / "missing"))

    assert result["ok"] is False
    assert result["code"] == "PROJECT_INVALID"
    assert "project_path" in result["details"]


def test_validate_wrapper_ignores_manifest_names_without_injected_prefix(
    monkeypatch, tmp_path
) -> None:
    from renforge.util.files import atomic_write_private_json, ensure_private_directory

    project = _validate_project(tmp_path)
    # A crafted or stale manifest must not be able to exclude user source.
    control_dir = ensure_private_directory(project / ".renforge" / "control")
    atomic_write_private_json(
        control_dir / "artifacts.json",
        {
            "schema_version": 3,
            "session_id": "a" * 32,
            "project_root": str(project.resolve()),
            "bridge_info": "bridge.json",
            "sources": [
                {
                    "role": "bridge",
                    "basename": "script.rpy",
                    "sha256": "b" * 64,
                    "generated_siblings": ["script.rpyc", "script.rpyc.bak"],
                }
            ],
            "asset_tree": None,
        },
        max_bytes=1024 * 1024,
    )
    sdk = _fake_sdk(tmp_path)
    monkeypatch.setattr(
        sdk_module,
        "get_or_install_sdk",
        lambda *args, **kwargs: sdk,
    )
    wrapper = build_tool_wrappers(_MetadataToolRegistry())["renforge_validate"]

    result = wrapper(str(project))

    assert result["ok"] is True, result
    assert result["files"] == 1


def test_validate_wrapper_excludes_known_injected_prefixes(monkeypatch, tmp_path) -> None:
    project = _validate_project(tmp_path)
    (project / "game" / "zzrenforge_bridge_deadbeef.rpy").write_text(
        "init python:\n    pass\n",
        encoding="utf-8",
    )
    injected_assets = project / "game" / "zzrenforge_editor_deadbeef"
    injected_assets.mkdir()
    (injected_assets / "font.ttf").write_bytes(b"font")
    sdk = _fake_sdk(tmp_path)
    monkeypatch.setattr(
        sdk_module,
        "get_or_install_sdk",
        lambda *args, **kwargs: sdk,
    )
    wrapper = build_tool_wrappers(_MetadataToolRegistry())["renforge_validate"]

    result = wrapper(str(project))

    assert result["ok"] is True, result
    assert result["files"] == 1


def test_validate_wrapper_returns_editor_error_measurements(monkeypatch, tmp_path) -> None:
    project = _validate_project(tmp_path)
    sdk = _fake_sdk(tmp_path)
    monkeypatch.setattr(
        sdk_module,
        "get_or_install_sdk",
        lambda *args, **kwargs: sdk,
    )
    monkeypatch.setenv("RENFORGE_SHADOW_MAX_FILES", "1")
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    wrapper = build_tool_wrappers(_MetadataToolRegistry())["renforge_validate"]

    result = wrapper(str(project), staged={"extra.rpy": "label extra:\n    return\n"})

    assert result["ok"] is False
    assert isinstance(result["error"], str)
    assert result["code"] == "SHADOW_QUOTA_EXCEEDED"
    details = result["details"]
    assert set(details) == {
        "files",
        "bytes",
        "directories",
        "max_files",
        "max_bytes",
        "max_dirs",
        "offending_path",
        "offending_size",
        "largest_path",
        "largest_size",
    }
    assert details["files"] == 2
    assert details["max_files"] == 1
    assert details["max_bytes"] == 500 * 1024 * 1024
    assert details["max_dirs"] == 50_000
    assert details["offending_path"] == "game/extra.rpy"
    assert details["offending_size"] == len("label extra:\n    return\n")
    assert details["bytes"] >= details["offending_size"]
    assert details["largest_path"] == "game"
    assert details["largest_size"] > 0
    assert result["checks"] == ["lint"]

    invalid = wrapper(str(project), staged={"../escape.rpy": "x"})
    assert invalid["ok"] is False
    assert isinstance(invalid["error"], str)
    assert invalid["code"] == "SHADOW_PATH_INVALID"

    unsupported = wrapper(str(project), checks=["assets"])
    assert unsupported["ok"] is False
    assert isinstance(unsupported["error"], str)
    assert unsupported["code"] == "VALIDATE_CHECKS_UNSUPPORTED"


def test_validate_reports_a_malformed_renforge_json_pin(monkeypatch, tmp_path) -> None:
    project = _validate_project(tmp_path)
    (project / "renforge.json").write_text('{"renpy_version": "8.5"}', encoding="utf-8")
    monkeypatch.setattr(sdk_module, "get_or_install_sdk",
                        lambda *_a, **_k: pytest.fail("must not resolve an SDK for a malformed pin"))
    wrapper = build_tool_wrappers(_MetadataToolRegistry())["renforge_validate"]

    result = wrapper(str(project))

    assert result["ok"] is False
    assert result["code"] == "INVALID_RENPY_VERSION"
    assert "renpy_version" in result["error"]
    assert result["checks"] == ["lint"]
    assert result["details"] == {"version": "stable", "source": "renforge.json", "value": "8.5",
                                 "project_path": str(project)}
    # The same fields as every other path's refusal.
    assert result["phase"] == "checking_runtime_compatibility"
    assert result["suggested_fix"]
    assert result["message"] == result["error"]


def test_validate_refuses_a_project_on_an_engine_older_than_8(monkeypatch, tmp_path) -> None:
    """The shadow lint needs Ren'Py 8; a project that records 7.x is refused, as a launch is."""
    project = _validate_project(tmp_path)
    (project / "renforge.json").write_text('{"renpy_version": "7.4.11"}', encoding="utf-8")
    monkeypatch.setattr(sdk_module, "get_or_install_sdk",
                        lambda *_a, **_k: pytest.fail("must not resolve an SDK below 8.0"))
    wrapper = build_tool_wrappers(_MetadataToolRegistry())["renforge_validate"]

    result = wrapper(str(project))

    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_RENPY_VERSION"
    assert result["details"]["project_path"] == str(project)
    assert result["details"]["minimum_version"] == "8.0.0"
    assert result["checks"] == ["lint"]
