import json
import socket
import threading
from pathlib import Path

import pytest

from renforge.bridge.client import (
    BridgeClient,
    BridgeConfig,
    BridgeError,
    BridgeProtocolError,
    poll_command,
)
from renforge.editor_runner_status import is_reload_committed
from renforge.util.frames import FRAME_TIMEOUT, FRAME_TOO_LARGE


def _start_test_server(handler):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(1)

    def run_server():
        try:
            conn, _ = sock.accept()
            with conn:
                line = conn.makefile("r", encoding="utf-8").readline()
                handler(line, conn)
        finally:
            sock.close()

    thread = threading.Thread(target=run_server, daemon=True)
    thread.start()
    return thread, port, sock


def test_bridge_client_ping_roundtrip():
    token = "unit-token"
    captured = {}

    def handler(line, conn):
        request = json.loads(line)
        captured["request"] = request
        response = {
            "ok": True,
            "command": request.get("command"),
            "payload": request.get("payload"),
        }
        conn.sendall((json.dumps(response) + "\n").encode("utf-8"))

    thread, port, sock = _start_test_server(handler)
    client = BridgeClient(BridgeConfig(port=port, token=token))
    reply = client.request("ping", {"x": 1})

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"]["token"] == token
    assert captured["request"]["command"] == "ping"
    assert captured["request"]["payload"] == {"x": 1}
    assert reply == {"ok": True, "command": "ping", "payload": {"x": 1}}


def test_bridge_client_ping_helper():
    token = "ping-token"

    def handler(line, conn):
        request = json.loads(line)
        assert request["command"] == "ping"
        assert request["token"] == token
        conn.sendall(b'{"pong": true}\n')

    thread, port, sock = _start_test_server(handler)
    assert BridgeClient(BridgeConfig(port=port, token=token)).ping() == {"pong": True}
    thread.join(timeout=1.0)
    assert sock.fileno() == -1


def test_bridge_client_game_state_forwards_optional_includes():
    token = "state-token"
    captured = {}

    def handler(line, conn):
        request = json.loads(line)
        captured["request"] = request
        conn.sendall(b'{"ok": true, "metrics": {"fps": 60.0}}\n')

    thread, port, sock = _start_test_server(handler)
    reply = BridgeClient(BridgeConfig(port=port, token=token)).get_state(
        include=("metrics",)
    )

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"] == {
        "token": token,
        "command": "get_state",
        "payload": {"include": ["metrics"]},
    }
    assert reply == {"ok": True, "metrics": {"fps": 60.0}}


def test_bridge_client_inspect_screen_helper():
    token = "screen-token"
    captured = {}

    def handler(line, conn):
        request = json.loads(line)
        captured["request"] = request
        conn.sendall(
            b'{"ok": true, "active": true, "name": "custom", "layer": "screens", "scope": {}, "arguments": {"args": [], "kwargs": {}}}\n'
        )

    thread, port, sock = _start_test_server(handler)
    reply = BridgeClient(BridgeConfig(port=port, token=token)).inspect_screen("custom")

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"] == {
        "token": token,
        "command": "inspect_screen",
        "payload": {"name": "custom"},
    }
    assert reply["active"] is True


def test_bridge_client_control_helper():
    token = "control-token"
    captured = {}

    def handler(line, conn):
        request = json.loads(line)
        captured["request"] = request
        conn.sendall(b'{"ok": true, "action": "toggle_skip", "event": "toggle_skip"}\n')

    thread, port, sock = _start_test_server(handler)
    reply = BridgeClient(BridgeConfig(port=port, token=token)).control("toggle_skip")

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"] == {
        "token": token,
        "command": "control",
        "payload": {"action": "toggle_skip"},
    }
    assert reply == {"ok": True, "action": "toggle_skip", "event": "toggle_skip"}


def test_bridge_client_save_slot_helper():
    token = "save-token"
    captured = {}

    def handler(line, conn):
        request = json.loads(line)
        captured["request"] = request
        conn.sendall(b'{"ok": true, "slot": "branch-a", "extra_info": "before menu"}\n')

    thread, port, sock = _start_test_server(handler)
    reply = BridgeClient(BridgeConfig(port=port, token=token)).save_slot(
        "branch-a", extra_info="before menu"
    )

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"] == {
        "token": token,
        "command": "save_slot",
        "payload": {"slot": "branch-a", "extra_info": "before menu"},
    }
    assert reply == {"ok": True, "slot": "branch-a", "extra_info": "before menu"}


