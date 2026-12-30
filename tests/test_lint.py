from renforge.lint import parse_lint_output


def test_parse_lint_output_accepts_multiple_known_formats() -> None:
    output = "\n".join(
        [
            "game/script.rpy:12: warning: label is unreachable",
            "game/script.rpy:42: [error] menu choice has no default",
            "game/script.rpy:55: [INFO] Informational message",
        ]
    )
    diagnostics = parse_lint_output(output)

    assert diagnostics[0]["file"] == "game/script.rpy"
    assert diagnostics[0]["line"] == 12
    assert diagnostics[0]["severity"] == "warning"
    assert diagnostics[0]["message"] == "label is unreachable"

    assert diagnostics[1]["line"] == 42
    assert diagnostics[1]["severity"] == "error"
    assert diagnostics[1]["message"] == "menu choice has no default"

    assert diagnostics[2]["severity"] == "info"
    assert diagnostics[2]["message"] == "Informational message"


def test_parse_lint_output_reads_renpy_8_lines() -> None:
    # Ren'Py 8 prints "file:line message", with no colon after the line number.
    output = "\n".join(
        [
            "game/demo/main.rpy:2 The jump is to nonexistent label 'nowhere'.",
            "",
            "The game contains 132 menus, 215 images, and 67 screens.",
        ]
    )
    assert parse_lint_output(output) == [
        {
            "file": "game/demo/main.rpy",
            "line": 2,
            "severity": "warning",
            "message": "The jump is to nonexistent label 'nowhere'.",
        },
    ]


def test_parse_lint_output_keeps_an_explicit_severity_on_renpy_8_lines() -> None:
    output = "game/demo/main.rpy:12 error: The call is to nonexistent label 'nowhere'."
    assert parse_lint_output(output) == [
        {
            "file": "game/demo/main.rpy",
            "line": 12,
            "severity": "error",
            "message": "The call is to nonexistent label 'nowhere'.",
        },
    ]


def test_parse_lint_output_unknown_lines_are_ignored() -> None:
    output = "\n".join(
        [
            "unstructured diagnostic line without a recognized format",
            "this line is not parseable",
        ]
    )
    diagnostics = parse_lint_output(output)
    assert diagnostics == []


def test_parse_lint_output_parses_sections_with_file_line_details() -> None:
    output = "\n".join(
        [
            "Orphan Translations",
            "game/script.rpy:33:",
            "    The default translation entry is orphaned.",
            "  game/other.rpy:77: [warning] old translation key",
            "This note should be ignored",
        ]
    )
    diagnostics = parse_lint_output(output)

    assert diagnostics[0]["file"] == "game/script.rpy"
    assert diagnostics[0]["line"] == 33
    assert diagnostics[0]["severity"] == "warning"
    assert diagnostics[0]["message"] == "The default translation entry is orphaned."

    assert diagnostics[1]["file"] == "game/other.rpy"
    assert diagnostics[1]["line"] == 77
    assert diagnostics[1]["severity"] == "warning"
    assert diagnostics[1]["message"] == "old translation key"


def test_parse_lint_output_parses_orphan_translation_file_blocks() -> None:
    output = "\n".join(
        [
            "Orphan Translations:",
            "",
            "game/tl/french/script.rpy:",
            "    * line     9 (id start)",
        ]
    )
    diagnostics = parse_lint_output(output)

    assert diagnostics == [
        {
            "file": "game/tl/french/script.rpy",
            "line": 9,
            "severity": "warning",
            "message": "Orphan Translations (id start)",
        }
    ]


def test_run_lint_runs_with_a_disposable_home_and_save_location(tmp_path, monkeypatch) -> None:
    """Ren'Py writes persistent data on every start, lint included."""
    from pathlib import Path
    from types import SimpleNamespace

    from renforge import lint, sdk
    from renforge.save_isolation import TOOL_SAVES_ADAPTER_FILENAME

    (tmp_path / "game").mkdir()
    seen: dict = {}

    def fake_run(command, *, timeout, env=None):
        seen["env"] = dict(env or {})
        adapter_dir = Path(env["RENPY_SEARCHPATH"].split("::", 1)[0])
        seen["adapter"] = (adapter_dir / TOOL_SAVES_ADAPTER_FILENAME).is_file()
        return SimpleNamespace(returncode=0, timed_out=False, stdout="", stderr="")

    monkeypatch.setattr(sdk, "get_or_install_sdk", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(lint.RenpyProject, "lint_command", lambda self, sdk: ["renpy", "lint"])
    monkeypatch.setattr(lint, "run_command", fake_run)

    assert lint.run_lint(tmp_path)["ok"] is True
    assert Path(seen["env"]["HOME"]) != Path.home()
    assert seen["env"]["RENFORGE_SAVEDIR"]
    assert seen["adapter"] is True
