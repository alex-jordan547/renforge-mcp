from __future__ import annotations

import hashlib
import json
import os
import socket
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from renforge.editor import EditorCoordinator, RuntimeProbe
from renforge.editor.coordinator import expected_measurement_method
from renforge.editor.exceptions import EditorError
from renforge.editor.source import peek_statement_kind
from renforge.project import RenpyProject
from renforge.sdk import RenpySdk


class _Probe(RuntimeProbe):
    def __init__(self, *, observe_reply: dict[str, Any], attest_reply: dict[str, Any] | None = None):
        self.observe_reply = observe_reply
        self.attest_reply = attest_reply or {"ok": True, "state": "all_targets_attested"}
        self.observe_calls: list[dict[str, Any]] = []
        self.attest_calls: list[dict[str, Any]] = []
        self._observe_counter = 0

    def observe(self, runtime_key: dict[str, Any], *, deadline: float) -> dict[str, Any]:
        self._observe_counter += 1
        self.observe_calls.append({"runtime_key": runtime_key, "deadline": deadline})
        reply = dict(self.observe_reply)
        frame_id = reply.get("frame_id")
        if isinstance(frame_id, str):
            reply["frame_id"] = f"{frame_id}-{self._observe_counter}"
        return reply

    def attest(
        self,
        *,
        transaction_id: str,
        script_generation: int,
        deadline: float,
        expected_targets: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.attest_calls.append(
            {
                "transaction_id": transaction_id,
                "script_generation": script_generation,
                "deadline": deadline,
                "expected_targets": expected_targets,
            }
        )
        return dict(self.attest_reply)


def _make_project(tmp_path: Path) -> tuple[RenpyProject, Path]:
    root = tmp_path / "project"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    textbutton "Play" id "start_btn" xpos 12 ypos 10 action NullAction()\n',
        encoding="utf-8",
    )
    return RenpyProject(root), source


def _make_sdk(tmp_path: Path) -> RenpySdk:
    sdk_root = tmp_path / "sdk"
    sdk_root.mkdir(parents=True)
    # A ``renpy.py`` launcher, never ``renpy.sh``: the SDK resolver only accepts
    # ``renpy.exe`` or ``renpy.py`` on Windows, and runs the ``.py`` form through
    # ``sys.executable`` on every platform. ``lint`` runs against the *shadow*
    # copy, so these fixture flags are read from the copied project root.
    launcher = sdk_root / "renpy.py"
    launcher.write_text(
        "import pathlib\n"
        "import sys\n"
        "import time\n"
        "\n"
        "project = pathlib.Path(sys.argv[1])\n"
        "if (sys.argv[2] if len(sys.argv) > 2 else '') != 'lint':\n"
        "    raise SystemExit(0)\n"
        "if (project / '.lint_sleep').is_file():\n"
        "    time.sleep(5)\n"
        "for name, stream in (('.lint_stderr', sys.stderr), ('.lint_stdout', sys.stdout)):\n"
        "    fixture = project / name\n"
        "    if fixture.is_file():\n"
        "        stream.write(fixture.read_text(encoding='utf-8'))\n"
        "if (project / '.lint_touch').is_file():\n"
        "    (project / 'game' / '_shadow_artifact.txt').write_text('touch\\n', encoding='utf-8')\n"
        "if (project / '.lint_fail').is_file():\n"
        "    sys.stderr.write('lint-failed\\n')\n"
        "    # Real Ren'Py lint exits 0 on reported errors unless --error-code\n"
        "    # is passed; model that so a missing flag turns this test red.\n"
        "    if '--error-code' in sys.argv:\n"
        "        raise SystemExit(1)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    return RenpySdk(version="8.5.3", root=sdk_root)


def _recv_json(sock: socket.socket) -> dict[str, Any]:
    data = bytearray()
    while not data.endswith(b"\n"):
        chunk = sock.recv(65536)
        if not chunk:
            break
        data.extend(chunk)
    assert data, "expected response line"
    return json.loads(data.decode("utf-8"))


def _send_json(sock: socket.socket, payload: dict[str, Any]) -> None:
    sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))


def _write_recovered_staged_transaction(
    transaction_root: Path,
    *,
    transaction_id: str,
    state: str,
    original_bytes: bytes,
    staged_bytes: bytes,
    generation: int = 1,
    source_relative_path: str = "script.rpy",
    session_id: str = "recovery-session",
) -> None:
    tx_dir = transaction_root / transaction_id
    original_path = tx_dir / "original" / Path(source_relative_path)
    staged_path = tx_dir / "staged" / Path(source_relative_path)
    original_path.parent.mkdir(parents=True, exist_ok=True)
    staged_path.parent.mkdir(parents=True, exist_ok=True)
    original_path.write_bytes(original_bytes)
    staged_path.write_bytes(staged_bytes)
    manifest = {
        "schema_version": 1,
        "transaction_id": transaction_id,
        "session_id": session_id,
        "state": state,
        "source_relative_path": source_relative_path,
        "generation": generation,
        "original_sha256": hashlib.sha256(original_bytes).hexdigest(),
        "staged_sha256": hashlib.sha256(staged_bytes).hexdigest(),
        "expected_targets": [],
        "uncertain_paths": [],
        "diagnostics": {},
    }
    manifest_path = tx_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")


def _auth(sock: socket.socket, endpoint: Any, *, nonce: str = "nonce") -> dict[str, Any]:
    _send_json(
        sock,
        {
            "protocol": "renforge-editor",
            "version": 1,
            "token": endpoint.token,
            "client_nonce": nonce,
        },
    )
    auth = _recv_json(sock)
    assert auth["ok"] is True
    return auth


def _base_observation(script_generation: int = 4) -> dict[str, Any]:
    runtime_key = {
        "screen": "test_screen",
        "invocation_path": "test_screen",
        "widget_id": "start_btn",
        "source_location": ["script.rpy", 2],
        "instance_discriminator": {"kind": "singleton", "instance_count": 1},
        "ancestry": [
            {
                "index": 0,
                "type": "ScreenDisplayable",
                "source_location": ["script.rpy", 1],
                "screen_owner": "test_screen",
                "crop_state": "none",
                "editor_owned": False,
            },
            {
                "index": 1,
                "type": "Button",
                "source_location": ["script.rpy", 2],
                "screen_owner": "test_screen",
                "crop_state": "none",
                "editor_owned": False,
            },
        ],
    }
    return {
        "runtime_key": runtime_key,
        "rect": [12, 10, 120, 40],
        "measurement_method": "focus_list",
        "frame_id": "overlay-frame-1",
        "script_generation": script_generation,
        "object_id": "obj-overlay",
    }


def _analyze(sock: socket.socket, auth: dict[str, Any], observation: dict[str, Any], request_id: str = "an-1") -> dict[str, Any]:
    _send_json(
        sock,
        {
            "protocol": "renforge-editor",
            "version": 1,
            "connection_id": auth["connection_id"],
            "request_id": request_id,
            "command": "analyze_target",
            "payload": {"observation": observation},
        },
    )
    return _recv_json(sock)


# Explicit CI recv budget for the commit helper. The fixture SDK lint is a
# trivial subprocess, but loaded Windows runners can still exceed the 2s
# create_connection default used by most tests. Non-commit paths keep 2s.
_COMMIT_SOCKET_TIMEOUT_SECONDS = 10.0


def _commit(
    sock: socket.socket,
    auth: dict[str, Any],
    analysis: dict[str, Any],
    *,
    x: int,
    y: int,
    w: int | None = None,
    h: int | None = None,
    dry_run: bool = False,
    request_id: str = "co-1",
) -> dict[str, Any]:
    # Temporarily raise the socket timeout so slow Windows CI hosts can finish
    # the commit path (including fixture shadow lint) without client timeouts.
    previous_timeout = sock.gettimeout()
    sock.settimeout(max(float(previous_timeout or 0.0), _COMMIT_SOCKET_TIMEOUT_SECONDS))
    try:
        payload: dict[str, Any] = {
            "session_id": auth["session_id"],
            "intents": [
                {
                    "analysis_id": analysis["result"]["analysis_id"],
                    "source_key": analysis["result"]["source_key"],
                    "x": x,
                    "y": y,
                    **({"w": w, "h": h} if w is not None and h is not None else {}),
                }
            ],
        }
        if dry_run:
            payload["dry_run"] = True
        _send_json(
            sock,
            {
                "protocol": "renforge-editor",
                "version": 1,
                "connection_id": auth["connection_id"],
                "request_id": request_id,
                "command": "commit",
                "payload": payload,
            },
        )
        return _recv_json(sock)
    finally:
        sock.settimeout(previous_timeout)


def _commit_status(sock: socket.socket, auth: dict[str, Any], transaction_id: str, request_id: str = "st-1") -> dict[str, Any]:
    _send_json(
        sock,
        {
            "protocol": "renforge-editor",
            "version": 1,
            "connection_id": auth["connection_id"],
            "request_id": request_id,
            "command": "commit_status",
            "payload": {"transaction_id": transaction_id},
        },
    )
    return _recv_json(sock)


def _wait_for_commit_state(
    sock: socket.socket,
    auth: dict[str, Any],
    transaction_id: str,
    expected_state: str,
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    attempt = 0
    last_status: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last_status = _commit_status(
            sock,
            auth,
            transaction_id,
            request_id=f"wait-{transaction_id}-{attempt}",
        )
        assert last_status["ok"] is True
        if last_status["result"]["state"] == expected_state:
            return last_status
        attempt += 1
        time.sleep(0.05)
    raise AssertionError(
        f"transaction {transaction_id} did not reach {expected_state!r}: {last_status!r}"
    )


def test_analyze_target_returns_lock_reasons_for_runtime_denials(tmp_path: Path) -> None:
    project, _ = _make_project(tmp_path)
    observation = _base_observation()
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-1",
            "object_id": "obj-independent",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)

            cases = [
                (
                    "layout-container",
                    lambda o: o["runtime_key"]["ancestry"].insert(
                        1,
                        {
                            **o["runtime_key"]["ancestry"][1],
                            "type": "MultiBox",
                            "layout": "vertical",
                        },
                    ),
                    "CONTAINER_POSITION_UNSUPPORTED",
                ),
                (
                    "unknown-ancestor-type",
                    lambda o: o["runtime_key"]["ancestry"].__setitem__(
                        1,
                        {
                            **o["runtime_key"]["ancestry"][1],
                            "type": "UnknownWidget",
                        },
                    ),
                    "ANCESTRY_TYPE_UNPROVEN",
                ),
                (
                    "loop-instance",
                    lambda o: o["runtime_key"].__setitem__(
                        "instance_discriminator",
                        {"kind": "loop", "instance_count": 1},
                    ),
                    "LOOP_INSTANCE_UNSUPPORTED",
                ),
                (
                    "repeated-use-instance",
                    lambda o: o["runtime_key"].__setitem__(
                        "instance_discriminator",
                        {"kind": "use", "repeated": True, "instance_count": 1},
                    ),
                    "REPEATED_USE_UNSUPPORTED",
                ),
                (
                    # Issue #44 unlocked a single viewport; two compose two
                    # scroll offsets and were never measured.
                    "nested-viewport-ancestor",
                    lambda o: o["runtime_key"].__setitem__(
                        "ancestry",
                        [
                            o["runtime_key"]["ancestry"][0],
                            {**o["runtime_key"]["ancestry"][0], "index": 1, "type": "Viewport"},
                            {**o["runtime_key"]["ancestry"][0], "index": 2, "type": "Viewport"},
                            o["runtime_key"]["ancestry"][1],
                        ],
                    ),
                    "NESTED_VIEWPORT_UNSUPPORTED",
                ),
                (
                    "crop-state",
                    lambda o: o["runtime_key"]["ancestry"].__setitem__(
                        1,
                        {
                            **o["runtime_key"]["ancestry"][1],
                            "crop_state": "crop",
                        },
                    ),
                    "CROP_ANCESTRY_UNSUPPORTED",
                ),
                (
                    # Issue #45 unlocks pure transform_crop; composite stays locked.
                    "transform-crop-composite-state",
                    lambda o: o["runtime_key"]["ancestry"].__setitem__(
                        1,
                        {
                            **o["runtime_key"]["ancestry"][1],
                            "crop_state": "transform_crop_composite",
                        },
                    ),
                    "TRANSFORM_CROP_COMPOSITE_UNSUPPORTED",
                ),
            ]

            for index, (_name, mutate, expected_code) in enumerate(cases, start=1):
                sample = json.loads(json.dumps(observation))
                mutate(sample)
                reply = _analyze(sock, auth, sample, request_id=f"an-{index}")
                assert reply["ok"] is True
                assert reply["result"]["capabilities"] == {"move": False, "resize": False}
                assert reply["result"]["lock_reason"]["code"] == expected_code
    finally:
        coordinator.close()


def test_analyze_target_normalizes_game_prefixed_source_location(tmp_path: Path) -> None:
    project, _ = _make_project(tmp_path)
    observation = _base_observation()
    observation["runtime_key"]["source_location"] = ["game/script.rpy", 2]
    observation["rect"] = [112, 110, 120, 40]
    for ancestor in observation["runtime_key"]["ancestry"]:
        ancestor["source_location"] = ["game/script.rpy", ancestor["source_location"][1]]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-3",
            "object_id": "obj-independent-3",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            reply = _analyze(sock, auth, observation, request_id="an-game-prefix")
            assert reply["ok"] is True
            assert reply["result"]["lock_reason"] is None
            source_key = reply["result"]["source_key"]
            assert source_key["relative_path"] == "script.rpy"
            assert reply["result"]["original_position"] == [12, 10]
            for ancestor in source_key["ancestry"]:
                assert ancestor["source_location"][0] == "script.rpy"
    finally:
        coordinator.close()