@pytest.mark.parametrize(
    "method,args",
    [("save_slot", ("branch-a",)), ("load_slot", ("branch-a",)), ("list_slots", ())],
)
def test_bridge_client_save_helpers_normalize_bridge_errors(method, args):
    token = "save-error-token"

    def handler(_line, conn):
        conn.sendall(b'{"error": "stale bridge"}\n')

    thread, port, sock = _start_test_server(handler)
    client = BridgeClient(BridgeConfig(port=port, token=token))

    reply = getattr(client, method)(*args)

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert reply == {"ok": False, "error": "stale bridge"}


def test_bridge_client_load_slot_helper():
    token = "load-token"
    captured = {}

    def handler(line, conn):
        request = json.loads(line)
        captured["request"] = request
        conn.sendall(b'{"ok": true, "slot": "branch-a"}\n')

    thread, port, sock = _start_test_server(handler)
    reply = BridgeClient(BridgeConfig(port=port, token=token)).load_slot("branch-a")

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"] == {
        "token": token,
        "command": "load_slot",
        "payload": {"slot": "branch-a"},
    }
    assert reply == {"ok": True, "slot": "branch-a"}


def test_bridge_client_list_slots_helper():
    token = "list-token"
    captured = {}

    def handler(line, conn):
        request = json.loads(line)
        captured["request"] = request
        conn.sendall(
            b'{"ok": true, "slots": [{"name": "branch-a", "extra_info": "before menu", "mtime": 12.5}]}\n'
        )

    thread, port, sock = _start_test_server(handler)
    reply = BridgeClient(BridgeConfig(port=port, token=token)).list_slots(regexp="branch")

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"] == {
        "token": token,
        "command": "list_slots",
        "payload": {"regexp": "branch"},
    }
    assert reply == {
        "ok": True,
        "slots": [{"name": "branch-a", "extra_info": "before menu", "mtime": 12.5}],
    }


def test_bridge_client_send_input_helper():
    token = "input-token"
    captured = {}

    def handler(line, conn):
        request = json.loads(line)
        captured["request"] = request
        conn.sendall(b'{"ok": true, "mode": "text", "characters": 4, "submitted": true}\n')

    thread, port, sock = _start_test_server(handler)
    reply = BridgeClient(BridgeConfig(port=port, token=token)).send_input(
        text="Alex", submit=True
    )

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"] == {
        "token": token,
        "command": "send_input",
        "payload": {"text": "Alex", "submit": True},
    }
    assert reply == {"ok": True, "mode": "text", "characters": 4, "submitted": True}


def test_bridge_client_hover_element_helper():
    token = "hover-token"
    captured = {}

    def handler(line, conn):
        captured["request"] = json.loads(line)
        conn.sendall(b'{"ok": true, "hovered": true, "x": 10, "y": 20}\n')

    thread, port, sock = _start_test_server(handler)
    reply = BridgeClient(BridgeConfig(port=port, token=token)).hover_element(
        id="menu:button:Save", expected_frame_id="frame-1"
    )

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"] == {
        "token": token,
        "command": "hover_element",
        "payload": {
            "text": None,
            "id": "menu:button:Save",
            "exact": False,
            "expected_frame_id": "frame-1",
        },
    }
    assert reply["hovered"] is True


def test_bridge_client_get_ui_element_bounds_helper():
    token = "bounds-token"
    captured = {}

    def handler(line, conn):
        captured["request"] = json.loads(line)
        conn.sendall(
            b'{"ok": true, "focus_bounds": {"x": 1, "y": 2, "width": 3, "height": 4}, '
            b'"painted_bounds": null, "painted_bounds_available": false}\n'
        )

    thread, port, sock = _start_test_server(handler)
    reply = BridgeClient(BridgeConfig(port=port, token=token)).get_ui_element_bounds(
        id="menu:button:Load", expected_frame_id="frame-1"
    )

    thread.join(timeout=1.0)
    assert sock.fileno() == -1
    assert captured["request"] == {
        "token": token,
        "command": "get_ui_element_bounds",
        "payload": {
            "text": None,
            "id": "menu:button:Load",
            "exact": False,
            "expected_frame_id": "frame-1",
        },
    }
    assert reply["painted_bounds_available"] is False


