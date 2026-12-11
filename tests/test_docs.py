from pathlib import Path

from renforge.docs import _TextExtractor


def test_text_extractor_strips_tags_and_scripts() -> None:
    html = (
        "<html><head><title>Menus</title>"
        "<style>.x{color:red}</style><script>var a=1;</script></head>"
        "<body><h1>The menu statement</h1><p>Displays a menu of choices.</p></body></html>"
    )
    parser = _TextExtractor()
    parser.feed(html)
    text = parser.text()

    assert parser.title == "Menus"
    assert "The menu statement" in text
    assert "Displays a menu of choices." in text
    assert "var a=1" not in text  # script content dropped
    assert "color:red" not in text  # style content dropped


def test_mcp_safety_docs_include_runtime_mutations() -> None:
    text = (Path(__file__).parents[1] / "docs" / "MCP.md").read_text(encoding="utf-8")
    safety = text.split("## Writes and safety", 1)[1].split("\n## ", 1)[0]

    assert "`renforge_control`" in safety
    assert "`renforge_saves`" in safety
    assert "POLICY.md" in safety or "authorize=true" in safety
    assert "savedir=existing" in safety


def test_mcp_docs_cover_save_isolation_recipes() -> None:
    text = (Path(__file__).parents[1] / "docs" / "MCP.md").read_text(encoding="utf-8")
    isolation = text.split("## Save isolation", 1)[1].split("\n## ", 1)[0]
    assert "session_id" in isolation
    assert "list_user" in isolation
    assert 'action="import"' in isolation
    assert 'savedir="temporary"' in isolation
    assert "authorize=true" in isolation
    assert "bind-mount" in isolation


def test_mcp_docs_document_shadow_validation_limits_and_links() -> None:
    text = (Path(__file__).parents[1] / "docs" / "MCP.md").read_text(encoding="utf-8")

    assert "`renforge_validate`" in text
    assert "clean shadow copy" in text.lower()
    assert "RENFORGE_SHADOW_MAX_FILES" in text
    assert "RENFORGE_SHADOW_MAX_BYTES" in text
    assert "RENFORGE_SHADOW_MAX_DIRS" in text
    assert "RENFORGE_SHADOW_MEDIA" in text
    assert "SHADOW_QUOTA_EXCEEDED" in text
    assert "skipped_links" in text
    assert "complete=false" in text
    assert "linked_directory_with_source" in text
    assert "linked_directory_uninspectable" in text
    assert "linked_directory_assets_placeholders" in text
    assert "zero-byte placeholder" in text
    assert "keep_shadow=true" in text
    assert ".renforge/activity.jsonl" in text


def test_runtime_policy_docs_cover_model_and_compatibility() -> None:
    root = Path(__file__).parents[1]
    policy = (root / "docs" / "POLICY.md").read_text(encoding="utf-8")
    mcp = (root / "docs" / "MCP.md").read_text(encoding="utf-8")

    assert "ToolAnnotations" in policy
    assert "RENFORGE_POLICY=off" in policy
    assert "RENFORGE_POLICY=enforce" in policy
    assert "authorize=true" in policy
    assert "POLICY_DENIED" in policy
    assert "`renforge_eval`" in policy
    assert "`renforge_run_scenario`" in policy
    assert "docs/POLICY.md" in (root / "README.md").read_text(encoding="utf-8")
    assert "POLICY.md" in mcp


def test_public_god_mode_tools_and_workflow_are_documented() -> None:
    root = Path(__file__).parents[1]
    docs = (root / "docs" / "MCP.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    public_tools = (
        "renforge_inspect_screen",
        "renforge_control",
        "renforge_send_input",
        "renforge_saves",
        "renforge_get_errors",
        "renforge_wait_until",
    )

    # Full tool catalogue + workflow live in the MCP guide; the README stays
    # install-first and only needs a clear pointer to that guide.
    for tool in public_tools:
        assert f"`{tool}`" in docs

    for marker in (
        "renforge_launch(project_path=project)",
        "edit game/script.rpy",
        'action="reload_script"',
        "renforge_wait_until",
        "renforge_screenshot(project_path=project)",
        'slot="branch-a"',
        'text="Branch B"',
        "renforge_get_errors(project_path=project)",
    ):
        assert marker in docs

    assert 'include=["metrics", "audio"]' in docs
    assert "docs/MCP.md" in readme
    assert "full tool catalogue" in readme.lower()


def test_json_dump_compatibility_strategy_is_documented() -> None:
    root = Path(__file__).parents[1]
    architecture = (root / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    dump_docs = (root / "src" / "renforge" / "dump.py").read_text(encoding="utf-8")

    assert "compile --json-dump" in architecture
    assert "RENPY_SEARCHPATH" in architecture
    assert "`.rpe` adapter" in architecture
    assert "8.5.3" in architecture
    assert "8.4.1" in architecture
    assert "Node" in architecture
    assert "read-only" in architecture
    assert "dump.py" in architecture
    assert "namemap itself stays Node-keyed" in architecture
    assert "adapter still normalizes" in architecture
    assert "Older string-keyed dumps (Ren'Py 8.4 and earlier)" not in architecture
    assert "where the adapter is a no-op" not in architecture
    assert "8.4.1" in dump_docs
    assert "namemap itself" in dump_docs and "stays Node-keyed" in dump_docs
    assert "String-keyed namemaps (Ren'Py 8.4 and earlier" not in dump_docs
    assert "RENPY_SEARCHPATH" in changelog
    assert "dump.py" in changelog