def test_button_statement_dispatches_through_analyze_and_commit(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    source.write_text(
        "screen test_screen:\n"
        '    button id "button_target" xpos 12 ypos 10:\n'
        '        text "Child content" xpos 7\n'
        "        action NullAction()\n",
        encoding="utf-8",
    )
    observation = _base_observation()
    observation["runtime_key"]["widget_id"] = "button_target"
    observation["rect"] = [12, 10, 120, 40]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-button-frame",
            "object_id": "obj-independent-button",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-button")
            assert analysis["ok"] is True
            assert analysis["result"]["lock_reason"] is None
            assert analysis["result"]["original_position"] == [12, 10]
            assert analysis["result"]["source_key"]["statement_kind"] == "button"

            commit = _commit(sock, auth, analysis, x=333, y=444, request_id="co-button")
            assert commit["ok"] is True
            assert source.read_text(encoding="utf-8") == (
                "screen test_screen:\n"
                '    button id "button_target" xpos 333 ypos 444:\n'
                '        text "Child content" xpos 7\n'
                "        action NullAction()\n"
            )
    finally:
        coordinator.close()


def test_commit_dry_run_returns_diff_without_side_effects(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    baseline = source.read_bytes()
    observation = _base_observation()
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-dry-run-frame",
            "object_id": "obj-independent-dry-run",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    transaction_root = coordinator._transaction_root
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-dry")
            assert analysis["ok"] is True

            dry = _commit(
                sock,
                auth,
                analysis,
                x=333,
                y=444,
                dry_run=True,
                request_id="co-dry",
            )
            assert dry["ok"] is True
            preview = dry["result"]
            assert preview["dry_run"] is True
            assert preview["state"] == "dry_run"
            assert preview["source_relative_path"] == "script.rpy"
            assert preview["changed"] is True
            assert preview["diff_format"] == "unified"
            assert preview["diff_encoding"] == "utf-8"
            assert preview["diff_truncated"] is False
            assert preview["diff_bytes"] == len(preview["diff"].encode("utf-8"))
            assert preview["original_sha256"] == hashlib.sha256(baseline).hexdigest()
            assert preview["staged_sha256"] != preview["original_sha256"]
            assert "--- a/script.rpy\n" in preview["diff"]
            assert "+++ b/script.rpy\n" in preview["diff"]
            assert (
                '-    textbutton "Play" id "start_btn" xpos 12 ypos 10 action NullAction()'
                in preview["diff"]
            )
            assert (
                '+    textbutton "Play" id "start_btn" xpos 333 ypos 444 action NullAction()'
                in preview["diff"]
            )

            # A dry run must not write source, register a transaction, or
            # persist a transaction directory/manifest for the attempt.
            assert source.read_bytes() == baseline
            assert list(transaction_root.iterdir()) == []
            assert coordinator._transactions == {}

            real = _commit(
                sock,
                auth,
                analysis,
                x=333,
                y=444,
                request_id="co-real",
            )
            assert real["ok"] is True
            assert real["result"]["state"] == "published"
            committed = source.read_bytes()
            assert committed == baseline.replace(b"xpos 12", b"xpos 333").replace(
                b"ypos 10", b"ypos 444"
            )
            # The preview described exactly the change the real commit wrote.
            assert preview["staged_sha256"] == hashlib.sha256(committed).hexdigest()
    finally:
        coordinator.close()


def test_dry_run_diff_handles_identical_binary_and_truncation(tmp_path: Path) -> None:
    from renforge.editor.coordinator import (
        DRY_RUN_DIFF_MAX_BYTES,
        _TransactionRecord,
        _dry_run_result,
    )

    def record(original: bytes, staged: bytes) -> Any:
        return _TransactionRecord(
            transaction_id="dry-run-unit",
            source_relative_path="script.rpy",
            source_absolute_path=tmp_path / "script.rpy",
            original_bytes=original,
            staged_bytes=staged,
            original_sha256=hashlib.sha256(original).hexdigest(),
            staged_sha256=hashlib.sha256(staged).hexdigest(),
            generation=1,
            expected_targets=[],
        )

    unchanged = _dry_run_result(record(b"same\n", b"same\n"))
    assert unchanged["changed"] is False
    assert unchanged["diff"] == ""
    assert unchanged["diff_bytes"] == 0
    assert unchanged["diff_truncated"] is False

    binary = _dry_run_result(record(b"\xff\xfe\x00", b"\xff\xfe\x01"))
    assert binary["changed"] is True
    assert "\ufffd" in binary["diff"]
    assert binary["diff_encoding"] == "utf-8"

    original = b"".join(b"line %d\n" % index for index in range(10000))
    staged = b"".join(b"line %d preview\n" % index for index in range(10000))
    large = _dry_run_result(record(original, staged))
    import difflib

    from renforge.editor.coordinator import _diff_input_lines

    full_diff = "".join(
        difflib.unified_diff(
            _diff_input_lines(original.decode("utf-8")),
            _diff_input_lines(staged.decode("utf-8")),
            fromfile="a/script.rpy",
            tofile="b/script.rpy",
            n=3,
        )
    )
    assert large["diff_truncated"] is True
    assert large["diff_bytes"] == len(full_diff.encode("utf-8"))
    assert large["diff_bytes"] > DRY_RUN_DIFF_MAX_BYTES
    assert len(large["diff"].encode("utf-8")) <= DRY_RUN_DIFF_MAX_BYTES
    assert large["diff"].startswith("--- a/script.rpy\n+++ b/script.rpy\n")
    # A truncated diff is a prefix of the real one, never a rewritten report.
    assert full_diff.startswith(large["diff"])
    assert large["changed"] is True
    assert "-line 0\n" in large["diff"]
    assert "+line 0 preview\n" in full_diff
    assert large["diff"].endswith("\n")


def test_dry_run_diff_marks_missing_trailing_newline(tmp_path: Path) -> None:
    from renforge.editor.coordinator import _TransactionRecord, _dry_run_result

    def record(original: bytes, staged: bytes) -> Any:
        return _TransactionRecord(
            transaction_id="dry-run-newline",
            source_relative_path="script.rpy",
            source_absolute_path=tmp_path / "script.rpy",
            original_bytes=original,
            staged_bytes=staged,
            original_sha256=hashlib.sha256(original).hexdigest(),
            staged_sha256=hashlib.sha256(staged).hexdigest(),
            generation=1,
            expected_targets=[],
        )

    preview = _dry_run_result(record(b"alpha\nbeta", b"alpha\nBETA\n"))

    assert "-beta+BETA" not in preview["diff"]
    assert "-beta\n\\ No newline at end of file\n" in preview["diff"]
    assert "+BETA\n" in preview["diff"]
    assert preview["diff_bytes"] == len(preview["diff"].encode("utf-8"))


def test_commit_refuses_stale_source_and_duplicate_intent_ids(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    observation = _base_observation()
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-2",
            "object_id": "obj-independent-2",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-ok")
            assert analysis["result"]["lock_reason"] is None
            source.write_text(
                source.read_text(encoding="utf-8") + "# external change\n",
                encoding="utf-8",
            )
            stale = _commit(sock, auth, analysis, x=200, y=201, request_id="co-stale")
            assert stale["ok"] is False
            assert stale["error"]["code"] == "STALE_SOURCE"

            _send_json(
                sock,
                {
                    "protocol": "renforge-editor",
                    "version": 1,
                    "connection_id": auth["connection_id"],
                    "request_id": "co-dup",
                    "command": "commit",
                    "payload": {
                        "session_id": auth["session_id"],
                        "intents": [
                            {
                                "analysis_id": analysis["result"]["analysis_id"],
                                "source_key": analysis["result"]["source_key"],
                                "x": 10,
                                "y": 11,
                            },
                            {
                                "analysis_id": analysis["result"]["analysis_id"],
                                "source_key": analysis["result"]["source_key"],
                                "x": 12,
                                "y": 13,
                            },
                        ],
                    },
                },
            )
            duplicate = _recv_json(sock)
            assert duplicate["ok"] is False
            assert duplicate["error"]["code"] == "DUPLICATE_ANALYSIS_ID"
    finally:
        coordinator.close()


def test_commit_refuses_target_outside_write_scope_before_persisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, source = _make_project(tmp_path)
    observation = _base_observation()
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-scope-frame",
            "object_id": "obj-independent-scope",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    transaction_root = project.root / ".renforge" / "editor-transactions"
    baseline = source.read_bytes()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-scope")
            assert analysis["ok"] is True
            assert analysis["result"]["lock_reason"] is None

            monkeypatch.setenv("RENFORGE_ALLOW_PATHS", "screens/*.rpy")
            refused = _commit(sock, auth, analysis, x=333, y=444, request_id="co-scope-refused")
            assert refused["ok"] is False
            assert refused["error"]["code"] == "PATH_OUT_OF_SCOPE"
            assert refused["error"]["details"] == {
                "path": "script.rpy",
                "scope": ["screens/*.rpy"],
            }
            assert "script.rpy" in refused["error"]["message"]
            assert "screens/*.rpy" in refused["error"]["message"]
            assert source.read_bytes() == baseline
            assert list(transaction_root.iterdir()) == []

            # Unset scope keeps the old behavior on a retry of the same analysis.
            monkeypatch.delenv("RENFORGE_ALLOW_PATHS")
            committed = _commit(sock, auth, analysis, x=333, y=444, request_id="co-scope-unset")
            assert committed["ok"] is True
            assert "xpos 333 ypos 444" in source.read_text(encoding="utf-8")
    finally:
        coordinator.close()


def test_style_backed_commit_refuses_gui_rpy_outside_write_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project_scope_gui"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    screens = game_dir / "screens.rpy"
    screens_text = (
        'screen say(who, what):\n'
        '    text what id "what" style "say_dialogue"\n'
        '\n'
        'style say_dialogue:\n'
        '    xpos gui.dialogue_xpos\n'
        '    ypos gui.dialogue_ypos\n'
    )
    screens.write_text(screens_text, encoding="utf-8")
    gui = game_dir / "gui.rpy"
    gui_baseline = b"define gui.dialogue_xpos = gui.scale(268)\ndefine gui.dialogue_ypos = gui.scale(50)\n"
    gui.write_bytes(gui_baseline)
    observation = {
        "runtime_key": {
            "screen": "say",
            "invocation_path": "say",
            "widget_id": "what",
            "source_location": ["screens.rpy", 2],
            "instance_discriminator": {"kind": "singleton", "instance_count": 1},
            "ancestry": [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["screens.rpy", 1],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Text",
                    "source_location": ["screens.rpy", 2],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        },
        "rect": [268, 585, 500, 30],
        "measurement_method": "scene_tree_text",
        "frame_id": "scope-gui-frame",
        "script_generation": 4,
        "object_id": "scope-gui-what",
    }
    probe = _Probe(observe_reply={**observation, "frame_id": "scope-gui-independent"})
    coordinator = EditorCoordinator(RenpyProject(root), _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    transaction_root = root / ".renforge" / "editor-transactions"
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-scope-gui")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"]["move"] is True

            monkeypatch.setenv("RENFORGE_ALLOW_PATHS", "screens.rpy")
            refused = _commit(sock, auth, analysis, x=288, y=80, request_id="co-scope-gui")
            assert refused["ok"] is False
            assert refused["error"]["code"] == "PATH_OUT_OF_SCOPE"
            assert refused["error"]["details"] == {"path": "gui.rpy", "scope": ["screens.rpy"]}
            assert "gui.rpy" in refused["error"]["message"]
            assert "screens.rpy" in refused["error"]["message"]
            assert screens.read_text(encoding="utf-8") == screens_text
            assert gui.read_bytes() == gui_baseline
            assert list(transaction_root.iterdir()) == []
    finally:
        coordinator.close()


def test_scope_with_only_gui_rpy_allows_style_backed_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Style-backed saves write gui.rpy, so that is the file scope must check."""
    root = tmp_path / "project_scope_gui_only"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    screens = game_dir / "screens.rpy"
    screens_text = (
        'screen say(who, what):\n'
        '    text what id "what" style "say_dialogue"\n'
        '\n'
        'style say_dialogue:\n'
        '    xpos gui.dialogue_xpos\n'
        '    ypos gui.dialogue_ypos\n'
        '\n'
        'screen hud:\n'
        '    text "HUD" id "hud" xpos 12 ypos 10\n'
    )
    screens.write_text(screens_text, encoding="utf-8")
    gui = game_dir / "gui.rpy"
    gui_baseline = b"define gui.dialogue_xpos = gui.scale(268)\ndefine gui.dialogue_ypos = gui.scale(50)\n"
    gui.write_bytes(gui_baseline)
    say_observation = {
        "runtime_key": {
            "screen": "say",
            "invocation_path": "say",
            "widget_id": "what",
            "source_location": ["screens.rpy", 2],
            "instance_discriminator": {"kind": "singleton", "instance_count": 1},
            "ancestry": [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["screens.rpy", 1],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Text",
                    "source_location": ["screens.rpy", 2],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        },
        "rect": [268, 585, 500, 30],
        "measurement_method": "scene_tree_text",
        "frame_id": "gui-only-say-frame",
        "script_generation": 4,
        "object_id": "gui-only-say-what",
    }
    hud_observation = {
        "runtime_key": {
            "screen": "hud",
            "invocation_path": "hud",
            "widget_id": "hud",
            "source_location": ["screens.rpy", 9],
            "instance_discriminator": {"kind": "singleton", "instance_count": 1},
            "ancestry": [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["screens.rpy", 8],
                    "screen_owner": "hud",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Text",
                    "source_location": ["screens.rpy", 9],
                    "screen_owner": "hud",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        },
        "rect": [12, 10, 80, 24],
        "measurement_method": "scene_tree_text",
        "frame_id": "gui-only-hud-frame",
        "script_generation": 4,
        "object_id": "gui-only-hud-text",
    }
    probe = _Probe(
        observe_reply={**say_observation, "frame_id": "gui-only-say-independent"}
    )
    coordinator = EditorCoordinator(RenpyProject(root), _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    transaction_root = root / ".renforge" / "editor-transactions"
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            monkeypatch.setenv("RENFORGE_ALLOW_PATHS", "gui.rpy")

            analysis = _analyze(sock, auth, say_observation, request_id="an-gui-only")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"]["move"] is True

            committed = _commit(sock, auth, analysis, x=288, y=80, request_id="co-gui-only")
            assert committed["ok"] is True
            assert screens.read_text(encoding="utf-8") == screens_text
            assert gui.read_bytes() == gui_baseline.replace(b"268", b"288").replace(b"50", b"80")
            published = {child.name for child in transaction_root.iterdir()}

            # A normal screens.rpy commit under the same scope is still refused.
            probe.observe_reply = {**hud_observation, "frame_id": "gui-only-hud-independent"}
            hud_analysis = _analyze(sock, auth, hud_observation, request_id="an-hud-scoped")
            assert hud_analysis["ok"] is True
            assert hud_analysis["result"]["lock_reason"] is None
            refused = _commit(sock, auth, hud_analysis, x=40, y=50, request_id="co-hud-scoped")
            assert refused["ok"] is False
            assert refused["error"]["code"] == "PATH_OUT_OF_SCOPE"
            assert refused["error"]["details"] == {"path": "screens.rpy", "scope": ["gui.rpy"]}
            assert screens.read_text(encoding="utf-8") == screens_text
            assert {child.name for child in transaction_root.iterdir()} == published
    finally:
        coordinator.close()


def test_commit_refuses_invalid_write_scope_before_persisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, source = _make_project(tmp_path)
    observation = _base_observation()
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-invalid-scope-frame",
            "object_id": "obj-independent-invalid-scope",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    transaction_root = project.root / ".renforge" / "editor-transactions"
    baseline = source.read_bytes()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-invalid-scope")
            assert analysis["ok"] is True

            monkeypatch.setenv("RENFORGE_ALLOW_PATHS", "C:/game/script.rpy")
            refused = _commit(sock, auth, analysis, x=333, y=444, request_id="co-invalid-scope")
            assert refused["ok"] is False
            assert refused["error"]["code"] == "PATH_SCOPE_INVALID"
            assert "RENFORGE_ALLOW_PATHS" in refused["error"]["message"]
            assert source.read_bytes() == baseline
            assert list(transaction_root.iterdir()) == []
    finally:
        coordinator.close()


def test_commit_allowed_when_target_matches_write_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, source = _make_project(tmp_path)
    observation = _base_observation()
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-allowed-scope-frame",
            "object_id": "obj-independent-allowed-scope",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-allowed-scope")
            assert analysis["ok"] is True

            monkeypatch.setenv("RENFORGE_ALLOW_PATHS", "script.rpy")
            committed = _commit(sock, auth, analysis, x=333, y=444, request_id="co-allowed-scope")
            assert committed["ok"] is True
            assert "xpos 333 ypos 444" in source.read_text(encoding="utf-8")
    finally:
        coordinator.close()


def test_undo_commit_refuses_target_outside_write_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project_undo_scope"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    baseline = (
        "screen test_screen:\n"
        '    text "STYLE" id "style_color_target" color "#e22b2b" size 96 xpos 240 ypos 220\n'
    )
    source.write_text(baseline, encoding="utf-8")
    observation = _style_color_observation()
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "undo-scope-independent",
        }
    )
    coordinator = EditorCoordinator(RenpyProject(root), _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    transaction_root = root / ".renforge" / "editor-transactions"
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-undo-scope")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            probe.observe_reply["style_color"] = "#2457d6"
            probe.observe_reply["rect"] = [260, 230, 286, 112]

            committed = _send_editor_command(
                sock,
                auth,
                command="commit",
                payload={
                    "session_id": auth["session_id"],
                    "intents": [
                        {
                            "analysis_id": result["analysis_id"],
                            "source_key": result["source_key"],
                            "x": 260,
                            "y": 230,
                            "color": "#2457d6",
                        }
                    ],
                },
                request_id="co-undo-scope",
            )
            assert committed["ok"] is True
            transaction_id = committed["result"]["transaction_id"]
            handshake = _send_editor_command(
                sock,
                auth,
                command="reload_handshake",
                payload={"transaction_id": transaction_id, "script_generation": 21},
                request_id="hs-undo-scope",
            )
            assert handshake["ok"] is True
            assert handshake["result"]["state"] == "committed"
            committed_bytes = source.read_bytes()

            monkeypatch.setenv("RENFORGE_ALLOW_PATHS", "screens/*.rpy")
            refused = _send_editor_command(
                sock,
                auth,
                command="undo_commit",
                payload={"session_id": auth["session_id"], "transaction_id": transaction_id},
                request_id="undo-scope-refused",
            )
            assert refused["ok"] is False
            assert refused["error"]["code"] == "PATH_OUT_OF_SCOPE"
            assert "script.rpy" in refused["error"]["message"]
            assert "screens/*.rpy" in refused["error"]["message"]
            assert source.read_bytes() == committed_bytes
            assert [child.name for child in transaction_root.iterdir()] == [transaction_id]
    finally:
        coordinator.close()


def test_commit_shadow_isolation_and_validation_failure_diagnostics(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("RENFORGE_SHADOW_STRICT_LINT", "1")
    project, source = _make_project(tmp_path)
    (project.root / ".lint_touch").write_text("1\n", encoding="utf-8")
    (project.root / ".lint_fail").write_text("1\n", encoding="utf-8")
    (project.root / ".lint_stderr").write_text("E" * 70000, encoding="utf-8")

    observation = _base_observation()
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-3",
            "object_id": "obj-independent-3",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    baseline = source.read_bytes()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-fail")
            reply = _commit(sock, auth, analysis, x=50, y=60, request_id="co-fail")
            assert reply["ok"] is False
            assert reply["error"]["code"] == "VALIDATION_FAILED"
            tx = reply["error"]["details"]["transaction_id"]

            status = _commit_status(sock, auth, tx, request_id="st-fail")
            assert status["ok"] is True
            assert status["result"]["state"] == "failed"
            assert status["result"]["diagnostics"]["returncode"] == 1
            assert status["result"]["diagnostics"]["truncated"] is True
            assert len(status["result"]["diagnostics"]["stderr"]) <= 65536

        assert source.read_bytes() == baseline
        assert not (project.root / "game" / "_shadow_artifact.txt").exists()
    finally:
        coordinator.close()


def test_shadow_rejects_special_files_and_removes_partial_copy(tmp_path: Path) -> None:
    import os

    from renforge.editor.shadow import build_shadow_project

    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFOs unavailable on this platform")
    project, _source = _make_project(tmp_path)
    special = project.root / "game" / "special.pipe"
    os.mkfifo(special)
    shadow_root = tmp_path / "shadow-special"

    with pytest.raises(EditorError) as excinfo:
        build_shadow_project(project, shadow_root=shadow_root, staged_replacements={})

    assert excinfo.value.code == "SHADOW_SPECIAL_FILE"
    assert not shadow_root.exists()


def test_shadow_enforces_file_quota_and_removes_partial_copy(
    monkeypatch, tmp_path: Path
) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    (project.root / "extra.txt").write_text("extra\n", encoding="utf-8")
    shadow_root = tmp_path / "shadow-quota"
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    monkeypatch.setattr(shadow, "MAX_SHADOW_FILES", 1)

    with pytest.raises(EditorError) as excinfo:
        shadow.build_shadow_project(
            project,
            shadow_root=shadow_root,
            staged_replacements={},
        )

    assert excinfo.value.code == "SHADOW_QUOTA_EXCEEDED"
    assert not shadow_root.exists()


def test_shadow_build_never_deletes_an_existing_root(tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    plan = shadow.plan_shadow_project(project)
    shadow_root = tmp_path / "already-there"
    shadow_root.mkdir()
    keep = shadow_root / "keep.txt"
    keep.write_text("not ours\n", encoding="utf-8")

    with pytest.raises(EditorError) as excinfo:
        shadow._build_shadow_from_plan(plan, shadow_root=shadow_root)

    assert excinfo.value.code == "SHADOW_COPY_FAILED"
    assert keep.read_text(encoding="utf-8") == "not ours\n"


def test_shadow_copy_time_quota_breach_reports_bytes_past_the_limit(
    tmp_path: Path,
) -> None:
    import renforge.editor.shadow as shadow

    project, source = _make_project(tmp_path)
    (project.root / "extra.bin").write_bytes(b"x" * 8)
    planned = source.stat().st_size
    limits = shadow.ShadowLimits(max_files=10, max_bytes=8 + planned)
    plan = shadow.plan_shadow_project(project, limits=limits)
    # The source grows between planning and copying.
    with source.open("ab") as handle:
        handle.write(b"#grow\n")

    with pytest.raises(EditorError) as excinfo:
        shadow._build_shadow_from_plan(plan, shadow_root=tmp_path / "shadow-grown")

    details = excinfo.value.details
    assert excinfo.value.code == "SHADOW_QUOTA_EXCEEDED"
    assert details["offending_path"] == "game/script.rpy"
    # Only a lower bound is known: the copy stopped one byte past the room left.
    assert details["offending_size"] == planned + 1
    assert details["bytes"] == 8 + planned + 1
    assert details["bytes"] > details["max_bytes"]


def test_shadow_quota_error_reports_measurements(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    (project.root / "extra.bin").write_bytes(b"x" * 16)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    monkeypatch.setattr(shadow, "MAX_SHADOW_FILES", 1)
    shadow_root = tmp_path / "shadow-measured"

    with pytest.raises(EditorError) as excinfo:
        shadow.build_shadow_project(
            project,
            shadow_root=shadow_root,
            staged_replacements={},
        )

    assert excinfo.value.code == "SHADOW_QUOTA_EXCEEDED"
    details = excinfo.value.details
    assert details["files"] == 2
    assert details["bytes"] > 0
    assert details["max_files"] == 1
    assert details["max_bytes"] == shadow.MAX_SHADOW_BYTES
    assert details["offending_path"] == "game/script.rpy"
    assert details["offending_size"] == (project.root / "game" / "script.rpy").stat().st_size
    assert details["largest_path"] == "game"
    assert details["largest_size"] > 0
    assert not shadow_root.exists()


def test_shadow_byte_quota_error_reports_measurements(
    monkeypatch, tmp_path: Path
) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    monkeypatch.setattr(shadow, "MAX_SHADOW_BYTES", 10)
    shadow_root = tmp_path / "shadow-byte-measured"

    with pytest.raises(EditorError) as excinfo:
        shadow.build_shadow_project(
            project,
            shadow_root=shadow_root,
            staged_replacements={},
        )

    details = excinfo.value.details
    assert details["files"] == 1
    assert details["bytes"] == details["offending_size"]
    assert details["max_bytes"] == 10
    assert details["offending_path"] == "game/script.rpy"
    assert details["largest_path"] == "game"
    assert not shadow_root.exists()
    assert not shadow_root.exists()


def test_shadow_file_quota_reports_full_totals(tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, source = _make_project(tmp_path)
    images = project.root / "game" / "images"
    images.mkdir()
    for index in range(4):
        (images / f"f{index}.bin").write_bytes(b"x" * 1000)

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(
            project,
            limits=shadow.ShadowLimits(max_files=2, max_bytes=10**9),
        )

    details = excinfo.value.details
    assert details["files"] == 5
    assert details["bytes"] == source.stat().st_size + 4000
    assert details["directories"] == 2
    assert details["max_dirs"] == shadow.MAX_SHADOW_DIRS
    assert details["largest_path"] == "game/images"
    assert details["largest_size"] == 4000


def test_shadow_directory_quota_is_enforced(tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    (project.root / "game" / "nested").mkdir()

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(
            project,
            limits=shadow.ShadowLimits(max_files=100, max_bytes=10**9, max_dirs=1),
        )

    details = excinfo.value.details
    assert details["directories"] == 2
    assert details["max_dirs"] == 1


def test_shadow_staged_parent_directories_count_toward_dir_quota(
    tmp_path: Path,
) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(
            project,
            staged_replacements={"game/new/deep/extra.rpy": b"label extra:\n    return\n"},
            limits=shadow.ShadowLimits(max_files=100, max_bytes=10**9, max_dirs=1),
        )

    details = excinfo.value.details
    assert details["directories"] == 3
    assert details["max_dirs"] == 1


def test_shadow_directory_quota_reports_staged_totals(tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, source = _make_project(tmp_path)
    source.write_bytes(b"x" * 10)
    (project.root / "extra.txt").write_bytes(b"y" * 20)

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(
            project,
            staged_replacements={"game/new/extra.rpy": b"z" * 40},
            limits=shadow.ShadowLimits(max_files=100, max_bytes=10**9, max_dirs=1),
        )

    details = excinfo.value.details
    assert details["files"] == 3
    assert details["bytes"] == 70
    assert details["directories"] == 2
    assert details["offending_path"] == "game/new"
    assert details["largest_path"] == "game/new"
    assert details["largest_size"] == 40


def test_shadow_file_quota_reports_staged_totals(tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, source = _make_project(tmp_path)
    source.write_bytes(b"x" * 10)
    (project.root / "game" / "a.rpy").write_bytes(b"y" * 20)
    (project.root / "game" / "b.rpy").write_bytes(b"z" * 30)

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(
            project,
            staged_replacements={
                "game/b.rpy": b"w" * 5,
                "game/new.rpy": b"v" * 40,
            },
            limits=shadow.ShadowLimits(max_files=2, max_bytes=10**9),
        )

    details = excinfo.value.details
    assert details["files"] == 4
    assert details["bytes"] == 75
    assert details["offending_path"] == "game/script.rpy"
    assert details["offending_size"] == 10
    assert details["largest_path"] == "game"
    assert details["largest_size"] == 75


def test_shadow_staged_replacement_past_entry_cap_keeps_totals_exact(
    tmp_path: Path,
) -> None:
    import renforge.editor.shadow as shadow

    project, source = _make_project(tmp_path)
    source.write_bytes(b"x" * 10)
    for index in range(4):
        (project.root / "game" / f"f{index}.rpy").write_bytes(b"y" * 10)
    (project.root / "game" / "f4.rpy").write_bytes(b"z" * 30)

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(
            project,
            staged_replacements={"game/f4.rpy": b"w" * 5},
            limits=shadow.ShadowLimits(max_files=2, max_bytes=10**9),
        )

    details = excinfo.value.details
    assert details["files"] == 6
    assert details["bytes"] == 55
    assert details["offending_path"] == "game/f2.rpy"
    assert details["largest_path"] == "game"
    assert details["largest_size"] == 55


def test_shadow_staged_parent_past_dir_cap_is_not_counted_twice(
    tmp_path: Path,
) -> None:
    import renforge.editor.shadow as shadow

    project, source = _make_project(tmp_path)
    source.write_bytes(b"x" * 10)
    (project.root / "game" / "a").mkdir()
    (project.root / "game" / "b").mkdir()

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(
            project,
            staged_replacements={"game/b/new.rpy": b"y" * 10},
            limits=shadow.ShadowLimits(max_files=100, max_bytes=10**9, max_dirs=1),
        )

    details = excinfo.value.details
    assert details["directories"] == 3
    assert details["files"] == 2
    assert details["bytes"] == 20
    assert details["offending_path"] == "game/a"


def test_shadow_quota_offender_order_is_filesystem_independent(
    tmp_path: Path, monkeypatch
) -> None:
    import renforge.editor.shadow as shadow

    project, source = _make_project(tmp_path)
    source.write_bytes(b"x" * 10)
    (project.root / "game" / "a").mkdir()
    (project.root / "game" / "b").mkdir()

    real_walk = os.walk

    def reversed_walk(*args, **kwargs):
        for current, dirs, files in real_walk(*args, **kwargs):
            yield current, dirs[::-1], files[::-1]

    monkeypatch.setattr(shadow.os, "walk", reversed_walk)

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(
            project,
            staged_replacements={"game/b/new.rpy": b"y" * 10},
            limits=shadow.ShadowLimits(max_files=100, max_bytes=10**9, max_dirs=1),
        )

    details = excinfo.value.details
    assert details["directories"] == 3
    assert details["offending_path"] == "game/a"


def test_shadow_largest_group_names_game_dir_case_insensitively() -> None:
    import renforge.editor.shadow as shadow

    totals: dict[str, int] = {}
    shadow._add_largest_group(totals, "Game/images/bg.png", 100)

    assert totals == {"Game/images": 100}


def test_shadow_staged_replacement_is_checked_after_overlay(tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    (project.root / "game" / "big.bin").write_bytes(b"y" * 5000)

    plan = shadow.plan_shadow_project(
        project,
        staged_replacements={"game/big.bin": b"z" * 10},
        limits=shadow.ShadowLimits(max_files=100, max_bytes=4000),
    )

    assert plan.bytes <= 4000
    assert plan.staged["game/big.bin"] == b"z" * 10


def test_shadow_largest_contributor_names_the_asset_directory(
    monkeypatch, tmp_path: Path
) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    images = project.root / "game" / "images"
    images.mkdir()
    (images / "bg.bin").write_bytes(b"x" * 200)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    monkeypatch.setattr(shadow, "MAX_SHADOW_BYTES", 100)

    with pytest.raises(EditorError) as excinfo:
        shadow.build_shadow_project(
            project,
            shadow_root=tmp_path / "shadow-largest-assets",
            staged_replacements={},
        )

    details = excinfo.value.details
    assert details["offending_path"] == "game/images/bg.bin"
    assert details["largest_path"] == "game/images"
    assert details["largest_size"] == 200
    assert not (tmp_path / "shadow-largest-assets").exists()


def test_shadow_media_files_use_zero_byte_placeholders(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    media = {
        "game/images/bg.PNG": b"x" * 100_000,
        "game/audio/theme.ogg": b"y" * 100_000,
        "game/fonts/ui.ttf": b"z" * 100_000,
    }
    for relative_path, payload in media.items():
        path = project.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    data = project.root / "game" / "data.bin"
    data.write_bytes(b"d" * 200)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    monkeypatch.setattr(shadow, "MAX_SHADOW_BYTES", 4096)

    plan = shadow.plan_shadow_project(project)
    placeholders = {entry.relative_path for entry in plan.entries if entry.placeholder}
    assert placeholders == set(media)
    assert plan.bytes < 4096

    shadow_root = tmp_path / "shadow-media-placeholders"
    shadow.build_shadow_project(project, shadow_root=shadow_root, staged_replacements={})

    for relative_path in media:
        copied = shadow_root / relative_path
        assert copied.is_file()
        assert copied.stat().st_size == 0
    assert (shadow_root / "game" / "data.bin").read_bytes() == b"d" * 200
    assert (shadow_root / "game" / "script.rpy").read_text(encoding="utf-8").startswith(
        "screen test_screen"
    )


def test_shadow_media_copy_mode_copies_bytes(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    media = project.root / "game" / "images" / "bg.png"
    media.parent.mkdir()
    media.write_bytes(b"x" * 4096)
    monkeypatch.setenv("RENFORGE_SHADOW_MEDIA", "copy")

    plan = shadow.plan_shadow_project(
        project,
        limits=shadow.ShadowLimits(max_files=100, max_bytes=10 * 1024 * 1024),
    )

    entry = next(
        item for item in plan.entries if item.relative_path == "game/images/bg.png"
    )
    assert entry.placeholder is False
    assert entry.size == 4096
    assert plan.bytes >= 4096

    shadow_root = tmp_path / "shadow-copy-media"
    shadow.build_shadow_project(project, shadow_root=shadow_root, staged_replacements={})
    assert (shadow_root / "game" / "images" / "bg.png").read_bytes() == b"x" * 4096


def test_shadow_media_mode_invalid_fails_closed(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    monkeypatch.setenv("RENFORGE_SHADOW_MEDIA", "lossy")

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(project)

    assert excinfo.value.code == "SHADOW_QUOTA_INVALID"
    assert excinfo.value.details == {
        "variable": "RENFORGE_SHADOW_MEDIA",
        "value": "lossy",
    }


def test_shadow_env_limit_overrides_the_old_default(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    (project.root / "extra.bin").write_bytes(b"x" * 16)
    monkeypatch.setattr(shadow, "MAX_SHADOW_FILES", 1)
    monkeypatch.setenv("RENFORGE_SHADOW_MAX_FILES", "2")
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    shadow_root = tmp_path / "shadow-env"

    shadow.build_shadow_project(
        project,
        shadow_root=shadow_root,
        staged_replacements={},
    )

    assert (shadow_root / "extra.bin").is_file()
    assert (shadow_root / "game" / "script.rpy").is_file()


def test_shadow_quota_env_fails_closed_for_dirs(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    monkeypatch.setenv("RENFORGE_SHADOW_MAX_DIRS", "0")

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(project)

    assert excinfo.value.code == "SHADOW_QUOTA_INVALID"
    assert excinfo.value.details == {
        "variable": "RENFORGE_SHADOW_MAX_DIRS",
        "value": "0",
    }


def test_shadow_quota_env_fails_closed(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    monkeypatch.setenv("RENFORGE_SHADOW_MAX_FILES", "not-a-number")
    shadow_root = tmp_path / "shadow-invalid-limit"

    with pytest.raises(EditorError) as excinfo:
        shadow.build_shadow_project(
            project,
            shadow_root=shadow_root,
            staged_replacements={},
        )

    assert excinfo.value.code == "SHADOW_QUOTA_INVALID"
    assert excinfo.value.details == {
        "variable": "RENFORGE_SHADOW_MAX_FILES",
        "value": "not-a-number",
    }
    assert not shadow_root.exists()


def _link_directory_or_simulate(
    monkeypatch: pytest.MonkeyPatch,
    link: Path,
    target: Path,
) -> None:
    import os
    import shutil
    import stat as stat_module

    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass

    # Windows without developer mode cannot create symlinks. Simulate the
    # directory link at the lstat boundary so the skip path still runs, and
    # mirror the target's content so read-only inspection sees what a real
    # link would expose.
    link.mkdir()
    shutil.copytree(target, link, dirs_exist_ok=True)
    real_lstat = Path.lstat

    def _fake_lstat(self: Path):
        result = real_lstat(self)
        if self == link:
            return os.stat_result(
                (stat_module.S_IFLNK | stat_module.S_IMODE(result.st_mode), *tuple(result)[1:])
            )
        return result

    monkeypatch.setattr(Path, "lstat", _fake_lstat)


def test_shadow_linked_asset_directory_uses_zero_byte_placeholders(
    monkeypatch, tmp_path: Path
) -> None:
    from renforge.editor.shadow import validate_shadow_project

    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-images"
    external.mkdir()
    (external / "fake_image.png").write_bytes(b"x" * 4096)
    (external / "bytecode.rpyb").write_bytes(b"bytecode")
    nested = external / "ui"
    nested.mkdir()
    (nested / "button_normal.png").write_bytes(b"png")
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "images", external)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    shadow_root = tmp_path / "shadow-linked-assets"

    result = validate_shadow_project(
        project,
        _make_sdk(tmp_path),
        shadow_root=shadow_root,
        staged_replacements={},
        timeout=15,
        keep_shadow=True,
    )

    assert result.ok is True
    assert result.complete is True
    assert result.degraded is True
    assert result.skipped_links == (
        {
            "path": "game/images",
            "reason": "linked_directory_assets_placeholders",
        },
    )
    assert result.shadow_path is not None
    built_root = Path(result.shadow_path)
    for relative in (
        "game/images/fake_image.png",
        "game/images/ui/button_normal.png",
    ):
        built = built_root / relative
        assert built.is_file()
        assert built.stat().st_size == 0
    assert not (built_root / "game" / "images" / "bytecode.rpyb").exists()


def test_shadow_linked_asset_plan_uses_placeholders_without_byte_weight(
    monkeypatch, tmp_path: Path
) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-images"
    external.mkdir()
    (external / "fake_image.png").write_bytes(b"x" * 100_000)
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "images", external)

    plan = shadow.plan_shadow_project(
        project,
        limits=shadow.ShadowLimits(max_files=3, max_bytes=4096),
    )

    placeholders = [entry for entry in plan.entries if entry.placeholder]
    assert [entry.relative_path for entry in placeholders] == [
        "game/images/fake_image.png"
    ]
    assert placeholders[0].source_path is None
    assert placeholders[0].size == 0
    # The 100,000-byte asset contributes zero bytes to the quota while still
    # counting as one file.
    assert plan.files == 2
    assert plan.bytes < 4096
    assert plan.complete is True
    assert plan.degraded is True
    assert plan.skipped_links == (
        {
            "path": "game/images",
            "reason": "linked_directory_assets_placeholders",
        },
    )

    shadow_root = tmp_path / "shadow-plan-placeholders"
    shadow._build_shadow_from_plan(plan, shadow_root=shadow_root)

    built = shadow_root / "game" / "images" / "fake_image.png"
    assert built.is_file()
    assert built.stat().st_size == 0
    if os.name == "posix":
        assert stat.S_IMODE(shadow_root.stat().st_mode) == 0o700


def test_shadow_linked_directory_outside_game_does_not_affect_completeness(
    monkeypatch, tmp_path: Path
) -> None:
    from renforge.editor.shadow import validate_shadow_project

    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-docs"
    external.mkdir()
    (external / "notes.rpy").write_text("label notes:\n    return\n", encoding="utf-8")
    _link_directory_or_simulate(monkeypatch, project.root / "docs", external)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)

    result = validate_shadow_project(
        project,
        _make_sdk(tmp_path),
        shadow_root=tmp_path / "shadow-linked-docs",
        staged_replacements={},
        timeout=15,
    )

    # Source outside game/ cannot be loaded by lint, so the shadow stays complete.
    assert result.ok is True
    assert result.complete is True
    assert result.skipped_links == (
        {"path": "docs", "reason": "linked_directory_not_followed"},
    )


def test_shadow_linked_source_directory_is_incomplete_and_refused(
    monkeypatch, tmp_path: Path
) -> None:
    import renforge.editor.shadow as shadow
    from renforge.editor.shadow import validate_shadow_project

    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-chapters"
    external.mkdir()
    (external / "chapter1.rpy").write_text("label chapter1:\n    return\n", encoding="utf-8")
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "chapters", external)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    sdk = _make_sdk(tmp_path)

    result = validate_shadow_project(
        project,
        sdk,
        shadow_root=tmp_path / "shadow-linked-source",
        staged_replacements={},
        timeout=15,
    )

    assert result.complete is False
    assert result.degraded is True
    assert result.ok is False
    assert result.skipped_links[0]["path"] == "game/chapters"
    assert result.skipped_links[0]["reason"] == "linked_directory_with_source"

    plan = shadow.plan_shadow_project(project)
    assert not any(entry.placeholder for entry in plan.entries)
    assert "game/chapters/chapter1.rpy" not in {
        entry.relative_path for entry in plan.entries
    }

    with pytest.raises(EditorError) as excinfo:
        validate_shadow_project(
            project,
            sdk,
            shadow_root=tmp_path / "shadow-linked-source-required",
            staged_replacements={},
            timeout=15,
            require_source_complete=True,
        )

    assert excinfo.value.code == "SHADOW_SOURCE_INCOMPLETE"
    assert excinfo.value.details["skipped_links"] == [
        {
            "path": "game/chapters",
            "reason": "linked_directory_with_source",
        }
    ]


@pytest.mark.parametrize("script_name", ["orphan.rpyc", "module.rpymc", "chapter_ren.py"])
def test_shadow_linked_directory_with_a_loadable_script_is_incomplete(
    monkeypatch, tmp_path: Path, script_name: str
) -> None:
    import renforge.editor.shadow as shadow

    # Ren'Py loads an orphan .rpyc/.rpymc and a *_ren.py script, so neither a
    # skip nor an empty placeholder stands in for it.
    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-scripts"
    external.mkdir()
    (external / "bg.png").write_bytes(b"png")
    (external / script_name).write_bytes(b"script")
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "images", external)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)

    plan = shadow.plan_shadow_project(project)

    assert plan.complete is False
    assert not any(entry.placeholder for entry in plan.entries)
    assert plan.skipped_links == (
        {"path": "game/images", "reason": "linked_directory_with_source"},
    )


def test_shadow_uninspectable_linked_asset_target_stays_incomplete(
    monkeypatch, tmp_path: Path
) -> None:
    import errno

    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-locked"
    external.mkdir()
    (external / "bg.png").write_bytes(b"png")
    link = project.root / "game" / "images"
    _link_directory_or_simulate(monkeypatch, link, external)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    scan_root = link.resolve()
    real_walk = shadow.os.walk

    def _walk(root, *, topdown, followlinks, onerror):
        if Path(root) == scan_root:
            onerror(OSError(errno.EACCES, "Permission denied", str(scan_root)))
            return iter(())
        return real_walk(root, topdown=topdown, followlinks=followlinks, onerror=onerror)

    monkeypatch.setattr(shadow.os, "walk", _walk)

    plan = shadow.plan_shadow_project(project)

    assert plan.complete is False
    assert plan.degraded is True
    assert not any(entry.placeholder for entry in plan.entries)
    assert plan.skipped_links == (
        {"path": "game/images", "reason": "linked_directory_uninspectable"},
    )


def test_shadow_linked_asset_scan_entry_cap_marks_target_uninspectable(
    monkeypatch, tmp_path: Path
) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-cap"
    external.mkdir()
    (external / "bg.png").write_bytes(b"png")
    (external / "cg.png").write_bytes(b"png")
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "images", external)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    monkeypatch.setattr(shadow, "MAX_LINKED_SOURCE_SCAN_ENTRIES", 1)

    plan = shadow.plan_shadow_project(project)

    assert plan.complete is False
    assert not any(entry.placeholder for entry in plan.entries)
    assert plan.skipped_links == (
        {"path": "game/images", "reason": "linked_directory_uninspectable"},
    )


def test_shadow_linked_scan_budget_is_shared_across_links(
    monkeypatch, tmp_path: Path
) -> None:
    import renforge.editor.shadow as shadow

    # Each link fits the entry cap alone; together they exceed it, so many
    # links (even to one large target) cannot multiply the scan cost.
    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-shared"
    external.mkdir()
    (external / "bg.png").write_bytes(b"png")
    (external / "cg.png").write_bytes(b"png")
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "images_a", external)
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "images_b", external)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    monkeypatch.setattr(shadow, "MAX_LINKED_SOURCE_SCAN_ENTRIES", 3)

    plan = shadow.plan_shadow_project(project)

    assert plan.complete is False
    assert plan.skipped_links == (
        {"path": "game/images_a", "reason": "linked_directory_assets_placeholders"},
        {"path": "game/images_b", "reason": "linked_directory_uninspectable"},
    )


def test_shadow_linked_scan_time_budget_is_shared_across_links(
    monkeypatch, tmp_path: Path
) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-slow"
    external.mkdir()
    (external / "bg.png").write_bytes(b"png")
    (external / "cg.png").write_bytes(b"png")
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "images_a", external)
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "images_b", external)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    # Every clock read advances one second: each scan alone stays under the
    # budget, the two together do not.
    clock = iter(range(1_000_000))
    # Replace the shadow module's own clock only; time.monotonic stays real
    # for every other thread.
    monkeypatch.setattr(shadow, "time", SimpleNamespace(monotonic=lambda: float(next(clock))))
    monkeypatch.setattr(shadow, "MAX_LINKED_SOURCE_SCAN_SECONDS", 3.5)

    plan = shadow.plan_shadow_project(project)

    assert plan.complete is False
    assert plan.skipped_links == (
        {"path": "game/images_a", "reason": "linked_directory_assets_placeholders"},
        {"path": "game/images_b", "reason": "linked_directory_uninspectable"},
    )


def test_shadow_linked_scan_with_no_allowance_left_touches_nothing() -> None:
    # Once the shared allowance is spent, a later link is uninspectable before
    # its target is resolved or listed, even if that target is empty.
    import renforge.editor.shadow as shadow

    class _UntouchableLink:
        def resolve(self, strict=False):
            raise AssertionError("an exhausted scan must not resolve its target")

    for budget in (
        shadow._LinkedScanBudget(entries=0, seconds=1.0),
        shadow._LinkedScanBudget(entries=1, seconds=0.0),
    ):
        scan = shadow._scan_linked_directory(_UntouchableLink(), budget)  # type: ignore[arg-type]
        assert scan.source_found is None


def _slow_lstat_under(monkeypatch, shadow, link: Path, now: list[float], seconds: float) -> None:
    """Make each lstat inside *link*'s target take *seconds* on the shadow module's own clock and Path.

    The scan walks what the link resolves to: the real target for a symlink,
    the copy itself when _link_directory_or_simulate had to simulate one. The
    lstat of the link itself, done before the scan, stays free.
    """
    root = link.resolve()

    class _SlowPath(type(Path())):
        def lstat(self):
            if self != root and self.is_relative_to(root):
                now[0] += seconds
            return super().lstat()

    monkeypatch.setattr(shadow, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(shadow, "Path", _SlowPath)


def test_shadow_linked_scan_charges_the_last_lstat(monkeypatch, tmp_path: Path) -> None:
    # The only entry's lstat outlasts the allowance; no check follows it, so
    # the scan must charge it before returning a source-free result.
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-slow-lstat"
    external.mkdir()
    (external / "bg.png").write_bytes(b"png")
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "images", external)
    monkeypatch.setattr(shadow, "MAX_LINKED_SOURCE_SCAN_SECONDS", 3.5)
    _slow_lstat_under(monkeypatch, shadow, project.root / "game" / "images", [0.0], 5.0)

    plan = shadow.plan_shadow_project(project)

    assert plan.complete is False
    assert plan.skipped_links == (
        {"path": "game/images", "reason": "linked_directory_uninspectable"},
    )


def test_shadow_linked_scan_charges_the_lstat_that_found_source(monkeypatch, tmp_path: Path) -> None:
    # A link that returns early on source still spends the shared allowance.
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    scripts = tmp_path / "external-scripts"
    scripts.mkdir()
    (scripts / "extra.rpy").write_text("label extra:\n    return\n", encoding="utf-8")
    images = tmp_path / "external-images"
    images.mkdir()
    (images / "bg.png").write_bytes(b"png")
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "a_scripts", scripts)
    _link_directory_or_simulate(monkeypatch, project.root / "game" / "b_images", images)
    monkeypatch.setattr(shadow, "MAX_LINKED_SOURCE_SCAN_SECONDS", 3.5)
    _slow_lstat_under(monkeypatch, shadow, project.root / "game" / "a_scripts", [0.0], 5.0)

    plan = shadow.plan_shadow_project(project)

    assert plan.skipped_links == (
        {"path": "game/a_scripts", "reason": "linked_directory_with_source"},
        {"path": "game/b_images", "reason": "linked_directory_uninspectable"},
    )


def test_shadow_linked_directory_with_nested_link_is_uninspectable(
    monkeypatch, tmp_path: Path
) -> None:
    import os
    import stat as stat_module

    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    external = tmp_path / "external-nested"
    external.mkdir()
    nested = external / "nested"
    nested.mkdir()
    (nested / "bg.png").write_bytes(b"png")
    (external / "bg.png").write_bytes(b"png")
    link = project.root / "game" / "images"
    _link_directory_or_simulate(monkeypatch, link, external)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_FILES", raising=False)
    monkeypatch.delenv("RENFORGE_SHADOW_MAX_BYTES", raising=False)
    scan_root = link.resolve()
    nested_scan_path = scan_root / "nested"
    real_lstat = Path.lstat

    def _fake_lstat(self: Path):
        result = real_lstat(self)
        if self == nested_scan_path:
            return os.stat_result(
                (stat_module.S_IFLNK | stat_module.S_IMODE(result.st_mode), *tuple(result)[1:])
            )
        return result

    monkeypatch.setattr(Path, "lstat", _fake_lstat)

    plan = shadow.plan_shadow_project(project)

    assert plan.complete is False
    assert not any(entry.placeholder for entry in plan.entries)
    assert plan.skipped_links == (
        {"path": "game/images", "reason": "linked_directory_uninspectable"},
    )


def test_shadow_linked_directory_reparse_file_is_uninspectable(
    monkeypatch, tmp_path: Path
) -> None:
    import stat as stat_module

    import renforge.editor.shadow as shadow

    external = tmp_path / "external-reparse"
    external.mkdir()
    target = external / "pinned.bin"
    target.write_bytes(b"x")
    real_lstat = Path.lstat

    def _fake_lstat(self: Path):
        result = real_lstat(self)
        if self == target:
            return SimpleNamespace(
                st_mode=stat_module.S_IFREG | stat_module.S_IMODE(result.st_mode),
                st_file_attributes=0x400,
            )
        return result

    monkeypatch.setattr(Path, "lstat", _fake_lstat)

    scan = shadow._scan_linked_directory(external)

    assert scan.source_found is None


def test_shadow_unreadable_directory_fails_instead_of_looking_complete(
    monkeypatch, tmp_path: Path
) -> None:
    import errno

    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    unreadable = project.root / "game" / "locked"

    def _walk(_root, *, topdown, followlinks, onerror):
        assert topdown is True
        assert followlinks is False
        onerror(OSError(errno.EACCES, "Permission denied", str(unreadable)))
        return iter(())

    monkeypatch.setattr(shadow.os, "walk", _walk)

    with pytest.raises(EditorError) as excinfo:
        shadow.plan_shadow_project(project)

    assert excinfo.value.code == "SHADOW_COPY_FAILED"
    assert excinfo.value.details["path"] == str(unreadable)


@pytest.mark.parametrize(
    ("lint_error", "expected_code"),
    [
        (EditorError("SHADOW_LINT_BROKEN", "lint broke"), "SHADOW_LINT_BROKEN"),
        (OSError("launcher vanished"), "SHADOW_LINT_FAILED"),
        (RuntimeError("unexpected"), None),
    ],
)
def test_shadow_cleanup_failure_does_not_replace_the_lint_failure(
    monkeypatch, tmp_path: Path, lint_error: Exception, expected_code: str | None
) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)

    def _lint(*_args, **_kwargs):
        raise lint_error

    def _cleanup(_root: Path) -> None:
        raise EditorError("SHADOW_CLEANUP_FAILED", "could not remove the validation shadow project")

    monkeypatch.setattr(shadow, "run_shadow_lint", _lint)
    monkeypatch.setattr(shadow, "remove_shadow_project", _cleanup)

    with pytest.raises(Exception) as excinfo:
        shadow.validate_shadow_project(
            project,
            _make_sdk(tmp_path),
            shadow_root=tmp_path / "shadow-cleanup-fails",
            staged_replacements={},
            timeout=15,
        )

    if expected_code is None:
        assert excinfo.value is lint_error
        assert any("SHADOW_CLEANUP_FAILED" in note for note in excinfo.value.__notes__)
    else:
        assert isinstance(excinfo.value, EditorError)
        assert excinfo.value.code == expected_code
        assert excinfo.value.details["cleanup_error"] == "SHADOW_CLEANUP_FAILED"


def test_shadow_cleanup_failure_carries_the_finished_lint_verdict(
    monkeypatch, tmp_path: Path
) -> None:
    """A lint that ran and reported errors is not lost when cleanup then fails."""
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)

    def _lint(*_args, **_kwargs):
        return shadow.ShadowLintResult(
            ok=False, returncode=1, timed_out=False, stdout="report", stderr="lint-failed", truncated=False
        )

    def _cleanup(_root: Path) -> None:
        raise EditorError("SHADOW_CLEANUP_FAILED", "could not remove the validation shadow project")

    monkeypatch.setattr(shadow, "run_shadow_lint", _lint)
    monkeypatch.setattr(shadow, "remove_shadow_project", _cleanup)

    with pytest.raises(EditorError) as excinfo:
        shadow.validate_shadow_project(
            project,
            _make_sdk(tmp_path),
            shadow_root=tmp_path / "shadow-cleanup-fails-after-lint",
            staged_replacements={},
            timeout=15,
        )

    assert excinfo.value.code == "SHADOW_CLEANUP_FAILED"
    assert excinfo.value.details["lint"] == {
        "ok": False,
        "returncode": 1,
        "timed_out": False,
        "truncated": False,
        "stdout": "report",
        "stderr": "lint-failed",
        "complete": True,
        "degraded": False,
        "placeholders": 0,
        "media_placeholders": 0,
        "skipped_links": [],
    }


def test_shadow_scan_charges_the_time_spent_resolving_the_link(monkeypatch, tmp_path: Path) -> None:
    """A link that is slow to resolve uses up the shared budget like a slow listing."""
    import renforge.editor.shadow as shadow

    target = tmp_path / "external"
    target.mkdir()
    (target / "bg.png").write_bytes(b"png")
    now = [0.0]
    monkeypatch.setattr(shadow, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class _SlowLink:
        def resolve(self, strict: bool = False) -> Path:
            now[0] += 10.0
            return target

    budget = shadow._LinkedScanBudget(entries=100, seconds=5.0)

    scan = shadow._scan_linked_directory(_SlowLink(), budget)  # type: ignore[arg-type]

    assert scan is shadow._UNINSPECTABLE_LINKED_DIRECTORY
    assert budget.seconds < 0


@pytest.mark.parametrize("failure", ["resolve_error", "resolve_loop", "not_a_directory"])
def test_shadow_scan_charges_a_slow_link_that_fails_to_resolve(
    monkeypatch, tmp_path: Path, failure: str
) -> None:
    """A slow link that cannot be resolved still spends the budget, so the next link is skipped."""
    import renforge.editor.shadow as shadow

    not_a_directory = tmp_path / "external.txt"
    not_a_directory.write_text("x", encoding="utf-8")
    now = [0.0]
    monkeypatch.setattr(shadow, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class _SlowFailingLink:
        def resolve(self, strict: bool = False) -> Path:
            now[0] += 10.0
            if failure == "resolve_error":
                raise OSError("stale handle")
            if failure == "resolve_loop":
                raise RuntimeError("symlink loop")
            return not_a_directory

    resolved_next: list[bool] = []

    class _NextLink:
        def resolve(self, strict: bool = False) -> Path:
            resolved_next.append(True)
            return tmp_path

    budget = shadow._LinkedScanBudget(entries=100, seconds=5.0)

    first = shadow._scan_linked_directory(_SlowFailingLink(), budget)  # type: ignore[arg-type]
    second = shadow._scan_linked_directory(_NextLink(), budget)  # type: ignore[arg-type]

    assert first is shadow._UNINSPECTABLE_LINKED_DIRECTORY
    assert budget.seconds < 0
    assert second is shadow._UNINSPECTABLE_LINKED_DIRECTORY
    assert resolved_next == []


def test_shadow_root_the_os_cannot_name_is_a_copy_failure(tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow

    project, _source = _make_project(tmp_path)
    plan = shadow.plan_shadow_project(project)

    with pytest.raises(EditorError) as excinfo:
        shadow._build_shadow_from_plan(plan, shadow_root=tmp_path / "bad\x00name")

    assert excinfo.value.code == "SHADOW_COPY_FAILED"


def test_shadow_lint_failure_is_not_success(tmp_path: Path) -> None:
    from renforge.editor.shadow import run_shadow_lint

    project, _source = _make_project(tmp_path)
    shadow_root = tmp_path / "shadow-failing-lint"
    shadow_root.mkdir()
    (shadow_root / ".lint_fail").write_text("1\n", encoding="utf-8")

    result = run_shadow_lint(
        project,
        _make_sdk(tmp_path),
        shadow_root=shadow_root,
        timeout=15,
    )

    assert result.returncode == 1
    assert result.timed_out is False
    assert result.ok is False
    assert "lint-failed" in result.stderr


def test_shadow_lint_runs_with_a_disposable_home_and_save_location(monkeypatch, tmp_path: Path) -> None:
    """Ren'Py writes persistent data on every start, lint included; shadow lint must not reach the player's."""
    import renforge.editor.shadow as shadow
    from renforge.save_isolation import TOOL_SAVES_ADAPTER_FILENAME
    from renforge.util.subprocess import CommandResult

    project, _source = _make_project(tmp_path)
    shadow_root = tmp_path / "shadow-env"
    shadow_root.mkdir()
    seen: dict[str, Any] = {}

    def _run(command, *, timeout, max_output_bytes=None, env=None):
        seen["env"] = dict(env or {})
        seen["adapter"] = Path(env["RENPY_SEARCHPATH"].split("::", 1)[0]) / TOOL_SAVES_ADAPTER_FILENAME
        seen["adapter_existed"] = seen["adapter"].is_file()
        return CommandResult(command=tuple(command), returncode=0, stdout="", stderr="", timeout=timeout,
                             cwd=None, env=None, timed_out=False)

    monkeypatch.setattr(shadow, "run_command", _run)
    shadow.run_shadow_lint(project, _make_sdk(tmp_path), shadow_root=shadow_root, timeout=15)

    assert Path(seen["env"]["HOME"]) != Path.home()
    assert seen["env"]["RENFORGE_SAVEDIR"]
    assert seen["adapter_existed"] is True
    assert not Path(seen["env"]["HOME"]).exists()  # removed when the run ends


def test_shadow_lint_command_requests_error_exit_code(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.shadow as shadow
    from renforge.util.subprocess import CommandResult

    project, _source = _make_project(tmp_path)
    shadow_root = tmp_path / "shadow-command"
    shadow_root.mkdir()
    commands: list[list[str]] = []

    def _run(command, *, timeout, max_output_bytes=None, env=None):
        commands.append(list(command))
        assert max_output_bytes == shadow.MAX_DIAGNOSTICS_BYTES
        return CommandResult(
            command=tuple(command),
            returncode=0,
            stdout="",
            stderr="",
            timeout=timeout,
            cwd=None,
            env=None,
            timed_out=False,
        )

    monkeypatch.setattr(shadow, "run_command", _run)

    result = shadow.run_shadow_lint(
        project,
        _make_sdk(tmp_path),
        shadow_root=shadow_root,
        timeout=15,
    )

    assert result.ok is True
    # Ren'Py lint only exits non-zero on reported errors with --error-code.
    assert commands[0][-2:] == ["lint", "--error-code"]


def test_editor_gate_uses_lenient_lint_by_default(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.coordinator as coordinator_module
    from renforge.editor.shadow import ShadowLintResult

    project, _source = _make_project(tmp_path)
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    seen: list[bool] = []

    def fake_validate(*_args, **kwargs):
        seen.append(bool(kwargs.get("error_code")))
        return ShadowLintResult(
            ok=True,
            returncode=0,
            timed_out=False,
            stdout="",
            stderr="",
            truncated=False,
        )

    monkeypatch.setattr(coordinator_module, "validate_shadow_project", fake_validate)
    transaction = SimpleNamespace(
        transaction_id="tx-lenient",
        source_relative_path="script.rpy",
        staged_bytes=b"label start:\n    return\n",
    )

    monkeypatch.delenv("RENFORGE_SHADOW_STRICT_LINT", raising=False)
    coordinator._validate_shadow(transaction)
    monkeypatch.setenv("RENFORGE_SHADOW_STRICT_LINT", "1")
    coordinator._validate_shadow(transaction)

    assert seen == [False, True]


def test_shadow_staged_game_prefix_follows_filesystem_case_rules(monkeypatch) -> None:
    import renforge.editor.shadow as shadow

    # Simulate a case-insensitive filesystem (Windows normcase folds case).
    monkeypatch.setattr(shadow, "_path_key", lambda path: path.casefold())
    base_paths = {
        key.casefold(): key for key in ("game/gui.rpy", "game/game/gui.rpy", "game/game/only.rpy")
    }

    # Game/gui.rpy names the same file as game/gui.rpy there, not the nested one.
    assert shadow._resolve_staged_path("Game/gui.rpy", base_paths) == "game/gui.rpy"
    assert shadow._resolve_staged_path("game/gui.rpy", base_paths) == "game/gui.rpy"
    # The nested reading still applies when the project-relative file is absent.
    assert shadow._resolve_staged_path("Game/only.rpy", base_paths) == "game/game/only.rpy"


def test_editor_shadow_stages_project_relative_key(monkeypatch, tmp_path: Path) -> None:
    import renforge.editor.coordinator as coordinator_module
    from renforge.editor.shadow import ShadowLintResult

    project, _source = _make_project(tmp_path)
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    seen: dict[str, bytes] = {}

    def fake_validate(*_args, **kwargs):
        seen.update(kwargs.get("staged_replacements") or {})
        return ShadowLintResult(
            ok=True,
            returncode=0,
            timed_out=False,
            stdout="",
            stderr="",
            truncated=False,
        )

    monkeypatch.setattr(coordinator_module, "validate_shadow_project", fake_validate)
    transaction = SimpleNamespace(
        transaction_id="tx-nested-game",
        source_relative_path="game/foo.rpy",
        staged_bytes=b"label start:\n    return\n",
    )

    coordinator._validate_shadow(transaction)

    # The editor source path is game-relative; staging it as project-relative
    # avoids colliding with game/foo.rpy when game/game/foo.rpy is the target.
    assert seen == {"game/game/foo.rpy": transaction.staged_bytes}


def test_shadow_lint_truncation_is_not_success(tmp_path: Path) -> None:
    from renforge.editor.shadow import run_shadow_lint

    project, _source = _make_project(tmp_path)
    shadow_root = tmp_path / "shadow-truncated"
    shadow_root.mkdir()
    (shadow_root / ".lint_stdout").write_text("x" * 70000, encoding="utf-8")

    result = run_shadow_lint(
        project,
        _make_sdk(tmp_path),
        shadow_root=shadow_root,
        timeout=15,
    )

    assert result.returncode == 0
    assert result.timed_out is False
    assert result.truncated is True
    assert result.ok is False


def test_shadow_lint_truncation_does_not_block_the_lenient_gate(tmp_path: Path) -> None:
    from renforge.editor.shadow import run_shadow_lint

    project, _source = _make_project(tmp_path)
    shadow_root = tmp_path / "shadow-truncated-lenient"
    shadow_root.mkdir()
    (shadow_root / ".lint_stdout").write_text("x" * 70000, encoding="utf-8")

    result = run_shadow_lint(
        project,
        _make_sdk(tmp_path),
        shadow_root=shadow_root,
        timeout=15,
        error_code=False,
    )

    assert result.truncated is True
    assert result.ok is True


def test_shadow_lint_timeout_is_not_success(tmp_path: Path) -> None:
    from renforge.editor.shadow import run_shadow_lint

    project, _source = _make_project(tmp_path)
    shadow_root = tmp_path / "shadow-timeout"
    shadow_root.mkdir()
    (shadow_root / ".lint_sleep").write_text("1\n", encoding="utf-8")

    result = run_shadow_lint(
        project,
        _make_sdk(tmp_path),
        shadow_root=shadow_root,
        timeout=0.2,
    )

    assert result.timed_out is True
    assert result.returncode == -1
    assert result.ok is False


def test_commit_timeout_rolls_back_and_conflict_is_fail_closed(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    observation = _base_observation(script_generation=7)
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-4",
            "object_id": "obj-independent-4",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=0.2)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    baseline = source.read_bytes()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-timeout")
            commit = _commit(sock, auth, analysis, x=90, y=91, request_id="co-timeout")
            assert commit["ok"] is True
            tx = commit["result"]["transaction_id"]

            status = _wait_for_commit_state(sock, auth, tx, "rolled_back")
            assert source.read_bytes() == baseline

            analysis_2 = _analyze(sock, auth, observation, request_id="an-conflict")
            commit_2 = _commit(sock, auth, analysis_2, x=101, y=102, request_id="co-conflict")
            tx_2 = commit_2["result"]["transaction_id"]
            source.write_text("external\n", encoding="utf-8")

            conflict = _wait_for_commit_state(sock, auth, tx_2, "rollback_conflict")
            assert conflict["result"]["uncertain_paths"] == ["script.rpy"]
            assert source.read_text(encoding="utf-8") == "external\n"
    finally:
        coordinator.close()


def test_terminal_close_rolls_back_published_transaction(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    observation = _base_observation(script_generation=8)
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-terminal-close",
            "object_id": "obj-independent-terminal-close",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=120.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    baseline = source.read_bytes()
    closed = False
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-terminal-close")
            commit = _commit(sock, auth, analysis, x=92, y=93, request_id="co-terminal-close")
            assert commit["ok"] is True
            transaction_id = commit["result"]["transaction_id"]
            assert source.read_bytes() != baseline

        status = coordinator.close()
        closed = True

        assert status["transactions"][transaction_id] == "rolled_back"
        assert source.read_bytes() == baseline
    finally:
        if not closed:
            coordinator.close()


class _RaisingAttestProbe(_Probe):
    """Mirrors BridgeRuntimeProbe: a bridge refusal arrives as a raised error."""

    def attest(self, **kwargs: Any) -> dict[str, Any]:
        super().attest(**kwargs)
        raise EditorError("RUNTIME_PROBE_FAILED", "TARGET_POSITION_MISMATCH")


def test_reload_handshake_rolls_back_when_attestation_raises(tmp_path: Path) -> None:
    """A refused attestation must restore the file before the failure is reported.

    The bridge signals a refusal by raising, not by returning a falsy reply, so
    the rollback has to sit on the exception path too. Otherwise the published
    bytes stay in the author's file until the attestation timer fires.
    """
    project, source = _make_project(tmp_path)
    original_text = source.read_text(encoding="utf-8")
    observation = _base_observation(script_generation=30)
    probe = _RaisingAttestProbe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-30",
            "object_id": "obj-independent-30",
        }
    )
    # Long timeout: the rollback must not depend on the timer firing.
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=120.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=5.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-attest-raise")
            commit = _commit(sock, auth, analysis, x=333, y=444, request_id="co-attest-raise")
            assert commit["ok"] is True
            assert "xpos 333 ypos 444" in source.read_text(encoding="utf-8")

            _send_json(
                sock,
                {
                    "protocol": "renforge-editor",
                    "version": 1,
                    "connection_id": auth["connection_id"],
                    "request_id": "hs-attest-raise",
                    "command": "reload_handshake",
                    "payload": {
                        "transaction_id": commit["result"]["transaction_id"],
                        "script_generation": 31,
                    },
                },
            )
            handshake = _recv_json(sock)
            assert handshake["ok"] is False
            assert probe.attest_calls
            assert source.read_text(encoding="utf-8") == original_text
    finally:
        coordinator.close()


def test_reload_handshake_marks_committed_after_independent_attestation(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    observation = _base_observation(script_generation=12)
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-5",
            "object_id": "obj-independent-5",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-commit")
            commit = _commit(sock, auth, analysis, x=333, y=444, request_id="co-commit")
            assert commit["ok"] is True
            tx = commit["result"]["transaction_id"]
            assert "xpos 333 ypos 444" in source.read_text(encoding="utf-8")

            _send_json(
                sock,
                {
                    "protocol": "renforge-editor",
                    "version": 1,
                    "connection_id": auth["connection_id"],
                    "request_id": "hs-1",
                    "command": "reload_handshake",
                    "payload": {
                        "transaction_id": tx,
                        "script_generation": 13,
                    },
                },
            )
            handshake = _recv_json(sock)
            assert handshake["ok"] is True
            assert handshake["result"]["state"] == "committed"
            assert probe.attest_calls
    finally:
        coordinator.close()


def test_reload_handshake_rolls_back_when_rebind_is_ambiguous(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    observation = _base_observation(script_generation=20)
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-ambiguous",
            "object_id": "obj-independent-ambiguous",
        },
        attest_reply={"ok": False, "error": "AMBIGUOUS_REBIND"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    baseline = source.read_bytes()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-ambiguous")
            commit = _commit(sock, auth, analysis, x=300, y=301, request_id="co-ambiguous")
            transaction_id = commit["result"]["transaction_id"]

            _send_json(
                sock,
                {
                    "protocol": "renforge-editor",
                    "version": 1,
                    "connection_id": auth["connection_id"],
                    "request_id": "hs-ambiguous",
                    "command": "reload_handshake",
                    "payload": {
                        "transaction_id": transaction_id,
                        "script_generation": 21,
                    },
                },
            )
            handshake = _recv_json(sock)
            assert handshake["ok"] is False
            assert handshake["error"]["code"] == "ATTESTATION_FAILED"
            assert source.read_bytes() == baseline

            status = _commit_status(sock, auth, transaction_id, request_id="st-ambiguous")
            assert status["result"]["state"] == "rolled_back"
    finally:
        coordinator.close()


def test_say_what_style_position_commit_preserves_crlf_gui_source(tmp_path: Path) -> None:
    root = tmp_path / "project"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    screens = game_dir / "screens.rpy"
    screens.write_text(
        'screen say(who, what):\n'
        '    text what id "what" style "say_dialogue"\n'
        '\n'
        'style say_dialogue:\n'
        '    xpos gui.dialogue_xpos\n'
        '    ypos gui.dialogue_ypos\n',
        encoding="utf-8",
    )
    gui = game_dir / "gui.rpy"
    original = (
        b"define gui.dialogue_xpos = gui.scale(268)\r\n"
        b"define gui.dialogue_ypos = gui.scale(50)\r\n"
    )
    gui.write_bytes(original)
    observation = {
        "runtime_key": {
            "screen": "say",
            "invocation_path": "say",
            "widget_id": "what",
            "source_location": ["screens.rpy", 2],
            "instance_discriminator": {"kind": "singleton", "instance_count": 1},
            "ancestry": [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["screens.rpy", 1],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Text",
                    "source_location": ["screens.rpy", 2],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        },
        "rect": [268, 585, 500, 30],
        "measurement_method": "scene_tree_text",
        "frame_id": "say-frame",
        "script_generation": 4,
        "object_id": "say-what",
    }
    probe = _Probe(observe_reply={**observation, "frame_id": "say-independent"})
    coordinator = EditorCoordinator(
        RenpyProject(root),
        _make_sdk(tmp_path),
        attestation_timeout=2.0,
    )
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-say-crlf")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"]["move"] is True

            commit = _commit(
                sock,
                auth,
                analysis,
                x=288,
                y=80,
                request_id="co-say-crlf",
            )
            assert commit["ok"] is True
            assert gui.read_bytes() == original.replace(b"268", b"288").replace(b"50", b"80")
    finally:
        coordinator.close()


def _say_who_observation() -> dict[str, Any]:
    return {
        "runtime_key": {
            "screen": "say",
            "invocation_path": "say",
            "widget_id": "who",
            "source_location": ["screens.rpy", 5],
            "instance_discriminator": {"kind": "singleton", "instance_count": 1},
            "ancestry": [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["screens.rpy", 1],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Text",
                    "source_location": ["screens.rpy", 5],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        },
        "rect": [240, 535, 80, 24],
        "measurement_method": "scene_tree_text",
        "frame_id": "say-who-frame",
        "script_generation": 4,
        "object_id": "say-who",
    }


def _write_say_who_project(tmp_path: Path, *, gui_bytes: bytes) -> tuple[Path, Path]:
    root = tmp_path / "project"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    screens = game_dir / "screens.rpy"
    screens.write_text(
        'screen say(who, what):\n'
        '    window:\n'
        '        id "namebox"\n'
        '        style "namebox"\n'
        '        text who id "who"\n'
        '    text what id "what" style "say_dialogue"\n'
        '\n'
        'style namebox:\n'
        '    xpos gui.name_xpos\n'
        '    ypos gui.name_ypos\n',
        encoding="utf-8",
    )
    gui = game_dir / "gui.rpy"
    gui.write_bytes(gui_bytes)
    return screens, gui


def test_say_who_style_position_commit_writes_gui_name_vars(tmp_path: Path) -> None:
    original = (
        b"define gui.name_xpos = gui.scale(240)\r\n"
        b"define gui.name_ypos = gui.scale(0)\r\n"
        b"define gui.dialogue_xpos = gui.scale(268)\r\n"
    )
    _screens, gui = _write_say_who_project(tmp_path, gui_bytes=original)
    observation = _say_who_observation()
    probe = _Probe(observe_reply={**observation, "frame_id": "say-who-independent"})
    coordinator = EditorCoordinator(
        RenpyProject(tmp_path / "project"),
        _make_sdk(tmp_path),
        attestation_timeout=2.0,
    )
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-say-who")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"]["move"] is True
            source_key = analysis["result"]["source_key"]
            assert source_key["position_mode"] == "style_gui_namebox"
            assert source_key["gui_xpos_var"] == "gui.name_xpos"
            assert source_key["gui_ypos_var"] == "gui.name_ypos"
            assert source_key["gui_style_name"] == "namebox"

            commit = _commit(
                sock,
                auth,
                analysis,
                x=260,
                y=30,
                request_id="co-say-who",
            )
            assert commit["ok"] is True
            assert gui.read_bytes() == (
                b"define gui.name_xpos = gui.scale(260)\r\n"
                b"define gui.name_ypos = gui.scale(30)\r\n"
                b"define gui.dialogue_xpos = gui.scale(268)\r\n"
            )
    finally:
        coordinator.close()


def test_say_who_style_position_variant_stays_locked(tmp_path: Path) -> None:
    gui_bytes = (
        b"define gui.name_xpos = gui.scale(240)\n"
        b"define gui.name_ypos = gui.scale(0)\n"
        b"\n"
        b"init python:\n"
        b"    @gui.variant\n"
        b"    def small():\n"
        b"        gui.name_xpos = gui.scale(90)\n"
    )
    _write_say_who_project(tmp_path, gui_bytes=gui_bytes)
    observation = _say_who_observation()
    probe = _Probe(observe_reply={**observation, "frame_id": "say-who-variant"})
    coordinator = EditorCoordinator(
        RenpyProject(tmp_path / "project"),
        _make_sdk(tmp_path),
        attestation_timeout=2.0,
    )
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-say-who-var")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"]["move"] is False
            assert analysis["result"]["lock_reason"]["code"] == "STYLE_POSITION_VARIANT_UNSUPPORTED"
    finally:
        coordinator.close()


def test_say_who_style_position_rejects_mixed_textbutton_intent(tmp_path: Path) -> None:
    root = tmp_path / "project"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    (game_dir / "screens.rpy").write_text(
        'screen say(who, what):\n'
        '    window:\n'
        '        id "namebox"\n'
        '        style "namebox"\n'
        '        text who id "who"\n'
        '    text what id "what" style "say_dialogue"\n'
        '\n'
        'style namebox:\n'
        '    xpos gui.name_xpos\n'
        '    ypos gui.name_ypos\n'
        '\n'
        'screen hud:\n'
        '    textbutton "Play" id "start_btn" xpos 12 ypos 10 action NullAction()\n',
        encoding="utf-8",
    )
    (game_dir / "gui.rpy").write_bytes(
        b"define gui.name_xpos = gui.scale(240)\n"
        b"define gui.name_ypos = gui.scale(0)\n"
    )
    who_obs = _say_who_observation()
    button_obs = {
        "runtime_key": {
            "screen": "hud",
            "invocation_path": "hud",
            "widget_id": "start_btn",
            "source_location": ["screens.rpy", 13],
            "instance_discriminator": {"kind": "singleton", "instance_count": 1},
            "ancestry": [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["screens.rpy", 12],
                    "screen_owner": "hud",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Button",
                    "source_location": ["screens.rpy", 13],
                    "screen_owner": "hud",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        },
        "rect": [12, 10, 120, 40],
        "measurement_method": "focus_list",
        "frame_id": "hud-frame",
        "script_generation": 4,
        "object_id": "hud-btn",
    }

    class _KeyedProbe(RuntimeProbe):
        def __init__(self) -> None:
            self._replies = {"who": who_obs, "start_btn": button_obs}
            self._counts: dict[str, int] = {}

        def observe(self, runtime_key: dict[str, Any], *, deadline: float) -> dict[str, Any]:
            widget_id = str(runtime_key.get("widget_id"))
            reply = dict(self._replies[widget_id])
            self._counts[widget_id] = self._counts.get(widget_id, 0) + 1
            reply["frame_id"] = f"{reply['frame_id']}-{self._counts[widget_id]}"
            return reply

        def attest(
            self,
            *,
            transaction_id: str,
            script_generation: int,
            deadline: float,
            expected_targets: list[dict[str, Any]],
        ) -> dict[str, Any]:
            return {"ok": True, "state": "all_targets_attested"}

    coordinator = EditorCoordinator(
        RenpyProject(root),
        _make_sdk(tmp_path),
        attestation_timeout=2.0,
    )
    coordinator.attach_runtime_probe(_KeyedProbe())
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            who_analysis = _analyze(sock, auth, who_obs, request_id="an-who-mix")
            button_analysis = _analyze(sock, auth, button_obs, request_id="an-btn-mix")
            assert who_analysis["ok"] is True
            assert button_analysis["ok"] is True
            mixed = _send_editor_command(
                sock,
                auth,
                command="commit",
                payload={
                    "session_id": auth["session_id"],
                    "intents": [
                        {
                            "analysis_id": who_analysis["result"]["analysis_id"],
                            "source_key": who_analysis["result"]["source_key"],
                            "x": 260,
                            "y": 30,
                        },
                        {
                            "analysis_id": button_analysis["result"]["analysis_id"],
                            "source_key": button_analysis["result"]["source_key"],
                            "x": 20,
                            "y": 18,
                        },
                    ],
                },
                request_id="co-who-mix",
            )
            assert mixed["ok"] is False
            assert mixed["error"]["code"] == "MULTI_FILE_WRITE_UNSUPPORTED"
    finally:
        coordinator.close()


def test_say_who_style_position_locks_when_who_is_outside_namebox(tmp_path: Path) -> None:
    root = tmp_path / "project"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    (game_dir / "screens.rpy").write_text(
        'screen say(who, what):\n'
        '    text who id "who"\n'
        '    text what id "what" style "say_dialogue"\n'
        '\n'
        'style namebox:\n'
        '    xpos gui.name_xpos\n'
        '    ypos gui.name_ypos\n',
        encoding="utf-8",
    )
    (game_dir / "gui.rpy").write_bytes(
        b"define gui.name_xpos = gui.scale(240)\n"
        b"define gui.name_ypos = gui.scale(0)\n"
    )
    observation = {
        "runtime_key": {
            "screen": "say",
            "invocation_path": "say",
            "widget_id": "who",
            "source_location": ["screens.rpy", 2],
            "instance_discriminator": {"kind": "singleton", "instance_count": 1},
            "ancestry": [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["screens.rpy", 1],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Text",
                    "source_location": ["screens.rpy", 2],
                    "screen_owner": "say",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        },
        "rect": [240, 535, 80, 24],
        "measurement_method": "scene_tree_text",
        "frame_id": "say-who-orphan",
        "script_generation": 4,
        "object_id": "say-who-orphan",
    }
    probe = _Probe(observe_reply=observation)
    coordinator = EditorCoordinator(
        RenpyProject(root),
        _make_sdk(tmp_path),
        attestation_timeout=2.0,
    )
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-who-orphan")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"]["move"] is False
            assert analysis["result"]["lock_reason"]["code"] == "STYLE_POSITION_SOURCE_UNRESOLVED"
    finally:
        coordinator.close()


@pytest.mark.parametrize(
    "crop_state,expected_code",
    [
        ("unknown", "ANCESTRY_CROP_UNPROVEN"),
        ("mystery", "ANCESTRY_CROP_UNPROVEN"),
    ],
)
def test_analyze_target_denies_unproven_crop_states(tmp_path: Path, crop_state: str, expected_code: str) -> None:
    project, _ = _make_project(tmp_path)
    observation = _base_observation()
    observation["runtime_key"]["ancestry"][1]["crop_state"] = crop_state
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-6",
            "object_id": "obj-independent-6",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint, nonce="nonce-unproven")
            reply = _analyze(sock, auth, observation, request_id="an-crop")
            assert reply["ok"] is True
            assert reply["result"]["lock_reason"]["code"] == expected_code
            assert reply["result"]["capabilities"] == {"move": False, "resize": False}
    finally:
        coordinator.close()


def test_repetition_lock_outranks_a_source_form_lock(tmp_path: Path) -> None:
    """Issue #42: a repeated statement locks for being repeated, not for its form.

    Both gates are true for a repeated `use` whose position is an expression.
    Reporting the source-form reason would hide the one that actually blocks the
    edit, and would make the message depend on which gate ran last.
    """
    project, source = _make_project(tmp_path)
    source.write_text(
        "screen test_screen:\n"
        '    textbutton "Play" id "start_btn" xpos left_x ypos 10 action NullAction()\n',
        encoding="utf-8",
    )
    observation = _base_observation()
    observation["runtime_key"]["instance_discriminator"] = {
        "kind": "use",
        "instance_count": 2,
        "repeated": True,
        "instance_key": ["0", "17", "12"],
    }
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-42",
            "object_id": "obj-independent-42",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-repeat-precedence")
            assert analysis["ok"] is True
            assert analysis["result"]["lock_reason"]["code"] == "REPEATED_USE_UNSUPPORTED"
            assert analysis["result"]["capabilities"] == {"move": False, "resize": False}
    finally:
        coordinator.close()


def test_single_viewport_ancestor_no_longer_locks(tmp_path: Path) -> None:
    """Issue #44: one viewport is editable; the engine offsets its focus rects."""
    project, _ = _make_project(tmp_path)
    observation = _base_observation()
    observation["runtime_key"]["ancestry"].insert(
        1,
        {
            **observation["runtime_key"]["ancestry"][0],
            "index": 1,
            "type": "Viewport",
            "crop_state": "viewport",
        },
    )
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-44",
            "object_id": "obj-independent-44",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-viewport")
            assert analysis["ok"] is True
            assert analysis["result"]["lock_reason"] is None
            assert analysis["result"]["capabilities"] == {"move": True, "resize": False}
    finally:
        coordinator.close()


def test_pure_transform_crop_ancestor_no_longer_locks(tmp_path: Path) -> None:
    """Issue #45: pure Transform(crop=) is editable; Crop() is the same runtime object."""
    project, _ = _make_project(tmp_path)
    observation = _base_observation()
    observation["runtime_key"]["ancestry"].insert(
        1,
        {
            **observation["runtime_key"]["ancestry"][0],
            "index": 1,
            "type": "Transform",
            "crop_state": "transform_crop",
        },
    )
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-45",
            "object_id": "obj-independent-45",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-crop")
            assert analysis["ok"] is True
            assert analysis["result"]["lock_reason"] is None
            assert analysis["result"]["capabilities"] == {"move": True, "resize": False}
    finally:
        coordinator.close()


def test_transform_crop_composite_stays_locked(tmp_path: Path) -> None:
    """Issue #45: crop+rotate/zoom stays locked under a distinct code (#46 scope)."""
    project, _ = _make_project(tmp_path)
    observation = _base_observation()
    observation["runtime_key"]["ancestry"].insert(
        1,
        {
            **observation["runtime_key"]["ancestry"][0],
            "index": 1,
            "type": "Transform",
            "crop_state": "transform_crop_composite",
        },
    )
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-45b",
            "object_id": "obj-independent-45b",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-crop-composite")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"] == {"move": False, "resize": False}
            assert analysis["result"]["lock_reason"]["code"] == "TRANSFORM_CROP_COMPOSITE_UNSUPPORTED"
    finally:
        coordinator.close()


def test_transform_crop_partial_stays_locked(tmp_path: Path) -> None:
    """Issue #45: partially crop-clipped targets stay locked (Codex P1)."""
    project, _ = _make_project(tmp_path)
    observation = _base_observation()
    observation["runtime_key"]["ancestry"].insert(
        1,
        {
            **observation["runtime_key"]["ancestry"][0],
            "index": 1,
            "type": "Transform",
            "crop_state": "transform_crop_partial",
        },
    )
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-45c",
            "object_id": "obj-independent-45c",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-crop-partial")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"] == {"move": False, "resize": False}
            assert analysis["result"]["lock_reason"]["code"] == "TRANSFORM_CROP_PARTIAL_UNSUPPORTED"
    finally:
        coordinator.close()


def test_transform_crop_unproven_stays_locked(tmp_path: Path) -> None:
    """Issue #45: fail closed when full-visibility cannot be measured (Codex P2)."""
    project, _ = _make_project(tmp_path)
    observation = _base_observation()
    observation["runtime_key"]["ancestry"].insert(
        1,
        {
            **observation["runtime_key"]["ancestry"][0],
            "index": 1,
            "type": "Transform",
            "crop_state": "transform_crop_unproven",
        },
    )
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-45d",
            "object_id": "obj-independent-45d",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-crop-unproven")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"] == {"move": False, "resize": False}
            assert analysis["result"]["lock_reason"]["code"] == "TRANSFORM_CROP_UNPROVEN"
    finally:
        coordinator.close()


def test_nested_transform_crop_stays_locked(tmp_path: Path) -> None:
    """Issue #45: two crop transforms in ancestry stay locked (Codex P2)."""
    project, _ = _make_project(tmp_path)
    observation = _base_observation()
    crop_node = {
        **observation["runtime_key"]["ancestry"][0],
        "type": "Transform",
        "crop_state": "transform_crop",
    }
    observation["runtime_key"]["ancestry"] = [
        observation["runtime_key"]["ancestry"][0],
        {**crop_node, "index": 1},
        {**crop_node, "index": 2},
        observation["runtime_key"]["ancestry"][1],
    ]
    probe = _Probe(
        observe_reply={
            **observation,
            "frame_id": "independent-frame-45e",
            "object_id": "obj-independent-45e",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-crop-nested")
            assert analysis["ok"] is True
            assert analysis["result"]["capabilities"] == {"move": False, "resize": False}
            assert analysis["result"]["lock_reason"]["code"] == "NESTED_TRANSFORM_CROP_UNSUPPORTED"
    finally:
        coordinator.close()


def test_runtime_key_ordinal_drift_is_ignored_for_single_static_instance(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    observation = _base_observation()
    observation["runtime_key"]["instance_discriminator"] = {
        "kind": "static",
        "instance_count": 1,
        "ordinal": 6,
    }
    drifted_runtime_key = json.loads(json.dumps(observation["runtime_key"]))
    drifted_runtime_key["instance_discriminator"]["ordinal"] = 7
    probe = _Probe(
        observe_reply={
            **observation,
            "runtime_key": drifted_runtime_key,
            "frame_id": "independent-frame-7",
            "object_id": "obj-independent-7",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analysis = _analyze(sock, auth, observation, request_id="an-ordinal-drift")
            assert analysis["ok"] is True
            assert analysis["result"]["lock_reason"] is None
            assert analysis["result"]["capabilities"] == {"move": True, "resize": False}

            probe.observe_reply["runtime_key"]["widget_id"] = "changed_btn"
            commit = _commit(sock, auth, analysis, x=30, y=40, request_id="co-stable-mismatch")
            assert commit["ok"] is False
            assert commit["error"]["code"] == "RUNTIME_KEY_MISMATCH"
    finally:
        coordinator.close()


def test_recover_staged_transaction_with_matching_original_bytes(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    sdk = _make_sdk(tmp_path)
    coordinator = EditorCoordinator(project, sdk)
    transaction_root = coordinator._transaction_root
    transaction_id = "recovered-staged-original"
    original_bytes = source.read_bytes()
    staged_bytes = original_bytes.replace(b'"Play"', b'"Recovered"')
    _write_recovered_staged_transaction(
        transaction_root,
        transaction_id=transaction_id,
        state="staged",
        original_bytes=original_bytes,
        staged_bytes=staged_bytes,
    )
    coordinator._recover_transactions()
    status = coordinator.close()
    assert status["transactions"][transaction_id] == "rolled_back"
    assert status["recovered"] == [transaction_id]
    assert coordinator._transactions[transaction_id].uncertain_paths == []
    assert source.read_bytes() == original_bytes


def test_recover_staged_transaction_with_matching_staged_bytes_rolls_back(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    sdk = _make_sdk(tmp_path)
    coordinator = EditorCoordinator(project, sdk)
    transaction_root = coordinator._transaction_root
    transaction_id = "recovered-staged-matching-staged"
    original_bytes = source.read_bytes()
    staged_bytes = original_bytes.replace(b'"Play"', b'"Recovered"')
    source.write_bytes(staged_bytes)
    _write_recovered_staged_transaction(
        transaction_root,
        transaction_id=transaction_id,
        state="staged",
        original_bytes=original_bytes,
        staged_bytes=staged_bytes,
    )
    coordinator._recover_transactions()
    status = coordinator.close()
    assert status["transactions"][transaction_id] == "rolled_back"
    assert source.read_bytes() == original_bytes


def test_recover_staged_transaction_conflict_keeps_tampered_source(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    sdk = _make_sdk(tmp_path)
    coordinator = EditorCoordinator(project, sdk)
    transaction_root = coordinator._transaction_root
    transaction_id = "recovered-staged-conflict"
    original_bytes = source.read_bytes()
    staged_bytes = original_bytes.replace(b'"Play"', b'"Recovered"')
    source.write_bytes(b"tampered\n")
    _write_recovered_staged_transaction(
        transaction_root,
        transaction_id=transaction_id,
        state="staged",
        original_bytes=original_bytes,
        staged_bytes=staged_bytes,
    )
    coordinator._recover_transactions()
    status = coordinator.close()
    assert status["transactions"][transaction_id] == "rollback_conflict"
    assert coordinator._transactions[transaction_id].uncertain_paths == [ "script.rpy" ]
    assert source.read_bytes() == b"tampered\n"


def test_close_fails_closed_while_a_handler_is_still_running(tmp_path: Path) -> None:
    """A handler still executing a command must not be reported as a clean stop.

    ``BridgeSession`` only keeps the project lock when ``close()`` signals
    failure. Reporting success here lets it kill Ren'Py, remove the artifacts and
    release the lock while the surviving handler can still reach
    ``atomic_write_file`` and publish source into a stopped session.
    """
    project, _source = _make_project(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    class _BlockingProbe(_Probe):
        def observe(self, runtime_key: dict[str, Any], *, deadline: float) -> dict[str, Any]:
            entered.set()
            release.wait(timeout=10.0)
            return super().observe(runtime_key, deadline=deadline)

    observation = _base_observation()
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(_BlockingProbe(observe_reply=observation))
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=5.0) as sock:
            auth = _auth(sock, endpoint)
            # Send without reading: the handler must still be inside the command
            # when close() runs.
            _send_json(
                sock,
                {
                    "protocol": "renforge-editor",
                    "version": 1,
                    "connection_id": auth["connection_id"],
                    "request_id": "an-blocking",
                    "command": "analyze_target",
                    "payload": {"observation": observation},
                },
            )
            assert entered.wait(timeout=5.0), "handler never entered the probe"

            with pytest.raises(EditorError) as excinfo:
                coordinator.close(timeout=0.2)
            assert excinfo.value.code == "SHUTDOWN_INCOMPLETE"
            assert excinfo.value.details["active_commands"] == 1

            # Still blocked: a second attempt must fail again. This is what proves
            # the survivor stayed tracked — the handler discards itself from
            # _connection_threads in its own finally, so once released a retry
            # would succeed even if the first close() had dropped the reference.
            with pytest.raises(EditorError) as retry_excinfo:
                coordinator.close(timeout=0.2)
            assert retry_excinfo.value.code == "SHUTDOWN_INCOMPLETE"
            assert retry_excinfo.value.details["active_commands"] == 1

        release.set()
        assert coordinator.close(timeout=10.0)["transactions"] == {}
    finally:
        release.set()
        coordinator.close(timeout=10.0)


class _TimeoutProbeSocket:
    """Socket stand-in that records settimeout without performing I/O."""

    def __init__(self, initial_timeout: float | None) -> None:
        self._timeout = initial_timeout
        self.settimeout_calls: list[float | None] = []

    def gettimeout(self) -> float | None:
        return self._timeout

    def settimeout(self, value: float | None) -> None:
        self.settimeout_calls.append(value)
        self._timeout = value


@pytest.mark.parametrize(
    ("initial_timeout", "expected_during_commit"),
    [
        (2.0, _COMMIT_SOCKET_TIMEOUT_SECONDS),
        (_COMMIT_SOCKET_TIMEOUT_SECONDS + 10.0, _COMMIT_SOCKET_TIMEOUT_SECONDS + 10.0),
    ],
)
def test_commit_helper_raises_and_restores_socket_timeout(
    monkeypatch: pytest.MonkeyPatch,
    initial_timeout: float,
    expected_during_commit: float,
) -> None:
    import sys

    sock = _TimeoutProbeSocket(initial_timeout=initial_timeout)
    auth = {"connection_id": "c1", "session_id": "s1"}
    analysis = {
        "result": {
            "analysis_id": "a1",
            "source_key": {"path": "script.rpy", "line": 2, "baseline_sha256": "deadbeef"},
        }
    }
    module = sys.modules[__name__]

    def fake_send(target: Any, payload: dict[str, Any]) -> None:
        assert target is sock
        assert target.gettimeout() == expected_during_commit
        assert payload["command"] == "commit"

    def fake_recv(target: Any) -> dict[str, Any]:
        assert target is sock
        assert target.gettimeout() == expected_during_commit
        return {"ok": True, "result": {"transaction_id": "tx", "state": "published"}}

    monkeypatch.setattr(module, "_send_json", fake_send)
    monkeypatch.setattr(module, "_recv_json", fake_recv)

    reply = _commit(sock, auth, analysis, x=1, y=2, request_id="co-timeout-budget")
    assert reply["ok"] is True
    assert sock.settimeout_calls == [expected_during_commit, initial_timeout]
    assert sock.gettimeout() == initial_timeout


def test_commit_helper_restores_timeout_when_recv_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    sock = _TimeoutProbeSocket(initial_timeout=None)
    auth = {"connection_id": "c1", "session_id": "s1"}
    analysis = {
        "result": {
            "analysis_id": "a1",
            "source_key": {"path": "script.rpy", "line": 2, "baseline_sha256": "deadbeef"},
        }
    }
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_send_json", lambda *_args, **_kwargs: None)

    def boom(_target: Any) -> dict[str, Any]:
        raise TimeoutError("simulated recv failure")

    monkeypatch.setattr(module, "_recv_json", boom)

    with pytest.raises(TimeoutError, match="simulated recv failure"):
        _commit(sock, auth, analysis, x=1, y=2, request_id="co-timeout-restore")

    assert sock.settimeout_calls[0] == _COMMIT_SOCKET_TIMEOUT_SECONDS
    assert sock.settimeout_calls[-1] is None
    assert sock.gettimeout() is None


@pytest.mark.parametrize(
    "error",
    [
        BrokenPipeError(32, "Broken pipe"),
        ConnectionResetError(104, "Connection reset by peer"),
        ConnectionAbortedError(53, "Software caused connection abort"),
    ],
)
def test_send_json_swallows_closed_peer_errors(tmp_path: Path, error: OSError) -> None:
    project, _ = _make_project(tmp_path)
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))

    class _ClosedPeer:
        def sendall(self, _data: bytes) -> None:
            raise error

    # Must not raise: closed-peer errors are expected after a client timeout.
    coordinator._send_json(_ClosedPeer(), {"ok": True})  # type: ignore[arg-type]


def test_read_frame_treats_connection_reset_as_eof(tmp_path: Path) -> None:
    project, _ = _make_project(tmp_path)
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))

    class _ResetPeer:
        def readline(self, _limit: int) -> bytes:
            raise ConnectionResetError(54, "Connection reset by peer")

    assert coordinator._read_frame(_ResetPeer(), 1024) == (None, "EOF")


def test_send_json_propagates_unexpected_oserror(tmp_path: Path) -> None:
    project, _ = _make_project(tmp_path)
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))

    class _UnexpectedPeer:
        def sendall(self, _data: bytes) -> None:
            raise OSError(22, "Invalid argument")

    with pytest.raises(OSError, match="Invalid argument"):
        coordinator._send_json(_UnexpectedPeer(), {"ok": True})  # type: ignore[arg-type]



def _make_imagebutton_project(tmp_path: Path) -> tuple[RenpyProject, Path]:
    root = tmp_path / "project_img"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    imagebutton id "start_btn" idle Solid("#4c6ef5", xysize=(80, 48)) '
        "xpos 12 ypos 10 action NullAction()\n",
        encoding="utf-8",
    )
    return RenpyProject(root), source


def test_analyze_and_commit_imagebutton_statement(tmp_path: Path) -> None:
    project, source = _make_imagebutton_project(tmp_path)
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "ImageButton"
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-img",
            "object_id": "obj-independent-img",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-img")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": False}
            assert result["source_key"]["statement_kind"] == "imagebutton"
            assert result["original_position"] == [12, 10]

            committed = _commit(sock, auth, analyzed, x=40, y=50, request_id="co-img")
            assert committed.get("ok") is True, (
                f"error={committed.get('error')!r} diagnostics={committed.get('diagnostics')!r} full={committed!r}"
            )
            assert committed["result"]["state"] == "published"
            assert committed["result"]["source_relative_path"] == "script.rpy"
            assert "xpos 40 ypos 50" in source.read_text(encoding="utf-8")
            assert 'imagebutton id "start_btn"' in source.read_text(encoding="utf-8")

            _send_json(
                sock,
                {
                    "protocol": "renforge-editor",
                    "version": 1,
                    "connection_id": auth["connection_id"],
                    "request_id": "hs-img",
                    "command": "reload_handshake",
                    "payload": {
                        "transaction_id": committed["result"]["transaction_id"],
                        "script_generation": 13,
                    },
                },
            )
            handshake = _recv_json(sock)
            assert handshake["ok"] is True
            assert handshake["result"]["state"] == "committed"
    finally:
        coordinator.close()

    assert "xpos 40 ypos 50" in source.read_text(encoding="utf-8")


def test_commit_rejects_mismatched_statement_kind(tmp_path: Path) -> None:
    project, source = _make_imagebutton_project(tmp_path)
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "ImageButton"
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-mismatch",
            "object_id": "obj-independent-mismatch",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-mismatch")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            mismatched_source_key = dict(result["source_key"])
            mismatched_source_key["statement_kind"] = "textbutton"
            with coordinator._lock:
                record = coordinator._analyses[result["analysis_id"]]
                record.source_key = mismatched_source_key
            analyzed["result"]["source_key"] = mismatched_source_key

            committed = _commit(sock, auth, analyzed, x=40, y=50, request_id="co-mismatch")
            assert committed["ok"] is False
            assert committed["error"]["code"] == "STATEMENT_KIND_MISMATCH"
            assert committed["error"]["message"] == "source_key statement_kind does not match source line"
            assert "xpos 12 ypos 10" in source.read_text(encoding="utf-8")
    finally:
        coordinator.close()


def test_analyze_rejects_unsupported_statement_kind(tmp_path: Path) -> None:
    project, source = _make_project(tmp_path)
    source.write_text(
        "screen test_screen:\n"
        '    frame id "start_btn" xpos 12 ypos 10:\n'
        '        text "x"\n',
        encoding="utf-8",
    )
    observation = _base_observation()
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-frame",
            "object_id": "obj-independent-frame",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            reply = _analyze(sock, auth, observation, request_id="an-frame")
            assert reply["ok"] is True
            assert reply["result"]["capabilities"] == {"move": False, "resize": False}
            assert reply["result"]["lock_reason"]["code"] == "MULTILINE_STATEMENT_REJECTED"
    finally:
        coordinator.close()


def _make_add_project(tmp_path: Path) -> tuple[RenpyProject, Path]:
    root = tmp_path / "project_add"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    add Solid("#4f46e5", xysize=(160, 100)) id "start_btn" xpos 12 ypos 10\n',
        encoding="utf-8",
    )
    return RenpyProject(root), source