class _StatusScript:
    def __init__(self, steps: list) -> None:
        self.steps = list(steps)
        self.calls = 0

    def request(self, command: str, payload: dict | None = None) -> dict:
        assert command == "editor_task0_status"
        self.calls += 1
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


def test_poll_command_retries_connection_reset_until_reload_committed():
    client = _StatusScript(
        [
            BridgeProtocolError(
                "socket read failed: [Errno 104] Connection reset by peer",
                code=FRAME_TIMEOUT,
            ),
            BridgeError("bridge connection failed: [Errno 111] Connection refused"),
            {"ok": True, "save_in_progress": True, "status_code": "saving"},
            {
                "ok": True,
                "save_in_progress": False,
                "status_code": "reload_committed",
            },
        ]
    )

    status = poll_command(
        client,
        "editor_task0_status",
        is_reload_committed,
        timeout=2.0,
        pause=0.0,
    )

    assert status["status_code"] == "reload_committed"
    assert client.calls == 4
    assert client.steps == []


def test_poll_command_does_not_retry_oversized_frames():
    client = _StatusScript(
        [BridgeProtocolError("frame exceeds limit", code=FRAME_TOO_LARGE)]
    )

    with pytest.raises(BridgeProtocolError, match="frame exceeds limit"):
        poll_command(
            client,
            "editor_task0_status",
            lambda _status: True,
            timeout=1.0,
            pause=0.0,
        )

    assert client.calls == 1


def test_poll_command_reraises_when_the_bridge_never_returns(monkeypatch: pytest.MonkeyPatch):
    # Drive the deadline with a virtual clock. A real sleep(0.01) is shorter
    # than 10ms on windows-latest, so a fixed script of errors runs out and
    # the next pop raises IndexError before the timeout can fire.
    clock = {"now": 0.0}

    def monotonic() -> float:
        return clock["now"]

    def sleep(seconds: float) -> None:
        clock["now"] += seconds

    monkeypatch.setattr("renforge.bridge.client.time.monotonic", monotonic)
    monkeypatch.setattr("renforge.bridge.client.time.sleep", sleep)

    reset = BridgeProtocolError(
        "socket read failed: [Errno 104] Connection reset by peer",
        code=FRAME_TIMEOUT,
    )

    class _AlwaysReset:
        def __init__(self) -> None:
            self.calls = 0

        def request(self, command: str, payload: dict | None = None) -> dict:
            assert command == "editor_task0_status"
            self.calls += 1
            raise reset

    client = _AlwaysReset()
    with pytest.raises(BridgeProtocolError, match="Connection reset by peer"):
        poll_command(
            client,
            "editor_task0_status",
            is_reload_committed,
            timeout=0.05,
            pause=0.01,
        )

    # 0.00, 0.01, 0.02, 0.03, 0.04, then the read at 0.05 is past the deadline.
    assert client.calls == 6


def test_bridge_client_invalid_json_response():
    token = "bad-json-token"

    def handler(line, conn):
        conn.sendall(b"not-json\n")

    thread, port, sock = _start_test_server(handler)
    client = BridgeClient(BridgeConfig(port=port, token=token))

    with pytest.raises(BridgeProtocolError):
        client.ping()

    thread.join(timeout=1.0)
    assert sock.fileno() == -1



def _control_project(tmp_path: Path, name: str = "project") -> Path:
    root = (tmp_path / name).resolve()
    (root / "game").mkdir(parents=True)
    return root


def _session_id(seed: str = "11") -> str:
    return (seed * 32)[:32]


def _token(seed: str = "aa") -> str:
    return (seed * 64)[:64]


def _write_ready_bridge_info(
    project_root: Path,
    *,
    session_id: str | None = None,
    token: str | None = None,
    port: int = 40123,
    **overrides: object,
) -> dict:
    from renforge.bridge.control import ensure_control_dir
    from renforge.util.files import atomic_write_private_json

    ensure_control_dir(project_root)
    payload = {
        "schema_version": 1,
        "protocol_version": 1,
        "state": "ready",
        "session_id": session_id or _session_id(),
        "project_root": str(project_root.resolve()),
        "host": "127.0.0.1",
        "port": port,
        "token": token or _token(),
    }
    payload.update(overrides)
    path = project_root / ".renforge" / "control" / "bridge.json"
    atomic_write_private_json(path, payload, max_bytes=16 * 1024)
    return payload


def test_bridge_info_starting_round_trip(tmp_path: Path) -> None:
    from renforge.bridge.control import BridgeInfo, read_bridge_info, write_starting_bridge_info

    root = _control_project(tmp_path)
    session_id = _session_id("ab")
    token = _token("cd")

    written = write_starting_bridge_info(root, session_id=session_id, token=token)
    assert isinstance(written, BridgeInfo)
    assert written.state == "starting"
    assert written.port == 0
    assert written.session_id == session_id
    assert written.token == token
    assert written.project_root == str(root.resolve())
    assert written.host == "127.0.0.1"
    assert written.schema_version == 1
    assert written.protocol_version == 1
    assert "token" not in repr(written)
    assert token not in repr(written)

    loaded = read_bridge_info(root, require_ready=False, expected_session_id=session_id)
    assert loaded == written


def test_bridge_info_ready_round_trip(tmp_path: Path) -> None:
    from renforge.bridge.control import read_bridge_info

    root = _control_project(tmp_path)
    payload = _write_ready_bridge_info(root, session_id=_session_id("ef"), token=_token("12"), port=45555)

    loaded = read_bridge_info(root, require_ready=True, expected_session_id=payload["session_id"])
    assert loaded.state == "ready"
    assert loaded.port == 45555
    assert loaded.session_id == payload["session_id"]
    assert loaded.token == payload["token"]
    assert loaded.project_root == str(root.resolve())
    assert payload["token"] not in repr(loaded)


def test_bridge_info_rejects_require_ready_on_starting(tmp_path: Path) -> None:
    from renforge.bridge.control import read_bridge_info, write_starting_bridge_info

    root = _control_project(tmp_path)
    write_starting_bridge_info(root, session_id=_session_id(), token=_token())

    with pytest.raises(BridgeProtocolError, match="^the game is still starting") as excinfo:
        read_bridge_info(root, require_ready=True)
    assert "token" not in str(excinfo.value)
    assert excinfo.value.code == "GAME_STARTING"


def test_bridge_info_rejects_expected_session_mismatch(tmp_path: Path) -> None:
    from renforge.bridge.control import read_bridge_info

    root = _control_project(tmp_path)
    _write_ready_bridge_info(root, session_id=_session_id("aa"))

    with pytest.raises(BridgeProtocolError, match="^bridge metadata failed validation$"):
        read_bridge_info(root, expected_session_id=_session_id("bb"))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.pop("token"),
        lambda p: p.update({"extra": "nope"}),
        lambda p: p.update({"schema_version": 2}),
        lambda p: p.update({"protocol_version": 0}),
        lambda p: p.update({"state": "running"}),
        lambda p: p.update({"session_id": "not-hex"}),
        lambda p: p.update({"token": "short"}),
        lambda p: p.update({"host": "0.0.0.0"}),
        lambda p: p.update({"port": 0}),
        lambda p: p.update({"port": 70000}),
        lambda p: p.update({"port": True}),
        lambda p: p.update({"project_root": "/tmp/other-project"}),
    ],
)
def test_bridge_info_rejects_invalid_ready_payload(tmp_path: Path, mutate) -> None:
    from renforge.bridge.control import ensure_control_dir, read_bridge_info
    from renforge.util.files import atomic_write_private_json

    root = _control_project(tmp_path)
    ensure_control_dir(root)
    payload = {
        "schema_version": 1,
        "protocol_version": 1,
        "state": "ready",
        "session_id": _session_id(),
        "project_root": str(root.resolve()),
        "host": "127.0.0.1",
        "port": 12345,
        "token": _token(),
    }
    mutate(payload)
    path = root / ".renforge" / "control" / "bridge.json"
    atomic_write_private_json(path, payload, max_bytes=16 * 1024)

    with pytest.raises(BridgeProtocolError, match="^bridge metadata failed validation$") as excinfo:
        read_bridge_info(root, require_ready=True)
    assert str(excinfo.value) == "bridge metadata failed validation"


def test_bridge_info_rejects_symlink_metadata_file(tmp_path: Path) -> None:
    from renforge.bridge.control import ensure_control_dir, read_bridge_info

    root = _control_project(tmp_path)
    control = ensure_control_dir(root)
    victim = tmp_path / "victim.json"
    victim.write_text('{"token":"leak-me"}', encoding="utf-8")
    target = control / "bridge.json"
    target.symlink_to(victim)

    with pytest.raises(BridgeProtocolError, match="^bridge metadata failed validation$") as excinfo:
        read_bridge_info(root, require_ready=False)
    assert "leak-me" not in str(excinfo.value)
    assert victim.read_text(encoding="utf-8") == '{"token":"leak-me"}'