def _add_observation(script_generation: int = 12) -> dict[str, Any]:
    observation = _base_observation(script_generation=script_generation)
    observation["measurement_method"] = "scene_tree_displayable"
    observation["runtime_key"]["ancestry"][1]["type"] = "Solid"
    return observation


def test_analyze_and_commit_add_statement(tmp_path: Path) -> None:
    project, source = _make_add_project(tmp_path)
    observation = _add_observation()
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-add",
            "object_id": "obj-independent-add",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-add")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": False}
            assert result["source_key"]["statement_kind"] == "add"
            assert result["original_position"] == [12, 10]

            committed = _commit(sock, auth, analyzed, x=40, y=50, request_id="co-add")
            assert committed.get("ok") is True, (
                f"error={committed.get('error')!r} diagnostics={committed.get('diagnostics')!r}"
            )
            assert committed["result"]["state"] == "published"
            assert "xpos 40 ypos 50" in source.read_text(encoding="utf-8")
            assert 'id "start_btn"' in source.read_text(encoding="utf-8")
    finally:
        coordinator.close()


def test_analyze_add_rejects_focus_list_measurement(tmp_path: Path) -> None:
    project, _source = _make_add_project(tmp_path)
    observation = _add_observation()
    observation["measurement_method"] = "focus_list"
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-add-focus",
            "object_id": "obj-independent-add-focus",
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-add-focus")
            assert analyzed["ok"] is True
            assert analyzed["result"]["lock_reason"]["code"] == "MEASUREMENT_METHOD_INVALID"
            assert analyzed["result"]["capabilities"]["move"] is False
    finally:
        coordinator.close()