def test_ensure_control_dir_rejects_symlink_control_path(tmp_path: Path) -> None:
    from renforge.bridge.control import ensure_control_dir
    from renforge.launch_env import LaunchError

    root = _control_project(tmp_path)
    renforge = root / ".renforge"
    renforge.mkdir()
    real = tmp_path / "elsewhere"
    real.mkdir()
    (renforge / "control").symlink_to(real)

    with pytest.raises(LaunchError) as excinfo:
        ensure_control_dir(root)
    assert excinfo.value.code == "BRIDGE_CONTROL_DIRECTORY_UNSAFE"
    assert excinfo.value.phase == "preparing_control_directory"


def test_write_starting_bridge_info_rejects_bad_identity(tmp_path: Path) -> None:
    from renforge.bridge.control import write_starting_bridge_info

    root = _control_project(tmp_path)
    with pytest.raises(BridgeProtocolError, match="^bridge metadata failed validation$"):
        write_starting_bridge_info(root, session_id="bad", token=_token())
    with pytest.raises(BridgeProtocolError, match="^bridge metadata failed validation$"):
        write_starting_bridge_info(root, session_id=_session_id(), token="bad")


def test_from_project_builds_client_from_ready_bridge_info(tmp_path: Path) -> None:
    root = _control_project(tmp_path)
    token = _token("f0")
    payload = _write_ready_bridge_info(
        root,
        session_id=_session_id("c0"),
        token=token,
        port=45678,
    )

    client = BridgeClient.from_project(root, timeout=2.5)

    assert client._config.host == "127.0.0.1"
    assert client._config.port == payload["port"]
    assert client._config.token == token
    assert client._config.timeout == 2.5


def test_from_project_rejects_starting_bridge_info(tmp_path: Path) -> None:
    from renforge.bridge.control import write_starting_bridge_info

    root = _control_project(tmp_path)
    write_starting_bridge_info(root, session_id=_session_id(), token=_token())

    with pytest.raises(BridgeProtocolError, match="^the game is still starting") as excinfo:
        BridgeClient.from_project(root)
    assert "token" not in str(excinfo.value)
    assert excinfo.value.code == "GAME_STARTING"


def test_from_project_ignores_legacy_bridge_json(tmp_path: Path) -> None:
    from renforge.bridge.control import ensure_control_dir

    root = _control_project(tmp_path)
    ensure_control_dir(root)
    legacy = root / ".renforge" / "bridge.json"
    legacy.write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 9999,
                "token": "legacy-token-must-not-be-used",
                "pid": 12345,
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(BridgeProtocolError, match="^no game is running for this project") as excinfo:
        BridgeClient.from_project(root)
    assert "legacy-token" not in str(excinfo.value)
    assert "12345" not in str(excinfo.value)
    assert json.loads(legacy.read_text(encoding="utf-8"))["token"] == "legacy-token-must-not-be-used"


def test_from_project_rejects_invalid_ready_payload_without_credentials(tmp_path: Path) -> None:
    root = _control_project(tmp_path)
    secret = _token("99")
    _write_ready_bridge_info(root, token=secret, host="0.0.0.0")

    with pytest.raises(BridgeProtocolError, match="^bridge metadata failed validation$") as excinfo:
        BridgeClient.from_project(root)
    message = str(excinfo.value)
    assert message == "bridge metadata failed validation"
    assert secret not in message


def test_from_project_rejects_non_int_version_types(tmp_path: Path) -> None:
    root = _control_project(tmp_path)
    for bad_version in [True, 1.0, "1", None]:
        _write_ready_bridge_info(root, schema_version=bad_version)
        with pytest.raises(BridgeProtocolError, match="^bridge metadata failed validation$"):
            BridgeClient.from_project(root)

        _write_ready_bridge_info(root, protocol_version=bad_version)
        with pytest.raises(BridgeProtocolError, match="^bridge metadata failed validation$"):
            BridgeClient.from_project(root)