def test_analyze_and_commit_frame_statement(tmp_path: Path) -> None:
    root = tmp_path / "project_frame"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    frame id "start_btn" xpos 12 ypos 10 xysize (80, 48) background Solid("#22c55e")\n',
        encoding="utf-8",
    )
    observation = _add_observation()
    observation["runtime_key"]["ancestry"][1]["type"] = "Window"
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-frameok",
            "object_id": "obj-independent-frameok",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(RenpyProject(root), _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-frame-ok")
            assert analyzed["ok"] is True
            assert analyzed["result"]["lock_reason"] is None
            assert analyzed["result"]["source_key"]["statement_kind"] == "frame"
            committed = _commit(sock, auth, analyzed, x=22, y=30, request_id="co-frame-ok")
            assert committed.get("ok") is True, committed
            assert "xpos 22 ypos 30" in source.read_text(encoding="utf-8")
    finally:
        coordinator.close()


def _make_bar_project(tmp_path: Path) -> tuple[RenpyProject, Path]:
    root = tmp_path / "project_bar"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    bar value StaticValue(50) range 100 id "start_btn" '
        "xpos 12 ypos 10 xsize 40 ysize 10\n",
        encoding="utf-8",
    )
    return RenpyProject(root), source


def test_analyze_and_commit_bar_statement(tmp_path: Path) -> None:
    project, source = _make_bar_project(tmp_path)
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "Bar"
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-bar",
            "object_id": "obj-independent-bar",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-bar")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": True}
            assert result["source_key"]["statement_kind"] == "bar"
            assert result["source_key"]["size_mode"] == "xsize_ysize"
            assert result["original_position"] == [12, 10]
            assert result["original_size"] == [40, 10]

            committed = _commit(sock, auth, analyzed, x=40, y=50, request_id="co-bar")
            assert committed["ok"] is True
            assert committed["result"]["state"] == "published"
            text = source.read_text(encoding="utf-8")
            assert "xpos 40 ypos 50" in text
            assert 'bar value StaticValue(50) range 100 id "start_btn"' in text
            assert "xsize 40 ysize 10" in text
    finally:
        coordinator.close()