def test_from_project_without_a_launch_says_to_launch(tmp_path: Path) -> None:
    """A project never launched (no control directory) or stopped (no bridge.json)."""
    from renforge.bridge.client import BridgeNotRunningError
    from renforge.bridge.control import ensure_control_dir

    root = _control_project(tmp_path)
    with pytest.raises(BridgeNotRunningError, match="renforge_launch") as excinfo:
        BridgeClient.from_project(root)
    assert excinfo.value.code == "NO_RUNNING_GAME"

    ensure_control_dir(root)
    with pytest.raises(BridgeNotRunningError) as excinfo:
        BridgeClient.from_project(root)
    assert excinfo.value.code == "NO_RUNNING_GAME"


def test_bridge_client_dismiss_if_sends_the_pause_opt_in_only_when_asked():
    token = "dismiss-token"
    requests = []

    def serve(**kwargs):
        def handler(line, conn):
            requests.append(json.loads(line))
            conn.sendall(b'{"ok": true, "interaction": 7}\n')

        thread, port, _sock = _start_test_server(handler)
        reply = BridgeClient(BridgeConfig(port=port, token=token)).dismiss_if(interaction=7, **kwargs)
        thread.join(timeout=1.0)
        return reply

    assert serve(allow_pause=True) == {"ok": True, "interaction": 7}
    assert serve()["ok"] is True
    assert requests[0]["payload"] == {"interaction": 7, "allow_pause": True}
    assert requests[1]["payload"] == {"interaction": 7}


def test_bridge_client_sends_an_act_payload_as_given_with_acts_reply_contract():
    token = "act-token"
    requests = []
    replies = iter([b'{"ok": true, "operation": "click"}\n', b'{"error": "lost"}\n'])

    def send(payload):
        def handler(line, conn):
            requests.append(json.loads(line))
            conn.sendall(next(replies))

        thread, port, _sock = _start_test_server(handler)
        reply = BridgeClient(BridgeConfig(port=port, token=token)).send_act(payload)
        thread.join(timeout=1.0)
        return reply

    payload = {"interaction": 4, "id": "say/go", "observation_id": "o1", "text": "Jun", "submit": False}
    assert send(payload) == {"ok": True, "operation": "click"}
    assert requests[0]["command"] == "act" and requests[0]["payload"] == payload
    # An error without ok:false leaves the outcome unknown, as act reports it.
    assert send({"interaction": 4, "key": "a"}) == {
        "error": "lost", "ok": False, "action_outcome": "unknown", "retry_safe": False}


def test_bridge_client_act_keeps_submit_for_a_string_input():
    """A string ``input_value`` may become text on the bridge, so ``submit=False`` goes with it."""
    requests = []

    def handler(line, conn):
        requests.append(json.loads(line))
        conn.sendall(b'{"ok": true, "operation": "text"}\n')

    thread, port, _sock = _start_test_server(handler)
    BridgeClient(BridgeConfig(port=port, token="act-token")).act(
        control_id="form/name", observation_id="o1", input_value="Jun", submit=False)
    thread.join(timeout=1.0)
    assert requests[0]["payload"] == {"observation_id": "o1", "id": "form/name", "input": "Jun", "submit": False}


@pytest.mark.parametrize("hash_guard", [{"expected_screenshot": "ab" * 32}, {"expected_screenshot_hash": "ab" * 32}])
def test_click_at_refuses_a_frame_descriptor_combined_with_a_hash_guard(monkeypatch, hash_guard):
    """The descriptor also sets the coordinate space; dropping it for the hash would misplace the click."""
    client = BridgeClient(BridgeConfig(port=1, token="t" * 64))
    sent = []
    monkeypatch.setattr(client, "request", lambda command, payload: sent.append(payload) or {"ok": True})
    descriptor = {"frame_id": "f", "width": 50, "height": 25, "original_width": 100, "original_height": 50,
                  "logical_width": 1000, "logical_height": 500, "session_id": "s"}

    reply = client.click_at(10, 10, coordinate_space="screenshot", expected_frame_id=descriptor, **hash_guard)
    assert reply["ok"] is False and "cannot be combined" in reply["error"]
    # A descriptor missing original_width is still one.
    partial = {key: value for key, value in descriptor.items() if key != "original_width"}
    reply = client.click_at(10, 10, coordinate_space="screenshot", expected_frame_id=partial, **hash_guard)
    assert reply["ok"] is False and "cannot be combined" in reply["error"]
    assert sent == []
    # A hash alone still works, and the request carries it.
    assert client.click_at(10, 10, **hash_guard) == {"ok": True}
    assert len(sent) == 1 and sent[0]["expected_screenshot"] == "ab" * 32