def test_analyze_and_commit_bar_resize(tmp_path: Path) -> None:
    project, source = _make_bar_project(tmp_path)
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "Bar"
    # Independent focus rect must carry positive width/height for resize unlock.
    observation["rect"] = [12, 10, 40, 10]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-bar-resize",
            "object_id": "obj-independent-bar-resize",
            "rect": [12, 10, 40, 10],
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-bar-resize")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["capabilities"] == {"move": True, "resize": True}
            assert result["original_size"] == [40, 10]

            committed = _commit(
                sock,
                auth,
                analyzed,
                x=12,
                y=10,
                w=80,
                h=18,
                request_id="co-bar-resize",
            )
            assert committed["ok"] is True
            assert committed["result"]["state"] == "published"
            text = source.read_text(encoding="utf-8")
            assert "xpos 12 ypos 10" in text
            assert "xsize 80 ysize 18" in text
    finally:
        coordinator.close()


def test_bar_resize_commit_rejects_unmeasured_runtime_size(tmp_path: Path) -> None:
    project, source = _make_bar_project(tmp_path)
    baseline = source.read_bytes()
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "Bar"
    observation["rect"] = [12, 10, 0, 0]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-bar-unmeasured-size",
            "object_id": "obj-independent-bar-unmeasured-size",
            "rect": [12, 10, 0, 0],
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-bar-unmeasured")
            assert analyzed["ok"] is True
            assert analyzed["result"]["capabilities"] == {"move": True, "resize": False}

            committed = _commit(
                sock,
                auth,
                analyzed,
                x=12,
                y=10,
                w=80,
                h=18,
                request_id="co-bar-unmeasured",
            )
            assert committed["ok"] is False
            assert committed["error"]["code"] == "ANALYSIS_RESIZE_UNSUPPORTED"
            assert source.read_bytes() == baseline
    finally:
        coordinator.close()


def test_bar_resize_locked_without_authored_size(tmp_path: Path) -> None:
    root = tmp_path / "project_bar_no_size"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    bar value StaticValue(50) range 100 id "start_btn" '
        "xpos 12 ypos 10\n",
        encoding="utf-8",
    )
    project = RenpyProject(root)
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "Bar"
    observation["rect"] = [12, 10, 40, 10]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-bar-nosize",
            "object_id": "obj-independent-bar-nosize",
            "rect": [12, 10, 40, 10],
        }
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-bar-nosize")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": False}
            assert result["source_key"].get("resize_lock_reason", {}).get("code") == "BAR_SIZE_NOT_DIRECTLY_AUTHORED"
    finally:
        coordinator.close()




def test_bar_resize_locked_xysize_and_constraint_forms(tmp_path: Path) -> None:
    cases = [
        (
            '    bar value StaticValue(50) range 100 id "start_btn" '
            "xpos 12 ypos 10 xysize (40, 10)\n",
            "BAR_XYSIZE_UNSUPPORTED",
        ),
        (
            '    bar value StaticValue(50) range 100 id "start_btn" '
            "xpos 12 ypos 10 xsize 40 ysize 10 xmaximum 100\n",
            "BAR_SIZE_CONSTRAINT_UNSUPPORTED",
        ),
    ]
    for index, (line, code) in enumerate(cases):
        root = tmp_path / f"project_bar_resize_lock_{index}"
        game_dir = root / "game"
        game_dir.mkdir(parents=True)
        source = game_dir / "script.rpy"
        source.write_text("screen test_screen:\n" + line, encoding="utf-8")
        project = RenpyProject(root)
        observation = _base_observation(script_generation=12)
        observation["runtime_key"]["ancestry"][1]["type"] = "Bar"
        observation["rect"] = [12, 10, 40, 10]
        probe = _Probe(
            observe_reply={
                **json.loads(json.dumps(observation)),
                "frame_id": f"independent-frame-bar-lock-{index}",
                "object_id": f"obj-independent-bar-lock-{index}",
                "rect": [12, 10, 40, 10],
            }
        )
        case_tmp = tmp_path / f"sdk_case_{index}"
        case_tmp.mkdir()
        coordinator = EditorCoordinator(project, _make_sdk(case_tmp), attestation_timeout=2.0)
        coordinator.attach_runtime_probe(probe)
        endpoint = coordinator.start()
        try:
            with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
                auth = _auth(sock, endpoint)
                analyzed = _analyze(sock, auth, observation, request_id=f"an-bar-lock-{index}")
                assert analyzed["ok"] is True
                result = analyzed["result"]
                assert result["lock_reason"] is None
                assert result["capabilities"] == {"move": True, "resize": False}
                assert result["source_key"].get("size_mode") is None
                assert result["source_key"].get("resize_lock_reason", {}).get("code") == code
        finally:
            coordinator.close()