def _scripted_client(monkeypatch, capabilities):
    """A client whose bridge answers ping with ``capabilities`` (None: a pre-upgrade bridge)."""
    client = BridgeClient(BridgeConfig(port=1, token="t" * 64))
    sent = []

    def request(command, payload=None, **_kwargs):
        sent.append((command, payload))
        if command == "ping":
            reply = {"ok": True, "pong": True}
            if capabilities is not None:
                reply["capabilities"] = capabilities
            return reply
        return {"ok": True}

    monkeypatch.setattr(client, "request", request)
    return client, sent


@pytest.mark.parametrize("guard", [{"observation_id": "o"}, {"session_id": "s"}, {"interaction": 3}])
def test_a_guarded_selection_is_refused_by_a_bridge_that_cannot_check_it(monkeypatch, guard):
    """A pre-upgrade bridge ignores the guards and would select whatever holds the index."""
    client, sent = _scripted_client(monkeypatch, None)
    reply = client.select_choice(text="Go", index=1, **guard)
    assert reply["ok"] is False and reply["error"] == "GUARD_UNSUPPORTED"
    assert [command for command, _payload in sent] == ["ping"]
    # An unguarded selection still works there, with no capability check.
    assert client.select_choice(text="Go") == {"ok": True}
    assert [command for command, _payload in sent] == ["ping", "select_choice"]


def test_a_guarded_selection_goes_to_a_bridge_that_checks_it(monkeypatch):
    client, sent = _scripted_client(monkeypatch, ["select_choice_guards", "click_at_frame_descriptor"])
    assert client.select_choice(text="Go", index=1, observation_id="o") == {"ok": True}
    assert sent[-1] == ("select_choice", {"text": "Go", "index": 1, "observation_id": "o"})


def test_a_frame_descriptor_click_is_refused_by_a_bridge_that_cannot_check_it(monkeypatch):
    """A pre-upgrade bridge takes the descriptor for a hash guard and maps pixels from the full capture."""
    descriptor = {"frame_id": "f", "width": 50, "height": 25, "original_width": 100, "original_height": 50,
                  "logical_width": 1000, "logical_height": 500, "session_id": "s"}
    client, sent = _scripted_client(monkeypatch, None)
    reply = client.click_at(10, 10, coordinate_space="screenshot", expected_frame_id=descriptor)
    assert reply["ok"] is False and reply["error"] == "GUARD_UNSUPPORTED"
    assert [command for command, _payload in sent] == ["ping"]
    # A hash guard keeps working there.
    assert client.click_at(10, 10, expected_frame_id="ab" * 32) == {"ok": True}
    client, sent = _scripted_client(monkeypatch, ["select_choice_guards", "click_at_frame_descriptor"])
    assert client.click_at(10, 10, coordinate_space="screenshot", expected_frame_id=descriptor) == {"ok": True}
    assert sent[-1][0] == "click_at"


def test_progression_options_never_replace_the_operation_id(monkeypatch):
    """progression("stop", "A", id="B") must stop A, not B."""
    client = BridgeClient(BridgeConfig(port=1, token="t" * 64))
    sent = []
    monkeypatch.setattr(client, "request",
                        lambda command, payload, **_kwargs: sent.append((command, payload)) or {"ok": True})
    client.progression("stop", "A", id="B", reason="host_deadline")
    assert sent == [("progression", {"action": "stop", "id": "A", "reason": "host_deadline"})]


def test_a_frame_descriptor_in_expected_screenshot_needs_the_same_capability(monkeypatch):
    """The bridge takes a descriptor from either field, so either one is checked before sending."""
    partial = {"frame_id": "f", "width": 50, "height": 25, "original_height": 50,
               "logical_width": 1000, "logical_height": 500, "session_id": "s"}
    client, sent = _scripted_client(monkeypatch, None)
    reply = client.click_at(10, 10, coordinate_space="screenshot", expected_screenshot=partial)
    assert reply["ok"] is False and reply["error"] == "GUARD_UNSUPPORTED"
    assert [command for command, _payload in sent] == ["ping"]
    # A hash-only guard object still goes to an older bridge.
    assert client.click_at(10, 10, expected_screenshot={"sha256": "ab" * 32}) == {"ok": True}
    assert client.click_at(10, 10, expected_screenshot={"frame_id": "ab" * 32}) == {"ok": True}
    assert [command for command, _payload in sent] == ["ping", "click_at", "click_at"]