def _make_vbar_project(tmp_path: Path) -> tuple[RenpyProject, Path]:
    root = tmp_path / "project_vbar"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    vbar value StaticValue(50) range 100 id "start_btn" '
        "xpos 12 ypos 10 xsize 24 ysize 200\n",
        encoding="utf-8",
    )
    return RenpyProject(root), source


def test_analyze_and_commit_vbar_statement_uses_source_kind(tmp_path: Path) -> None:
    project, source = _make_vbar_project(tmp_path)
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "Bar"
    observation["runtime_key"]["node_type"] = "bar"
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-vbar",
            "object_id": "obj-independent-vbar",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-vbar")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": False}
            assert result["source_key"]["statement_kind"] == "vbar"
            assert result["original_position"] == [12, 10]

            committed = _commit(sock, auth, analyzed, x=40, y=50, request_id="co-vbar")
            assert committed["ok"] is True
            assert committed["result"]["state"] == "published"
            assert source.read_text(encoding="utf-8") == (
                "screen test_screen:\n"
                '    vbar value StaticValue(50) range 100 id "start_btn" '
                "xpos 40 ypos 50 xsize 24 ysize 200\n"
            )
    finally:
        coordinator.close()


def test_analyze_vbar_block_header_stays_locked(tmp_path: Path) -> None:
    project, source = _make_vbar_project(tmp_path)
    source.write_text(
        "screen test_screen:\n"
        '    vbar value StaticValue(50) range 100 id "start_btn" '
        "xpos 12 ypos 10 xsize 24 ysize 200:\n"
        "        null\n",
        encoding="utf-8",
    )
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "Bar"
    observation["runtime_key"]["node_type"] = "bar"
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-vbar-block",
            "object_id": "obj-independent-vbar-block",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-vbar-block")
            assert analyzed["ok"] is True
            assert analyzed["result"]["capabilities"] == {"move": False, "resize": False}
            assert analyzed["result"]["lock_reason"]["code"] == "MULTILINE_STATEMENT_REJECTED"
    finally:
        coordinator.close()


def _make_slider_project(tmp_path: Path) -> tuple[RenpyProject, Path]:
    root = tmp_path / "project_slider"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    bar value StaticValue(50) range 100 style "slider" id "start_btn" '
        "xpos 12 ypos 10 xsize 240 ysize 24\n",
        encoding="utf-8",
    )
    return RenpyProject(root), source


def test_analyze_and_commit_slider_statement_uses_source_kind(tmp_path: Path) -> None:
    project, source = _make_slider_project(tmp_path)
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "Bar"
    observation["runtime_key"]["node_type"] = "bar"
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-slider",
            "object_id": "obj-independent-slider",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-slider")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": False}
            # Adapter identity is style-based; source keyword remains "bar".
            assert result["source_key"]["statement_kind"] == "slider"
            assert result["original_position"] == [12, 10]

            committed = _commit(sock, auth, analyzed, x=40, y=50, request_id="co-slider")
            assert committed["ok"] is True
            assert committed["result"]["state"] == "published"
            assert source.read_text(encoding="utf-8") == (
                "screen test_screen:\n"
                '    bar value StaticValue(50) range 100 style "slider" id "start_btn" '
                "xpos 40 ypos 50 xsize 240 ysize 24\n"
            )
    finally:
        coordinator.close()


def test_analyze_slider_block_header_stays_locked(tmp_path: Path) -> None:
    project, source = _make_slider_project(tmp_path)
    source.write_text(
        "screen test_screen:\n"
        '    bar value StaticValue(50) range 100 style "slider" id "start_btn" '
        "xpos 12 ypos 10 xsize 240 ysize 24:\n"
        "        null\n",
        encoding="utf-8",
    )
    observation = _base_observation(script_generation=12)
    observation["runtime_key"]["ancestry"][1]["type"] = "Bar"
    observation["runtime_key"]["node_type"] = "bar"
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-slider-block",
            "object_id": "obj-independent-slider-block",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-slider-block")
            assert analyzed["ok"] is True
            assert analyzed["result"]["capabilities"] == {"move": False, "resize": False}
            assert analyzed["result"]["lock_reason"]["code"] == "MULTILINE_STATEMENT_REJECTED"
    finally:
        coordinator.close()


def test_analyze_slider_locks_computed_style_container_without_runtime_type_inference(
    tmp_path: Path,
) -> None:
    project, source = _make_slider_project(tmp_path)
    cases = (
        (
            '    bar value StaticValue(50) range 100 style "slider" id "start_btn" '
            "xpos base_x ypos 10\n",
            "XPOS_LITERAL_REQUIRED",
            "slider",
            False,
            [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["script.rpy", 1],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Bar",
                    "source_location": ["script.rpy", 2],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        ),
        (
            '    bar value StaticValue(50) range 100 style "slider" id "start_btn"\n',
            "BAR_STYLE_POSITION_UNSUPPORTED",
            "slider",
            False,
            [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["script.rpy", 1],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Bar",
                    "source_location": ["script.rpy", 2],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        ),
        (
            '    bar value StaticValue(50) range 100 style "slider" id "start_btn" '
            "xpos 12 ypos 10\n",
            "CONTAINER_POSITION_UNSUPPORTED",
            "slider",
            True,
            [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["script.rpy", 1],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "VBox",
                    "source_location": ["script.rpy", 2],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                    "layout": "vertical",
                },
                {
                    "index": 2,
                    "type": "Bar",
                    "source_location": ["script.rpy", 3],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        ),
    )
    sdk = _make_sdk(tmp_path)
    for index, (line, expected_code, expected_kind, source_key_present, ancestry) in enumerate(
        cases
    ):
        # Source keyword is always "bar"; adapter kind is style-specialized "slider".
        assert peek_statement_kind(line) == "bar"
        source.write_text("screen test_screen:\n" + line, encoding="utf-8")
        observation = _base_observation(script_generation=30 + index)
        observation["runtime_key"]["ancestry"] = ancestry
        observation["runtime_key"]["node_type"] = "bar"
        probe = _Probe(
            observe_reply={
                **json.loads(json.dumps(observation)),
                "frame_id": f"independent-frame-slider-lock-{index}",
                "object_id": f"obj-independent-slider-lock-{index}",
            }
        )
        coordinator = EditorCoordinator(project, sdk)
        coordinator.attach_runtime_probe(probe)
        endpoint = coordinator.start()
        try:
            with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
                auth = _auth(sock, endpoint)
                reply = _analyze(sock, auth, observation, request_id=f"an-slider-lock-{index}")
                assert reply["ok"] is True
                assert reply["result"]["capabilities"] == {"move": False, "resize": False}
                assert reply["result"]["lock_reason"]["code"] == expected_code
                source_key = reply["result"].get("source_key")
                if source_key_present:
                    assert source_key is not None
                    assert source_key["statement_kind"] == expected_kind
                else:
                    assert source_key is None
        finally:
            coordinator.close()


def test_analyze_bar_locks_computed_style_container_without_runtime_type_inference(
    tmp_path: Path,
) -> None:
    project, source = _make_bar_project(tmp_path)
    cases = (
        (
            '    bar value StaticValue(50) range 100 id "start_btn" xpos base_x ypos 10\n',
            "XPOS_LITERAL_REQUIRED",
            "bar",
            False,
            [{"index": 0, "type": "ScreenDisplayable", "source_location": ["script.rpy", 1],
              "screen_owner": "game", "crop_state": "none", "editor_owned": False},
             {"index": 1, "type": "Bar", "source_location": ["script.rpy", 2],
              "screen_owner": "game", "crop_state": "none", "editor_owned": False}],
        ),
        (
            '    bar value StaticValue(50) range 100 style "pos_style" id "start_btn"\n',
            "BAR_STYLE_POSITION_UNSUPPORTED",
            "bar",
            False,
            [{"index": 0, "type": "ScreenDisplayable", "source_location": ["script.rpy", 1],
              "screen_owner": "game", "crop_state": "none", "editor_owned": False},
             {"index": 1, "type": "Bar", "source_location": ["script.rpy", 2],
              "screen_owner": "game", "crop_state": "none", "editor_owned": False}],
        ),
        (
            '    bar value StaticValue(50) range 100 id "start_btn" xpos 12 ypos 10\n',
            "CONTAINER_POSITION_UNSUPPORTED",
            "bar",
            True,
            [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["script.rpy", 1],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "VBox",
                    "source_location": ["script.rpy", 2],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                    "layout": "vertical",
                },
                {
                    "index": 2,
                    "type": "Bar",
                    "source_location": ["script.rpy", 3],
                    "screen_owner": "game",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        ),
    )
    sdk = _make_sdk(tmp_path)
    for index, (line, expected_code, expected_kind, source_key_present, ancestry) in enumerate(cases):
        assert peek_statement_kind(line) == expected_kind
        source.write_text("screen test_screen:\n" + line, encoding="utf-8")
        observation = _base_observation(script_generation=20 + index)
        observation["runtime_key"]["ancestry"] = ancestry
        # Runtime node_type is always "bar" for both bar and vbar; host must not use it.
        observation["runtime_key"]["node_type"] = "bar"
        probe = _Probe(
            observe_reply={
                **json.loads(json.dumps(observation)),
                "frame_id": f"independent-frame-bar-lock-{index}",
                "object_id": f"obj-independent-bar-lock-{index}",
            }
        )
        coordinator = EditorCoordinator(project, sdk)
        coordinator.attach_runtime_probe(probe)
        endpoint = coordinator.start()
        try:
            with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
                auth = _auth(sock, endpoint)
                reply = _analyze(sock, auth, observation, request_id=f"an-bar-lock-{index}")
                assert reply["ok"] is True
                assert reply["result"]["capabilities"] == {"move": False, "resize": False}
                assert reply["result"]["lock_reason"]["code"] == expected_code
                source_key = reply["result"].get("source_key")
                if source_key_present:
                    assert source_key is not None
                    assert source_key["statement_kind"] == expected_kind
                else:
                    # Source analysis failed before source_key was recorded; the
                    # peeked keyword still proves bar/vbar were not conflated.
                    assert source_key is None
        finally:
            coordinator.close()

def _make_textbutton_block_project(tmp_path: Path) -> tuple[RenpyProject, Path]:
    root = tmp_path / "project_tb_block"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    textbutton "Play":\n'
        '        id "start_btn"\n'
        "        xpos 12\n"
        "        ypos 10\n"
        "        action NullAction()\n",
        encoding="utf-8",
    )
    return RenpyProject(root), source


def test_analyze_and_commit_textbutton_block_preserves_action_bytes(tmp_path: Path) -> None:
    project, source = _make_textbutton_block_project(tmp_path)
    observation = _base_observation(script_generation=12)
    # Runtime source_location points at the block header (line 2).
    observation["runtime_key"]["source_location"] = ["script.rpy", 2]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-tb-block",
            "object_id": "obj-independent-tb-block",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-tb-block")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": False}
            assert result["source_key"]["statement_kind"] == "textbutton"
            assert result["original_position"] == [12, 10]

            committed = _commit(sock, auth, analyzed, x=40, y=50, request_id="co-tb-block")
            assert committed["ok"] is True
            assert committed["result"]["state"] == "published"
            assert source.read_text(encoding="utf-8") == (
                "screen test_screen:\n"
                '    textbutton "Play":\n'
                '        id "start_btn"\n'
                "        xpos 40\n"
                "        ypos 50\n"
                "        action NullAction()\n"
            )
    finally:
        coordinator.close()


def test_analyze_textbutton_block_computed_position_stays_locked(tmp_path: Path) -> None:
    project, source = _make_textbutton_block_project(tmp_path)
    source.write_text(
        "screen test_screen:\n"
        '    textbutton "Play":\n'
        '        id "start_btn"\n'
        "        xpos base_x\n"
        "        ypos 10\n"
        "        action NullAction()\n",
        encoding="utf-8",
    )
    observation = _base_observation(script_generation=13)
    observation["runtime_key"]["source_location"] = ["script.rpy", 2]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-tb-block-computed",
            "object_id": "obj-independent-tb-block-computed",
        },
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-tb-block-computed")
            assert analyzed["ok"] is True
            assert analyzed["result"]["capabilities"] == {"move": False, "resize": False}
            assert analyzed["result"]["lock_reason"]["code"] == "XPOS_LITERAL_REQUIRED"
    finally:
        coordinator.close()


def test_analyze_and_commit_textbutton_pos_preserves_form(tmp_path: Path) -> None:
    root = tmp_path / "project_pos"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    textbutton "Play" id "start_btn" pos (12, 10) action NullAction()\n',
        encoding="utf-8",
    )
    project = RenpyProject(root)
    observation = _base_observation(script_generation=12)
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-pos",
            "object_id": "obj-independent-pos",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-pos")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": False}
            assert result["source_key"]["statement_kind"] == "textbutton"
            assert result["original_position"] == [12, 10]

            committed = _commit(sock, auth, analyzed, x=40, y=50, request_id="co-pos")
            assert committed["ok"] is True
            assert committed["result"]["state"] == "published"
            text = source.read_text(encoding="utf-8")
            assert text == (
                "screen test_screen:\n"
                '    textbutton "Play" id "start_btn" pos (40, 50) action NullAction()\n'
            )
            assert "xpos" not in text and "ypos" not in text
    finally:
        coordinator.close()


def test_analyze_textbutton_pos_non_literal_stays_locked(tmp_path: Path) -> None:
    root = tmp_path / "project_pos_lock"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    textbutton "Play" id "start_btn" pos (base_x, 10) action NullAction()\n',
        encoding="utf-8",
    )
    project = RenpyProject(root)
    observation = _base_observation(script_generation=13)
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-pos-lock",
            "object_id": "obj-independent-pos-lock",
        },
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-pos-lock")
            assert analyzed["ok"] is True
            assert analyzed["result"]["capabilities"] == {"move": False, "resize": False}
            assert analyzed["result"]["lock_reason"]["code"] == "POS_LITERAL_REQUIRED"
    finally:
        coordinator.close()


def test_analyze_and_commit_textbutton_align_preserves_form(tmp_path: Path) -> None:
    root = tmp_path / "project_align"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    textbutton "Play" id "start_btn" align (0.5, 0.5) action NullAction()\n',
        encoding="utf-8",
    )
    project = RenpyProject(root)
    # Ren'Py align also sets anchor: TL = 0.5 * (1280-80, 720-40) = (600, 340).
    observation = _base_observation(script_generation=12)
    observation["rect"] = [600, 340, 80, 40]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-align",
            "object_id": "obj-independent-align",
            "rect": [600, 340, 80, 40],
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-align")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": False}
            # original_position is runtime pixels for align delta formula
            assert result["original_position"] == [600, 340]
            assert result["source_key"]["position_mode"] == "align"
            assert result["source_key"]["align_authored"] == [0.5, 0.5]
            # extent = parent - widget = 1280-80; delta 24 => +24/1200 = 0.02
            assert result["source_key"]["align_widget_size"] == [80, 40]
            committed = _commit(sock, auth, analyzed, x=624, y=340, request_id="co-align")
            assert committed["ok"] is True
            text = source.read_text(encoding="utf-8")
            assert "align (0.52, 0.5)" in text
            assert "xpos" not in text and "ypos" not in text
    finally:
        coordinator.close()


def test_analyze_textbutton_align_locks_unproven_parent_geometry(tmp_path: Path) -> None:
    root = tmp_path / "project_align_parent"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    (game_dir / "script.rpy").write_text(
        "screen test_screen:\n"
        '    textbutton "Play" id "start_btn" align (0.5, 0.5) action NullAction()\n',
        encoding="utf-8",
    )
    project = RenpyProject(root)
    # Runtime TL inconsistent with full-screen 1280×720 parent for align 0.5 / 80×40.
    observation = _base_observation(script_generation=12)
    observation["rect"] = [100, 100, 80, 40]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-align-parent",
            "object_id": "obj-independent-align-parent",
            "rect": [100, 100, 80, 40],
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-align-parent")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["capabilities"] == {"move": False, "resize": False}
            assert result["lock_reason"]["code"] == "ALIGN_PARENT_UNPROVEN"
    finally:
        coordinator.close()


def test_analyze_and_commit_textbutton_offset_preserves_form(tmp_path: Path) -> None:
    root = tmp_path / "project_offset"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    textbutton "Play" id "start_btn" offset (12, 10) action NullAction()\n',
        encoding="utf-8",
    )
    project = RenpyProject(root)
    # Runtime TL equals authored offset for base placement 0,0.
    observation = _base_observation(script_generation=14)
    observation["rect"] = [12, 10, 80, 40]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-offset",
            "object_id": "obj-independent-offset",
            "rect": [12, 10, 80, 40],
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-offset")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["capabilities"] == {"move": True, "resize": False}
            assert result["original_position"] == [12, 10]
            assert result["source_key"]["position_mode"] == "offset"
            assert result["source_key"]["offset_authored"] == [12, 10]
            assert result["source_key"]["offset_runtime_baseline"] == [12, 10]
            # Move runtime TL by +20,+30 → offset becomes 32, 40.
            committed = _commit(sock, auth, analyzed, x=32, y=40, request_id="co-offset")
            assert committed["ok"] is True
            text = source.read_text(encoding="utf-8")
            assert "offset (32, 40)" in text
            assert "xpos" not in text and "ypos" not in text
    finally:
        coordinator.close()


def test_analyze_and_commit_textbutton_anchor_preserves_anchor_bytes(tmp_path: Path) -> None:
    root = tmp_path / "project_anchor"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    textbutton "Play" id "start_btn" xpos 12 ypos 10 '
        "anchor (0.5, 0.5) action NullAction()\n",
        encoding="utf-8",
    )
    project = RenpyProject(root)
    observation = _base_observation(script_generation=13)
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-anchor",
            "object_id": "obj-independent-anchor",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-anchor")
            assert analyzed["ok"] is True
            assert analyzed["result"]["lock_reason"] is None
            committed = _commit(sock, auth, analyzed, x=40, y=50, request_id="co-anchor")
            assert committed["ok"] is True
            text = source.read_text(encoding="utf-8")
            assert text == (
                "screen test_screen:\n"
                '    textbutton "Play" id "start_btn" xpos 40 ypos 50 '
                "anchor (0.5, 0.5) action NullAction()\n"
            )
    finally:
        coordinator.close()


def _style_color_observation(*, script_generation: int = 20) -> dict[str, Any]:
    observation = _base_observation(script_generation=script_generation)
    runtime_key = observation["runtime_key"]
    runtime_key["widget_id"] = "style_color_target"
    runtime_key["ancestry"][-1]["type"] = "Text"
    observation["measurement_method"] = "scene_tree_text"
    observation["style_color"] = "#e22b2b"
    observation["rect"] = [240, 220, 286, 112]
    return observation


def test_anonymous_text_can_move_by_source_location_without_an_id(tmp_path: Path) -> None:
    root = tmp_path / "project_anonymous_text"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    source.write_text(
        "screen test_screen:\n"
        '    text "The gate is silent. Choose your path." xpos 140 ypos 240\n',
        encoding="utf-8",
    )
    observation = _base_observation(script_generation=20)
    observation["runtime_key"]["widget_id"] = None
    observation["runtime_key"]["locator"] = {
        "kind": "source",
        "source_location": ["script.rpy", 2],
        "statement_kind": "text",
    }
    observation["runtime_key"]["ancestry"][-1]["type"] = "Text"
    observation["measurement_method"] = "scene_tree_text"
    observation["rect"] = [140, 240, 402, 27]
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-anonymous-text",
            "object_id": "obj-independent-anonymous-text",
        }
    )
    coordinator = EditorCoordinator(RenpyProject(root), _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-anonymous-text")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["source_key"]["widget_id"] is None
            assert result["source_key"]["statement_kind"] == "text"
            assert result["source_key"]["position_mode"] == "xy"
            assert result["capabilities"]["move"] is True
            assert result["capabilities"].get("style_color") is None
            assert result["source_key"]["style_lock_reason"]["code"] == "STYLE_COLOR_NOT_DIRECTLY_AUTHORED"

            committed = _commit(
                sock,
                auth,
                analyzed,
                x=196,
                y=284,
                request_id="co-anonymous-text",
            )
            assert committed["ok"] is True
            patched = source.read_text(encoding="utf-8")
            assert patched == (
                "screen test_screen:\n"
                '    text "The gate is silent. Choose your path." xpos 196 ypos 284\n'
            )
            assert " id " not in patched
    finally:
        coordinator.close()


def _send_editor_command(
    sock: socket.socket,
    auth: dict[str, Any],
    *,
    command: str,
    payload: dict[str, Any],
    request_id: str,
) -> dict[str, Any]:
    previous_timeout = sock.gettimeout()
    sock.settimeout(max(float(previous_timeout or 0.0), _COMMIT_SOCKET_TIMEOUT_SECONDS))
    try:
        _send_json(
            sock,
            {
                "protocol": "renforge-editor",
                "version": 1,
                "connection_id": auth["connection_id"],
                "request_id": request_id,
                "command": command,
                "payload": payload,
            },
        )
        return _recv_json(sock)
    finally:
        sock.settimeout(previous_timeout)


@pytest.mark.parametrize(
    ("baseline_color", "requested_color"),
    [
        ("#e22b2b", "#2457d6"),
        ("#e2b", "#25d"),
        ("#e22b2bff", "#2457d6ff"),
    ],
)
def test_text_style_color_commit_and_product_undo_are_transactional(
    tmp_path: Path,
    baseline_color: str,
    requested_color: str,
) -> None:
    root = tmp_path / "project_style_color"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    baseline = (
        "screen test_screen:\n"
        f'    text "STYLE" id "style_color_target" color "{baseline_color}" size 96 xpos 240 ypos 220\n'
    )
    source.write_text(baseline, encoding="utf-8")
    observation = _style_color_observation()
    observation["style_color"] = baseline_color
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-style-color",
            "object_id": "obj-independent-style-color",
        }
    )
    coordinator = EditorCoordinator(RenpyProject(root), _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-style-color")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            assert result["source_key"]["statement_kind"] == "text"
            assert result["source_key"]["style_mode"] == "literal_hex"
            assert result["source_key"]["style_color"] == baseline_color
            assert result["capabilities"] == {
                "move": True,
                "resize": False,
                "style_color": True,
                "style_color_preview": True,
                "style_color_commit": True,
                "style_color_undo": True,
                "style_color_attestation_rollback": True,
            }

            # A family mismatch must fail closed with a structured reply, never
            # escape the coordinator boundary and leave the client hanging.
            mismatched_color = "#25d" if len(baseline_color) != 4 else "#2457d6"
            mismatched = _send_editor_command(
                sock,
                auth,
                command="commit",
                payload={
                    "session_id": auth["session_id"],
                    "intents": [
                        {
                            "analysis_id": result["analysis_id"],
                            "source_key": result["source_key"],
                            "color": mismatched_color,
                        }
                    ],
                },
                request_id="style-color-family-mismatch",
            )
            assert mismatched["ok"] is False
            assert mismatched["error"]["code"] == "STYLE_COLOR_HEX_FAMILY_MISMATCH"
            assert source.read_text(encoding="utf-8") == baseline

            # The second independent observation sees the product preview.
            probe.observe_reply["style_color"] = requested_color
            probe.observe_reply["rect"] = [260, 230, 286, 112]

            committed = _send_editor_command(
                sock,
                auth,
                command="commit",
                payload={
                    "session_id": auth["session_id"],
                    "intents": [
                        {
                            "analysis_id": result["analysis_id"],
                            "source_key": result["source_key"],
                            "x": 260,
                            "y": 230,
                            "color": requested_color,
                        }
                    ],
                },
                request_id="co-style-color",
            )
            assert committed["ok"] is True
            transaction_id = committed["result"]["transaction_id"]
            assert source.read_text(encoding="utf-8") == (
                baseline.replace(baseline_color, requested_color)
                .replace("xpos 240 ypos 220", "xpos 260 ypos 230")
            )

            handshake = _send_editor_command(
                sock,
                auth,
                command="reload_handshake",
                payload={"transaction_id": transaction_id, "script_generation": 21},
                request_id="hs-style-color",
            )
            assert handshake["ok"] is True
            assert handshake["result"]["state"] == "committed"
            assert probe.attest_calls[-1]["expected_targets"][0]["style_color"] == requested_color
            assert probe.attest_calls[-1]["expected_targets"][0]["position"] == [260, 230]

            undo = _send_editor_command(
                sock,
                auth,
                command="undo_commit",
                payload={"session_id": auth["session_id"], "transaction_id": transaction_id},
                request_id="undo-style-color",
            )
            assert undo["ok"] is True
            undo_transaction_id = undo["result"]["transaction_id"]
            assert undo_transaction_id != transaction_id
            assert source.read_text(encoding="utf-8") == baseline

            undo_handshake = _send_editor_command(
                sock,
                auth,
                command="reload_handshake",
                payload={"transaction_id": undo_transaction_id, "script_generation": 22},
                request_id="hs-undo-style-color",
            )
            assert undo_handshake["ok"] is True
            assert undo_handshake["result"]["state"] == "committed"
            assert probe.attest_calls[-1]["expected_targets"][0]["style_color"] == baseline_color
            assert source.read_text(encoding="utf-8") == baseline
    finally:
        coordinator.close()


def test_text_style_color_refused_attestation_restores_original_bytes(tmp_path: Path) -> None:
    root = tmp_path / "project_style_color_refused"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    baseline = (
        "screen test_screen:\n"
        '    text "STYLE" id "style_color_target" color "#e22b2b" size 96 xpos 240 ypos 220\n'
    )
    source.write_text(baseline, encoding="utf-8")
    observation = _style_color_observation(script_generation=30)
    probe = _Probe(
        observe_reply={
            **json.loads(json.dumps(observation)),
            "frame_id": "independent-frame-style-refused",
            "object_id": "obj-independent-style-refused",
        },
        attest_reply={"ok": False, "state": "refused"},
    )
    coordinator = EditorCoordinator(RenpyProject(root), _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, observation, request_id="an-style-refused")
            assert analyzed["ok"] is True
            result = analyzed["result"]
            assert result["lock_reason"] is None
            probe.observe_reply["style_color"] = "#2457d6"
            committed = _send_editor_command(
                sock,
                auth,
                command="commit",
                payload={
                    "session_id": auth["session_id"],
                    "intents": [
                        {
                            "analysis_id": result["analysis_id"],
                            "source_key": result["source_key"],
                            "color": "#2457d6",
                        }
                    ],
                },
                request_id="co-style-refused",
            )
            assert committed["ok"] is True
            transaction_id = committed["result"]["transaction_id"]
            refused = _send_editor_command(
                sock,
                auth,
                command="reload_handshake",
                payload={"transaction_id": transaction_id, "script_generation": 31},
                request_id="hs-style-refused",
            )
            assert refused["ok"] is False
            assert refused["error"]["code"] == "ATTESTATION_FAILED"
            assert source.read_text(encoding="utf-8") == baseline
            status = _commit_status(sock, auth, transaction_id, request_id="st-style-refused")
            assert status["result"]["state"] == "rolled_back"
    finally:
        coordinator.close()


def test_zorder_structural_swap_commit_and_undo(tmp_path: Path) -> None:
    root = tmp_path / "project_zorder"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    baseline = (
        "screen zorder_test():\n"
        '    button id "zorder_target" xpos 220 ypos 220 xsize 180 ysize 100:\n'
        "        action NullAction()\n"
        '    button id "zorder_sibling" xpos 220 ypos 220 xsize 180 ysize 100:\n'
        "        action NullAction()\n"
    )
    source.write_text(baseline, encoding="utf-8")
    baseline_bytes = source.read_bytes()
    baseline_sha = hashlib.sha256(baseline_bytes).hexdigest()

    target_obs = {
        "rect": [220, 220, 180, 100],
        "script_generation": 10,
        "frame_id": "frame-target-1",
        "measurement_method": "focus_list",
        "runtime_key": {
            "displayable_name": "button",
            "screen": "zorder_test",
            "invocation_path": "zorder_test",
            "widget_id": "zorder_target",
            "source_location": ["game/script.rpy", 2],
            "instance_discriminator": {"kind": "singleton", "instance_count": 1},
            "ancestry": [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["game/script.rpy", 1],
                    "screen_owner": "zorder_test",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Button",
                    "source_location": ["game/script.rpy", 2],
                    "screen_owner": "zorder_test",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        },
    }

    probe = _Probe(
        observe_reply={
            **target_obs,
            "frame_id": "frame-target-ind",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )

    coordinator = EditorCoordinator(RenpyProject(root), _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, target_obs, request_id="an-zorder")
            assert analyzed["ok"] is True
            res = analyzed["result"]
            assert res["lock_reason"] is None
            caps = res["capabilities"]
            assert caps["zorder_raise_adjacent_sibling"] is True
            assert caps["zorder_sibling_widget_id"] == "zorder_sibling"
            assert caps["zorder_sibling_line"] == 4

            # Submit structural swap intent
            committed = _send_editor_command(
                sock,
                auth,
                command="commit",
                payload={
                    "session_id": auth["session_id"],
                    "intents": [
                        {
                            "analysis_id": res["analysis_id"],
                            "source_key": res["source_key"],
                            "operation": "raise_adjacent_sibling",
                            "sibling_widget_id": "zorder_sibling",
                            "sibling_line": 4,
                        }
                    ],
                },
                request_id="co-zorder",
            )
            assert committed["ok"] is True
            tx_id = committed["result"]["transaction_id"]

            handshake = _send_editor_command(
                sock,
                auth,
                command="reload_handshake",
                payload={"transaction_id": tx_id, "script_generation": 11},
                request_id="hs-zorder",
            )
            assert handshake["ok"] is True
            assert handshake["result"]["state"] == "committed"

            swapped_bytes = source.read_bytes()
            assert swapped_bytes != baseline_bytes
            swapped_text = swapped_bytes.decode("utf-8")
            assert swapped_text.index("zorder_sibling") < swapped_text.index("zorder_target")

            # Perform undo
            undone = _send_editor_command(
                sock,
                auth,
                command="undo_commit",
                payload={"session_id": auth["session_id"], "transaction_id": tx_id},
                request_id="un-zorder",
            )
            assert undone["ok"] is True
            undo_tx_id = undone["result"]["transaction_id"]

            undo_handshake = _send_editor_command(
                sock,
                auth,
                command="reload_handshake",
                payload={"transaction_id": undo_tx_id, "script_generation": 12},
                request_id="hs-zorder-undo",
            )
            assert undo_handshake["ok"] is True
            assert undo_handshake["result"]["state"] == "committed"

            restored_bytes = source.read_bytes()
            assert restored_bytes == baseline_bytes
            assert hashlib.sha256(restored_bytes).hexdigest() == baseline_sha
    finally:
        coordinator.close()


def test_zorder_structural_swap_rejections(tmp_path: Path) -> None:
    root = tmp_path / "project_zorder_rej"
    game_dir = root / "game"
    game_dir.mkdir(parents=True)
    source = game_dir / "script.rpy"
    baseline = (
        "screen zorder_test():\n"
        '    button id "zorder_target" xpos 220 ypos 220 xsize 180 ysize 100:\n'
        "        action NullAction()\n"
        '    button id "zorder_sibling" xpos 220 ypos 220 xsize 180 ysize 100:\n'
        "        action NullAction()\n"
    )
    source.write_text(baseline, encoding="utf-8")

    target_obs = {
        "rect": [220, 220, 180, 100],
        "script_generation": 10,
        "frame_id": "frame-target-1",
        "measurement_method": "focus_list",
        "runtime_key": {
            "displayable_name": "button",
            "screen": "zorder_test",
            "invocation_path": "zorder_test",
            "widget_id": "zorder_target",
            "source_location": ["game/script.rpy", 2],
            "instance_discriminator": {"kind": "singleton", "instance_count": 1},
            "ancestry": [
                {
                    "index": 0,
                    "type": "ScreenDisplayable",
                    "source_location": ["game/script.rpy", 1],
                    "screen_owner": "zorder_test",
                    "crop_state": "none",
                    "editor_owned": False,
                },
                {
                    "index": 1,
                    "type": "Button",
                    "source_location": ["game/script.rpy", 2],
                    "screen_owner": "zorder_test",
                    "crop_state": "none",
                    "editor_owned": False,
                },
            ],
        },
    }

    probe = _Probe(
        observe_reply={
            **target_obs,
            "frame_id": "frame-target-ind",
        },
        attest_reply={"ok": True, "state": "all_targets_attested"},
    )

    coordinator = EditorCoordinator(RenpyProject(root), _make_sdk(tmp_path), attestation_timeout=2.0)
    coordinator.attach_runtime_probe(probe)
    endpoint = coordinator.start()
    try:
        with socket.create_connection((endpoint.host, endpoint.port), timeout=2.0) as sock:
            auth = _auth(sock, endpoint)
            analyzed = _analyze(sock, auth, target_obs, request_id="an-zorder-rej")
            res = analyzed["result"]

            # 1. Combining structural swap with position fields
            comb_res = _send_editor_command(
                sock,
                auth,
                command="commit",
                payload={
                    "session_id": auth["session_id"],
                    "intents": [
                        {
                            "analysis_id": res["analysis_id"],
                            "source_key": res["source_key"],
                            "operation": "raise_adjacent_sibling",
                            "sibling_widget_id": "zorder_sibling",
                            "sibling_line": 4,
                            "x": 230,
                            "y": 230,
                        }
                    ],
                },
                request_id="co-comb-rej",
            )
            assert comb_res["ok"] is False
            assert comb_res["error"]["code"] == "STRUCTURAL_INTENT_COMBINATION_REJECTED"

            # 2. Invalid non-adjacent sibling line
            non_adj_res = _send_editor_command(
                sock,
                auth,
                command="commit",
                payload={
                    "session_id": auth["session_id"],
                    "intents": [
                        {
                            "analysis_id": res["analysis_id"],
                            "source_key": res["source_key"],
                            "operation": "raise_adjacent_sibling",
                            "sibling_widget_id": "zorder_sibling",
                            "sibling_line": 999,
                        }
                    ],
                },
                request_id="co-nonadj-rej",
            )
            assert non_adj_res["ok"] is False
            assert non_adj_res["error"]["code"] in ("BUTTON_SIBLING_ORDER_INVALID", "SOURCE_LINE_INVALID", "BUTTON_BLOCK_REQUIRED", "TARGET_NOT_BUTTON")
    finally:
        coordinator.close()


def test_expected_measurement_method_for_add_and_frame() -> None:
    assert expected_measurement_method("text") == "scene_tree_text"
    assert expected_measurement_method("add") == "scene_tree_displayable"
    assert expected_measurement_method("frame") == "scene_tree_displayable"
    assert expected_measurement_method("textbutton") == "focus_list"


def test_editor_save_receipt_reads_only_a_completed_commit() -> None:
    from renforge.tools.live import _editor_public_view, _editor_saved_paths

    raw = {
        "ok": True,
        "active": True,
        "last_commit_status": {
            "state": "published",
            "source_relative_path": "screens.rpy",
        },
    }

    assert _editor_saved_paths(raw) == ["game/screens.rpy"]
    # The public view stays pure; the save path adds the receipt only after
    # the current request has settled.
    view = _editor_public_view(raw, action="save", frame_id="frame-1")
    assert "files_touched" not in view

    # The record is always game-relative, so game/game/hud.rpy is stored
    # as game/hud.rpy and must not be mistaken for game/hud.rpy itself.
    nested_game_folder = {
        "last_commit_status": {
            "state": "committed",
            "source_relative_path": "game/hud.rpy",
        }
    }
    assert _editor_saved_paths(nested_game_folder) == ["game/game/hud.rpy"]
    assert _editor_saved_paths({"last_commit_status": {"state": "failed"}}) == []
    assert _editor_saved_paths({"last_commit_status": None}) == []


@pytest.mark.parametrize(
    "source",
    ["/abs/screens.rpy", "C:/proj/game/screens.rpy", "../outside.rpy", "game/../x.rpy"],
)
def test_editor_save_receipt_refuses_a_path_it_cannot_place(source: str) -> None:
    from renforge.tools.live import _editor_saved_paths

    raw = {"last_commit_status": {"state": "published", "source_relative_path": source}}

    assert _editor_saved_paths(raw) == []


def test_project_relative_receipt_anchors_relative_paths_to_the_project(tmp_path) -> None:
    from renforge.tools.live import _project_relative_path

    project = tmp_path / "proj"
    (project / ".renforge" / "scenes").mkdir(parents=True)
    (project / ".renforge" / "scenes" / "a.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "elsewhere.json"
    outside.write_text("{}", encoding="utf-8")

    assert _project_relative_path(project, ".renforge/scenes/a.json") == ".renforge/scenes/a.json"
    assert _project_relative_path(project, project / ".renforge" / "scenes" / "a.json") == (
        ".renforge/scenes/a.json"
    )
    assert _project_relative_path(project, outside) == outside.resolve().as_posix()


class _FakeListener:
    """A listening socket whose chosen step fails."""

    def __init__(self, fail: str, closed: list[bool]) -> None:
        self.fail = fail
        self.closed = closed

    def _step(self, name: str) -> None:
        if name == self.fail:
            raise OSError(98, f"{name} failed")

    def setsockopt(self, *_args) -> None:
        self._step("setsockopt")

    def bind(self, _address) -> None:
        self._step("bind")

    def listen(self, _backlog) -> None:
        self._step("listen")

    def settimeout(self, _timeout) -> None:
        pass

    def getsockname(self):
        self._step("getsockname")
        return ("127.0.0.1", 40000)

    def accept(self):
        raise OSError("closed")

    def close(self) -> None:
        self.closed.append(True)


class _SocketModule:
    """``socket`` as the coordinator sees it, making one fake listener.

    Patched on the coordinator module only, so no other code sees it.
    """

    def __init__(self, listener: _FakeListener) -> None:
        self._listener = listener

    def socket(self, *_args) -> _FakeListener:
        return self._listener

    def __getattr__(self, name: str):
        return getattr(socket, name)


class _ThreadingWithoutThreads:
    """``threading`` as the coordinator sees it, where no thread can start."""

    class Thread:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    def __getattr__(self, name: str):
        return getattr(threading, name)


@pytest.mark.parametrize("fail", ["setsockopt", "bind", "listen", "getsockname", "thread"])
def test_start_closes_the_listener_when_starting_it_fails(
    tmp_path: Path, monkeypatch, fail: str
) -> None:
    # A listener left set after a failed start would make every later
    # start() return that dead endpoint.
    from renforge.editor import coordinator as coordinator_mod

    project, _source = _make_project(tmp_path)
    coordinator = EditorCoordinator(project, _make_sdk(tmp_path))
    closed: list[bool] = []
    monkeypatch.setattr(coordinator_mod, "socket", _SocketModule(_FakeListener(fail, closed)))
    if fail == "thread":
        monkeypatch.setattr(coordinator_mod, "threading", _ThreadingWithoutThreads())
    with pytest.raises((OSError, RuntimeError)):
        coordinator.start()
    assert closed == [True]
    assert coordinator._listener is None
