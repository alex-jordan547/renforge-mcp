"""Live Ren'Py SDK integration tests.

Opt-in: these download/use a real Ren'Py SDK and invoke it. Enable with::

    RENFORGE_SDK_TESTS=1 pytest \
        tests/test_integration_sdk.py \
        tests/test_integration_sdk_live_demo_acceptance.py

Optionally pin the version with ``RENFORGE_SDK_VERSION`` (default: the
``DEFAULT_RENPY_VERSION`` RenForge ships with).
Each test runs against a temp copy of the demo so the committed one is never
polluted with compiled ``.rpyc``/cache artifacts.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("RENFORGE_SDK_TESTS"),
    reason="set RENFORGE_SDK_TESTS=1 to run live Ren'Py SDK integration tests",
)

_DEMO = Path(__file__).resolve().parents[1] / "examples" / "demo_game"


@pytest.fixture(scope="module")
def sdk():
    from renforge.sdk import DEFAULT_RENPY_VERSION, get_or_install_sdk

    return get_or_install_sdk(os.environ.get("RENFORGE_SDK_VERSION", DEFAULT_RENPY_VERSION))


@pytest.fixture
def demo_copy(tmp_path: Path) -> Path:
    from renforge.editor_live_common import DEMO_COPY_IGNORE

    destination = tmp_path / "demo"
    # Never inherit Ren'Py bytecode/cache from a previous local run: stale
    # compiled scripts can make ``--warp`` skip a fixture label entirely.
    shutil.copytree(_DEMO, destination, ignore=DEMO_COPY_IGNORE)
    return destination


def _add_hover_fixtures(demo_copy: Path) -> None:
    """Add an ImageButton screen and offset idle/hover sprites for SDK E2E."""
    image_module = pytest.importorskip("PIL.Image", reason="Pillow not installed")

    images_dir = demo_copy / "game" / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    idle = image_module.new("RGBA", (100, 100), (0, 0, 0, 0))
    hover = image_module.new("RGBA", (100, 100), (0, 0, 0, 0))
    for x in range(12, 36):
        for y in range(12, 36):
            idle.putpixel((x, y), (220, 40, 40, 255))
    for x in range(40, 64):
        for y in range(34, 58):
            hover.putpixel((x, y), (220, 40, 40, 255))
    idle.save(images_dir / "renforge_sdk_idle.png")
    hover.save(images_dir / "renforge_sdk_hover.png")

    fixture = demo_copy / "game" / "renforge_sdk_fixtures.rpy"
    existing = fixture.read_text(encoding="utf-8") if fixture.exists() else ""
    if "renforge_sdk_imagebutton_fixture" not in existing:
        fixture.write_text(
            existing
            + '''

default renforge_sdk_button_clicks = 0

screen renforge_sdk_imagebutton_fixture():
    modal True
    zorder 200
    key "dismiss" action NullAction()
    frame:
        xalign 0.5
        yalign 0.5
        background None
        imagebutton:
            idle "renforge_sdk_idle"
            hover "renforge_sdk_hover"
            action SetVariable("renforge_sdk_button_clicks", renforge_sdk_button_clicks + 1)
''',
            encoding="utf-8",
        )


def _save_capture(project_root: Path, name: str, png: bytes) -> Path:
    import hashlib
    import os
    import tempfile

    capture_dir = project_root / ".renforge" / "captures"
    capture_dir.mkdir(parents=True, exist_ok=True)
    target = (capture_dir / f"{name}.png").resolve()
    target.relative_to(capture_dir.resolve())
    with tempfile.NamedTemporaryFile(dir=capture_dir, suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(png)
    try:
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    assert hashlib.sha256(png).hexdigest()
    return target


def _add_sdk_fixtures(demo_copy: Path) -> dict[str, str]:
    """Add opt-in-only runtime fixtures without changing the public demo.

    The ``renforge_sdk_custom`` screen is driven directly through the bridge
    (``renpy.show_screen``) rather than a ``--warp`` target: warping to a
    standalone label is non-deterministic — Ren'Py intermittently ignores the
    warp and starts at ``start`` instead — so only the input fixture, which
    needs a real ``renpy.input`` interaction that cannot be faked, is reached
    by warp.
    """
    fixture = demo_copy / "game" / "renforge_sdk_fixtures.rpy"
    fixture.write_text(
        '''default renforge_sdk_input_value = ""

screen renforge_sdk_custom(title, amount):
    modal True
    key "dismiss" action NullAction()
    default status = "ready"
    add Solid("#123456", xsize=120, ysize=80) xpos 30 ypos 40
    text title
    text str(amount)
    text status
    textbutton "Click" action NullAction()

label renforge_sdk_input_fixture:
    $ renforge_sdk_input_value = renpy.input("SDK name?", default="")
    pause
    return
''',
        encoding="utf-8",
    )
    return {
        "input": "renforge_sdk_input_fixture",
        "screen": "renforge_sdk_custom",
    }


def test_lint_demo_is_clean(sdk, demo_copy: Path) -> None:
    from renforge.project import RenpyProject
    from renforge.util.subprocess import run_command

    project = RenpyProject(demo_copy)
    result = run_command(project.lint_command(sdk), timeout=180)

    assert "lint report" in result.stdout.lower(), result.stdout + result.stderr


def test_native_dump_returns_authoritative_labels(sdk, demo_copy: Path) -> None:
    from renforge.dump import normalize_definitions, run_native_dump
    from renforge.project import RenpyProject

    raw = run_native_dump(sdk, RenpyProject(demo_copy), timeout=180)
    labels = {d["name"] for d in normalize_definitions(raw) if d["kind"] == "label"}

    assert labels == {
        "main_menu",
        "start",
        "village_gate",
        "stay_home",
        "crossroads",
        "forest_path",
        "hidden_shrine",
        "cave_mouth",
        "cave_depths",
        "ridge_path",
        "wisp_advice",
        "summit",
        "ending_light",
        "ending_ash",
        "ending_home",
        "credits",
    }


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_bridge_ping_state_and_screenshot(sdk, demo_copy: Path) -> None:
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        assert session.client.ping().get("pong") is True

        session.client.set_var("renforge_seen", "by-test")
        assert session.client.get_var("renforge_seen") == "by-test"

        state = session.client.get_state()
        assert "variables" in state and "current_label" in state

        png = session.client.screenshot()
        assert png.startswith(b"\x89PNG") and len(png) > 1000

        # Driving: the game starts at label "start" showing its first line;
        # advancing should let us capture dialogue via pushed events.
        says = []
        for _ in range(6):
            for event in session.client.poll_events().get("events", []):
                if event["type"] == "say":
                    says.append(event["what"])
            session.client.advance()
            time.sleep(1.0)
        assert any(
            s == "The village of Emberfall sleeps under a bruised dawn sky."
            for s in says
        ), says


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_reload_script_keeps_bridge_responsive(sdk, demo_copy: Path) -> None:
    """reload_script restores renpy.config from backup, wiping the bridge's
    registered callbacks; the re-run init block must re-register them on the
    surviving listener so the bridge answers again after the reload."""
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        assert session.client.ping().get("pong") is True

        reply = session.client.control("reload_script")
        assert reply.get("ok") is True, reply

        # Requests issued while the engine reloads may time out; the bridge
        # must come back on its own once init blocks have re-run.
        deadline = time.time() + 60.0
        last_error = None
        while time.time() < deadline:
            try:
                if session.client.ping().get("pong") is True:
                    break
            except Exception as exc:
                last_error = exc
            time.sleep(0.5)
        else:
            pytest.fail("bridge never answered after reload_script: %r" % (last_error,))

        # Not just alive: requests drain through the re-registered callbacks.
        state = session.client.get_state()
        assert "current_label" in state and "variables" in state
        png = session.client.screenshot()
        assert png.startswith(b"\x89PNG")


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_screen_introspection_reports_default_say_screen(sdk, demo_copy: Path) -> None:
    """Exercise inspect_screen against Ren'Py's real ScreenDisplayable."""
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        inspected = None
        for _ in range(20):
            inspected = session.client.inspect_screen("say")
            if inspected.get("active"):
                break
            time.sleep(0.25)

        assert inspected is not None
        assert inspected["ok"] is True, inspected
        assert inspected["active"] is True, inspected
        assert inspected["name"] == "say", inspected
        assert inspected["layer"] == "screens", inspected
        assert isinstance(inspected["scope"], dict), inspected
        assert isinstance(inspected["arguments"], dict), inspected
        # Ren'Py's built-in say screen is shown with its resolved parameters as
        # keyword arguments, so the live ScreenDisplayable retains them in both
        # its scope and its ``_kwargs``. Their values (``who`` is None for
        # narration, ``what`` may be empty on the first frame) are transient, so
        # assert on presence, not content.
        assert "what" in inspected["scope"], inspected
        assert "who" in inspected["scope"], inspected
        assert inspected["arguments"]["args"] == [], inspected
        assert set(inspected["arguments"]["kwargs"]) == {"who", "what"}, inspected


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_menu_selection_takes_the_branch(sdk, demo_copy: Path) -> None:
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        # Advance until the menu's choices appear on screen.
        focus_elements = []
        for _ in range(6):
            focus_elements = [
                control
                for control in session.client.list_ui_elements()
                if control.get("screen") == "village_gate_choices"
            ]
            if len(focus_elements) >= 2:
                break
            session.client.advance()
            time.sleep(1.0)

        assert any(
            control.get("id") == "demo_lantern_take"
            for control in focus_elements
        ), focus_elements
        assert any(
            control.get("id") == "demo_lantern_decline"
            for control in focus_elements
        ), focus_elements
        for control in focus_elements:
            bounds = control.get("bounds") or {}
            assert (
                isinstance(bounds.get("x"), int)
                and isinstance(bounds.get("y"), int)
                and isinstance(bounds.get("width"), int)
                and isinstance(bounds.get("height"), int)
                and bounds["width"] > 0
                and bounds["height"] > 0
            ), control
            assert control.get("screen") == "village_gate_choices", control

        selected = session.client.select_choice(text="Take the lantern and go.")
        assert selected["ok"] is True, selected
        assert selected["text"] == "Take the lantern and go."
        assert isinstance(selected["x"], int) and isinstance(selected["y"], int)
        assert selected.get("ended_interaction") is True
        time.sleep(1.5)

        assert session.client.get_var("lantern") is True
        assert session.client.get_var("courage") == 1
        assert session.client.eval_expr("renpy.test.testmouse.mouse_pos") is None
        # The branch dialogue is still displayed inside ``village_gate``;
        # the jump to ``crossroads`` follows after that line is dismissed.
        assert session.client.get_state()["current_label"] == "village_gate"

@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_menu_selection_continues_to_next_menu(sdk, demo_copy: Path) -> None:
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90, editor=True) as session:
        client = session.client
        for _ in range(40):
            launcher = client.inspect_screen("_renforge_editor_launcher")
            if launcher.get("active") is True:
                break
            time.sleep(0.25)
        assert launcher.get("active") is True, launcher
        assert client.click_element(text="RF", exact=True, screen="_renforge_editor_launcher").get("ok") is True
        for _ in range(40):
            overlay = client.inspect_screen("_renforge_editor_overlay")
            if overlay.get("active") is True:
                break
            time.sleep(0.05)
        assert overlay.get("active") is True, overlay
        assert client.request("editor_task0_key", {"key": "escape", "repeat": 1}).get("ok") is True
        for _ in range(6):
            focus_elements = [
                control
                for control in client.list_ui_elements()
                if control.get("screen") == "village_gate_choices"
            ]
            if focus_elements:
                break
            client.advance()
            time.sleep(0.5)
        selected = client.select_choice(text="Take the lantern and go.")
        assert selected["ok"] is True, selected

        choices = []
        for _ in range(8):
            choices = [choice for choice in client.list_choices() if choice.get("screen") == "choice"]
            if choices:
                break
            client.advance()
            time.sleep(0.5)

        assert any(choice["text"] == "Cut through the deep woods." for choice in choices), choices
        assert any(choice["text"] == "Climb along the ridge." for choice in choices), choices
        selected = client.select_choice(text="Climb along the ridge.")
        assert selected["ok"] is True, selected

        choices = []
        for _ in range(8):
            choices = [choice for choice in client.list_choices() if choice.get("screen") == "choice"]
            if choices:
                break
            client.advance()
            time.sleep(0.5)

        assert any(choice["text"] == "Shield the lantern from the wind." for choice in choices), choices
        assert any(choice["text"] == "Grip the rocks with both hands." for choice in choices), choices


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_demo_control_supports_editor_save(sdk, demo_copy: Path) -> None:
    from renforge.bridge.client import poll_command
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.editor_runner_status import is_reload_committed
    from renforge.project import RenpyProject

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90, editor=True) as session:
        client = session.client
        for _ in range(40):
            launcher = client.inspect_screen("_renforge_editor_launcher")
            if launcher.get("active") is True:
                break
            time.sleep(0.1)
        assert launcher.get("active") is True, launcher
        assert client.click_element(text="RF", exact=True, screen="_renforge_editor_launcher").get("ok") is True
        for _ in range(40):
            overlay = client.inspect_screen("_renforge_editor_overlay")
            if overlay.get("active") is True:
                break
            time.sleep(0.05)
        assert overlay.get("active") is True, overlay

        for _ in range(8):
            controls = [
                control
                for control in client.list_ui_elements()
                if control.get("screen") == "village_gate_choices"
            ]
            if controls:
                break
            client.advance()
            time.sleep(0.4)
        button = next(control for control in controls if control.get("id") == "demo_lantern_take")
        client.request("editor_task0_start", {"screen": "village_gate_choices"})
        bounds = button["bounds"]
        selected = client.request(
            "editor_task0_select",
            {"x": int(bounds["x"]) + 5, "y": int(bounds["y"]) + 5},
        )
        assert selected["ok"] is True, selected

        status = {}
        for _ in range(120):
            status = client.request("editor_task0_status")
            if status.get("current_analysis_id") or status.get("selected_lock_reason") not in (None, "ANALYZING"):
                break
            time.sleep(0.1)
        assert status.get("selected_lock_reason") is None, status
        assert status.get("current_analysis_id"), status

        nudged = client.request("editor_task0_key", {"key": "right", "repeat": 1})
        assert nudged.get("ok") is True, nudged
        for _ in range(40):
            status = client.request("editor_task0_status")
            if status.get("save_enabled") is True:
                break
            time.sleep(0.1)
        assert status.get("save_enabled") is True, status

        saved = client.click_element(id="rf_save", screen="_renforge_editor_overlay")
        assert saved.get("ok") is True, saved
        # Save calls renpy.reload_script(), which blocks the main thread and
        # resets this one-shot connection. Keep reading status until the
        # surviving listener reports the commit.
        status = poll_command(
            client,
            "editor_task0_status",
            is_reload_committed,
            timeout=150.0,
            pause=0.25,
        )
        assert status.get("status_code") == "reload_committed", status

@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_send_input_traverses_real_renpy_input(sdk, demo_copy: Path) -> None:
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.navigation import resolve_warp_target
    from renforge.project import RenpyProject

    labels = _add_sdk_fixtures(demo_copy)
    warp = resolve_warp_target(str(demo_copy), labels["input"])
    assert warp["ok"] is True, warp

    # Ren'Py's --warp intermittently ignores a bare ``label`` node and starts at
    # ``start`` instead; warping to the first executable statement inside the
    # label — the ``$ renpy.input(...)`` line, immediately after it — resumes
    # execution there deterministically.
    file_part, _, line_part = warp["target"].rpartition(":")
    warp_target = "%s:%d" % (file_part, int(line_part) + 1)

    with launch_with_bridge(
        sdk,
        RenpyProject(demo_copy),
        warp=warp_target,
        startup_timeout=90,
    ) as session:
        client = session.client
        for _ in range(40):
            if client.eval_expr("renpy.get_screen('input') is not None"):
                break
            time.sleep(0.25)
        else:
            pytest.fail("fixture renpy.input screen never became active")

        sent = client.send_input(text="Alex", submit=True)
        assert sent == {
            "ok": True,
            "mode": "text",
            "characters": 4,
            "submitted": True,
            "replaced": True,
        }

        for _ in range(40):
            if client.get_var("renforge_sdk_input_value") == "Alex":
                break
            time.sleep(0.25)
        assert client.get_var("renforge_sdk_input_value") == "Alex"


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_screen_introspection_reports_custom_fixture(sdk, demo_copy: Path) -> None:
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    labels = _add_sdk_fixtures(demo_copy)

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        # Show the custom screen deterministically through the bridge with two
        # positional args and let its interaction restart so it renders.
        session.client.eval_expr(
            'renpy.show_screen("%s", "fixture-title", 7)' % labels["screen"]
        )
        session.client.eval_expr("renpy.restart_interaction()")

        inspected = None
        for _ in range(40):
            inspected = session.client.inspect_screen("renforge_sdk_custom")
            if inspected.get("active"):
                break
            time.sleep(0.25)

        assert inspected is not None
        assert inspected["ok"] is True, inspected
        assert inspected["active"] is True, inspected
        assert inspected["name"] == "renforge_sdk_custom", inspected
        assert inspected["layer"] == "screens", inspected
        assert inspected["scope"]["title"] == "fixture-title", inspected
        assert inspected["scope"]["amount"] == 7, inspected
        assert inspected["scope"]["status"] == "ready", inspected
        assert inspected["arguments"] == {
            "args": ["fixture-title", 7],
            "kwargs": {},
        }, inspected


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_named_save_state_round_trip(sdk, demo_copy: Path) -> None:
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        client = session.client
        focus_elements = []
        for _ in range(8):
            focus_elements = [
                control
                for control in client.list_ui_elements()
                if control.get("screen") == "village_gate_choices"
            ]
            if focus_elements:
                break
            client.advance()
            time.sleep(0.5)
        assert any(control.get("id") == "demo_lantern_take" for control in focus_elements), focus_elements
        selected = client.select_choice(text="Take the lantern and go.")
        assert selected["ok"] is True, selected
        time.sleep(1.0)
        assert client.get_var("courage") == 1

        saved = client.save_slot("branch-a", extra_info="before menu")
        assert saved["ok"] is True
        assert saved["slot"] == "branch-a"
        assert saved["extra_info"] == "before menu"
        # The bridge also reports the Ren'Py savedir as a write receipt.
        assert isinstance(saved.get("savedir"), str) and saved["savedir"]

        listed = client.list_slots(regexp="branch")
        assert listed["ok"] is True
        branch = next(slot for slot in listed["slots"] if slot["name"] == "branch-a")
        assert branch["extra_info"] == "before menu"
        assert isinstance(branch["mtime"], (int, float))

        client.set_var("courage", 99)
        loaded = client.load_slot("branch-a")
        assert loaded == {
            "ok": True,
            "slot": "branch-a",
            "restored_label": "village_gate",
        }

        for _ in range(20):
            try:
                if client.get_var("courage") == 1:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        assert client.get_var("courage") == 1

        missing = client.load_slot("missing-slot")
        assert missing == {
            "ok": False,
            "error": "save slot not found: missing-slot",
        }


@pytest.fixture
def autopilot_menu_copy(demo_copy: Path) -> Path:
    """A real-engine fixture containing only supported Ren'Py menu semantics."""
    (demo_copy / "game" / "script.rpy").write_text(
        """
label main_menu:
    return

screen autopilot_choice(items):
    vbox:
        for item in items:
            if item.action:
                textbutton item.caption action item.action

label start:
    "Choose a path."
    menu (screen="autopilot_choice"):
        "Take the ridge.":
            jump ridge
        "Stay home.":
            jump home

label ridge:
    "The ridge is clear."
    menu (screen="autopilot_choice"):
        "Continue.":
            jump ridge_end

label home:
    "Home is warm."
    menu (screen="autopilot_choice"):
        "Continue.":
            jump home_end

label ridge_end:
    "Ridge ending."
    return

label home_end:
    "Home ending."
    return
""".lstrip(),
        encoding="utf-8",
    )
    return demo_copy


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="autopilot needs a display (set DISPLAY, or run under xvfb)")
def test_autopilot_covers_supported_menu_items(sdk, autopilot_menu_copy: Path) -> None:
    from renforge.autopilot import autopilot
    from renforge.project import RenpyProject

    report = autopilot(
        sdk,
        RenpyProject(autopilot_menu_copy),
        max_runs=4,
        max_steps=20,
        settle=0.5,
    )

    assert report["ok"] is True
    assert report["coverage"] == 1.0
    assert report["labels_unreached"] == []
    assert report["crashes"] == []
    assert report["choices_explored"] >= 4


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_displayable_bounds_and_repositioning(sdk, demo_copy: Path) -> None:
    """Exercise the pixel-perfect tools against a real engine.

    Unit tests use a fake ``renpy``; this proves the real
    ``renpy.get_image_bounds`` and ``renpy.show(at_list=[Transform])`` behave as
    the bridge assumes, and that the image overlays/diff run on real frames.
    """
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.image_ops import annotate_png, diff_images
    from renforge.project import RenpyProject

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        client = session.client

        # Advance until the "wisp" sprite is actually on screen.
        for _ in range(8):
            if "wisp" in client.get_state().get("showing_tags", []):
                break
            client.advance()
            time.sleep(1.0)
        assert "wisp" in client.get_state()["showing_tags"], "wisp sprite never shown"

        # 1) get_displayable_bounds returns a real logical rectangle.
        measured = client.get_displayable_bounds("wisp")
        assert measured["ok"] is True, measured
        assert measured["coordinate_space"] == "logical"
        start = measured["bounds"]
        assert start["width"] > 0 and start["height"] > 0, measured

        # 2) overlay + diff run on genuine PNG frames of the same size.
        before_png = client.screenshot()
        overlaid = annotate_png(before_png, grid=100, rulers=True, crosshair=(start["x"], start["y"]))
        assert overlaid.startswith(b"\x89PNG") and len(overlaid) > 1000

        # 3) position_element moves the sprite; bounds and the frame both change.
        target_x = start["x"] + 200
        moved = client.position_element("wisp", xpos=target_x, xanchor=0.0, ypos=start["y"], yanchor=0.0)
        assert moved["ok"] is True, moved
        assert moved["bounds"]["x"] != start["x"], (start, moved["bounds"])
        assert abs(moved["bounds"]["x"] - target_x) <= 2, moved

        # 4) the reposition is measurable frame-to-frame.
        after_png = client.screenshot()
        diff = diff_images(before_png, after_png, threshold=16)
        assert diff["changed"] is True, diff
        assert diff["bounds"] is not None, diff


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_imagebutton_hover_bounds_and_capture(sdk, demo_copy: Path) -> None:
    """Exercise hover, painted bounds, and named captures on a real Ren'Py runtime.

    Scope note (important): this SDK subprocess is driven by the bridge drain loop,
    not a player-facing ``interact()`` loop. We can therefore prove:

    - ``hover_element`` resolves the control and moves synthetic input without firing
      the ImageButton action (no click).
    - ``get_ui_element_bounds`` reaches ``renpy.render_to_surface`` and returns
      alpha-painted bounds smaller than the focus rectangle.
    - bridge screenshots can be persisted under ``.renforge/captures/``.

    The idle→hover repaint and painted-bounds translation on real frames are covered
    by :func:`test_live_imagebutton_idle_hover_pipeline`.
    """
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools import live

    _add_hover_fixtures(demo_copy)

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        client = session.client
        client.eval_expr('renpy.show_screen("renforge_sdk_imagebutton_fixture")')
        client.eval_expr("renpy.restart_interaction()")

        ui_info = None
        for _ in range(40):
            ui_info = client.list_ui_elements_info()
            if ui_info.get("elements"):
                break
            time.sleep(0.25)
        assert ui_info is not None and ui_info.get("elements"), ui_info

        button = ui_info["elements"][0]
        clicks_before = client.get_var("renforge_sdk_button_clicks")

        bounds = client.get_ui_element_bounds(id=button["id"])
        assert bounds["ok"] is True, bounds
        assert bounds["painted_bounds_available"] is True, bounds
        assert bounds["painted_bounds_source"] == "completed-render-alpha"
        assert bounds["state"] == "idle"
        focus = bounds["focus_bounds"]
        painted = bounds["painted_bounds"]
        assert painted["width"] <= focus["width"]
        assert painted["height"] <= focus["height"]

        capture_path = _save_capture(demo_copy, "sdk-idle", client.screenshot())
        assert capture_path.is_file()
        assert capture_path.parent == demo_copy / ".renforge" / "captures"

        hovered = client.hover_element(id=button["id"])
        assert hovered["ok"] is True, hovered
        assert hovered.get("hovered") is True, hovered
        assert hovered["method"] in {"renpy", "renpy-test", "pygame"}
        assert client.eval_expr("renpy.test.testmouse.mouse_pos") is None
        assert client.get_var("renforge_sdk_button_clicks") == clicks_before

        errors = live.get_errors(str(demo_copy))
        assert errors.get("ok") is True, errors
        assert not errors.get("events"), errors


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_imagebutton_click_paths_release_testmouse(sdk, demo_copy: Path) -> None:
    """Exercise click_element and click_at against a real Ren'Py ImageButton."""
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    _add_hover_fixtures(demo_copy)

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        client = session.client
        client.eval_expr('renpy.show_screen("renforge_sdk_imagebutton_fixture")')
        client.eval_expr("renpy.restart_interaction()")

        elements = []
        for _ in range(40):
            elements = client.list_ui_elements()
            if elements:
                break
            time.sleep(0.25)
        assert elements, elements

        button = elements[0]
        center = button["center"]
        before = client.get_var("renforge_sdk_button_clicks")

        clicked = client.click_element(id=button["id"])
        assert clicked["ok"] is True, clicked
        for _ in range(40):
            if client.get_var("renforge_sdk_button_clicks") == before + 1:
                break
            time.sleep(0.1)
        assert client.get_var("renforge_sdk_button_clicks") == before + 1, clicked
        assert client.eval_expr("renpy.test.testmouse.mouse_pos") is None

        clicked_at = client.click_at(center["x"], center["y"])
        assert clicked_at["ok"] is True, clicked_at
        for _ in range(40):
            if client.get_var("renforge_sdk_button_clicks") == before + 2:
                break
            time.sleep(0.1)
        assert client.get_var("renforge_sdk_button_clicks") == before + 2
        assert client.eval_expr("renpy.test.testmouse.mouse_pos") is None


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_imagebutton_idle_hover_pipeline(sdk, demo_copy: Path) -> None:
    """Run the MCP idle→hover workflow on a real Ren'Py ImageButton.

    Mirrors the agent recipe documented in ``docs/MCP.md``:

    1. list UI + read ``painted_bounds`` while idle
    2. persist an idle capture
    3. ``hover_element`` without clicking
    4. read ``painted_bounds`` again (hover state) and derive the logical shift
    5. persist a hover capture and diff the frames
    6. run ``estimate_translation`` on the fixture art (file-based MCP tool path)

    Ren'Py scales screenshots (logical UI vs physical PNG), so the overlap
    estimator can be ambiguous on live captures even when the bridge reports an
    exact shift through ``painted_bounds``. Agents should prefer the bounds delta
    for UI alignment and reserve ``estimate_translation`` for named PNG captures.
    """
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.image_ops import diff_images, estimate_translation
    from renforge.project import RenpyProject
    from renforge.tools import live

    _add_hover_fixtures(demo_copy)
    images_dir = demo_copy / "game" / "images"

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        client = session.client
        client.eval_expr('renpy.show_screen("renforge_sdk_imagebutton_fixture")')
        client.eval_expr("renpy.restart_interaction()")

        ui_info = None
        for _ in range(40):
            ui_info = client.list_ui_elements_info()
            if ui_info.get("elements"):
                break
            time.sleep(0.25)
        assert ui_info is not None and ui_info.get("elements"), ui_info

        button = ui_info["elements"][0]
        clicks_before = client.get_var("renforge_sdk_button_clicks")

        bounds_idle = client.get_ui_element_bounds(id=button["id"])
        assert bounds_idle["ok"] is True, bounds_idle
        assert bounds_idle["state"] == "idle"

        idle_path = _save_capture(demo_copy, "pipeline-idle", client.screenshot())

        hovered = client.hover_element(id=button["id"])
        assert hovered["ok"] is True, hovered
        assert client.get_var("renforge_sdk_button_clicks") == clicks_before

        bounds_hover = client.get_ui_element_bounds(id=button["id"])
        assert bounds_hover["ok"] is True, bounds_hover
        assert bounds_hover["state"] == "hover"

        painted_idle = bounds_idle["painted_bounds"]
        painted_hover = bounds_hover["painted_bounds"]
        assert painted_idle is not None and painted_hover is not None
        assert (painted_hover["x"] - painted_idle["x"], painted_hover["y"] - painted_idle["y"]) == (28, 22)

        hover_path = _save_capture(demo_copy, "pipeline-hover", client.screenshot())
        diff = diff_images(idle_path, hover_path, threshold=16)
        assert diff["changed"] is True, diff
        assert diff.get("changed_pixels", 0) > 100

        estimate = estimate_translation(
            images_dir / "renforge_sdk_idle.png",
            images_dir / "renforge_sdk_hover.png",
            region=(8, 8, 60, 54),
            threshold=16,
            max_shift=32,
        )
        assert estimate["ok"] is True, estimate
        assert estimate.get("available") is True, estimate
        assert (estimate["dx"], estimate["dy"]) == (28, 22)

        errors = live.get_errors(str(demo_copy))
        assert errors.get("ok") is True, errors
        assert not errors.get("events"), errors


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_scene_tree_perceives_layers_text_and_measures(sdk, demo_copy: Path) -> None:
    """Prove full-scene perception on a real engine: non-focusable layer images
    and dialogue text get real logical bounds, and measure/wireframe run on them.
    """
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools import live

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        client = session.client
        what = ""
        for _ in range(8):
            what = client.eval_expr(
                "str((getattr(renpy.get_screen('say'), 'scope', None) or {}).get('what') or '')"
            )
            if what:
                break
            client.advance()
            time.sleep(1.0)
        assert what, "no dialogue text appeared"

        scene = client.scene_tree(include=["style"])
        assert scene["ok"] is True, scene
        assert scene["window"]["width"] > 0
        assert scene["coordinate_space"] == "logical"
        assert "omitted" in scene
        nodes = scene["nodes"]

        # A non-focusable layer image (e.g. bg) with a real rendered rectangle.
        images = [n for n in nodes if n["type"] == "image" and n["bounds_available"]]
        assert images, "no image node with bounds perceived"

        # Dialogue text is NOT a focusable control, yet it is perceived with
        # bounds and its declared style colour.
        texts = [n for n in nodes if n["type"] == "text" and n.get("text")]
        assert texts, "no text node perceived"
        say_text = next((n for n in texts if n.get("screen") == "say"), texts[0])
        assert say_text["bounds"]["width"] > 0
        assert say_text.get("style", {}).get("color")

        # measure: quick-menu buttons live on one row, so their top edges align.
        buttons = [n["id"] for n in nodes if n["type"] == "button"]
        if len(buttons) >= 2:
            aligned = live.measure(str(demo_copy), action="align", targets=buttons[:2], tolerance=2)
            assert aligned["ok"] is True
            assert aligned["result"]["top"] == 0

        # wireframe format renders an ASCII map with a legend.
        wire = live.scene_tree(str(demo_copy), format="wireframe")
        assert "wireframe" in wire and "Legend" in wire["wireframe"]

        errors = live.get_errors(str(demo_copy))
        assert errors.get("ok") is True, errors

@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_coordinate_click_supports_render_hover_custom_displayable(sdk, tmp_path: Path) -> None:
    """A game displayable that decides hover in render gets a click only after a hovered frame."""
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    project = tmp_path / "render_hover_input"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text('''
init python:
    import pygame_sdl2
    class RenderHoverTarget(renpy.Displayable):
        def __init__(self):
            super(RenderHoverTarget, self).__init__()
            self.pointer = (-1, -1)
            self.hover = False
        def render(self, width, height, st, at):
            result = renpy.render(Solid("#4488ff", xsize=120, ysize=80), width, height, st, at)
            self.hover = result.is_pixel_opaque(*self.pointer)
            return result
        def event(self, ev, x, y, st):
            self.pointer = (x, y)
            renpy.redraw(self, 0)
            if ev.type == pygame_sdl2.MOUSEBUTTONUP and ev.button == 1 and self.hover:
                renpy.store.rf_clicked = True
                return True
screen target():
    add RenderHoverTarget() xpos 240 ypos 180
default rf_clicked = False
label main_menu:
    jump start
label start:
    call screen target
    "Clicked."
    return
''', encoding="utf-8")
    with launch_with_bridge(sdk, RenpyProject(project), startup_timeout=90, editor=False) as session:
        # get_state does not list screens; ask for the target screen itself.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            inspected = session.client.inspect_screen("target")
            if inspected.get("active") is True:
                break
            time.sleep(0.1)
        else:
            pytest.fail("the target screen never showed: %r" % (inspected,))
        reply = session.client.click_at(270, 200)
        assert reply["ok"], reply
        assert session.client.get_var("rf_clicked") is True
        assert session.client.eval_expr('__import__("renpy").test.testmouse.mouse_pos') is None


def _clipped_menu_project(tmp_path: Path) -> Path:
    """A menu on a custom choice layer whose scaled viewport clips its entries."""
    project = tmp_path / "menu_geometry"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text('''
define config.layers = ["master", "transient", "screens", "overlay", "branch_layer"]
define config.choice_layer = "branch_layer"
default rf_selected = 0
default rf_picked = None
screen branch_picker(items):
    viewport id "scroller":
        xpos 100 ypos 80 xsize 600 ysize 100
        draggable True mousewheel True
        at Transform(zoom=0.5)
        vbox:
            for item in items:
                textbutton item.caption action [SetVariable("rf_picked", item.caption), item.action] ysize 90
label main_menu:
    jump start
label start:
    menu (screen="branch_picker"):
        "Choose an entry."
        "Repeat":
            $ rf_selected = 1
        "Repeat":
            $ rf_selected = 2
        "Last":
            $ rf_selected = 3
    "Selected."
    return
''', encoding="utf-8")
    return project


def _add_modal_hide_fixture(demo_copy: Path) -> None:
    """Add a full-screen button and a modal image button that hides its own screen."""
    _add_hover_fixtures(demo_copy)
    fixture = demo_copy / "game" / "renforge_sdk_fixtures.rpy"
    existing = fixture.read_text(encoding="utf-8")
    if "renforge_sdk_modal_hide" in existing:
        return
    fixture.write_text(
        existing
        + """
default renforge_sdk_under_clicks = 0

screen renforge_sdk_underlay():
    button:
        xpos 0
        ypos 0
        xsize 1920
        ysize 1080
        action SetVariable("renforge_sdk_under_clicks", renforge_sdk_under_clicks + 1)
        text "Under"

screen renforge_sdk_modal_hide():
    modal True
    zorder 300
    imagebutton:
        xalign 0.5
        yalign 0.5
        idle "renforge_sdk_idle"
        hover "renforge_sdk_hover"
        action Hide()
""",
        encoding="utf-8",
    )


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_modal_hide_is_clickable_and_dismisses_its_screen(sdk, demo_copy: Path) -> None:
    """observe marks the control under a modal screen covered; click_element runs Hide() in its screen."""
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools import live

    _add_modal_hide_fixture(demo_copy)

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90, editor=False) as session:
        client = session.client
        client.eval_expr('renpy.show_screen("renforge_sdk_underlay")')
        client.eval_expr('renpy.show_screen("renforge_sdk_modal_hide")')
        client.eval_expr("renpy.restart_interaction()")

        snapshot = None
        for _ in range(40):
            snapshot = live.observe(str(demo_copy), screenshot=False)
            if snapshot.get("stable") is True and any(
                    control.get("screen") == "renforge_sdk_modal_hide" for control in snapshot.get("controls", [])):
                break
            time.sleep(0.25)
        assert snapshot is not None and snapshot.get("stable") is True, snapshot
        hide = [control for control in snapshot["controls"] if control.get("screen") == "renforge_sdk_modal_hide"]
        assert hide, snapshot["controls"]
        assert hide[0]["covered"] is False and hide[0]["clickable"] is True, hide[0]
        assert snapshot["forward"] == "choose", snapshot
        under = [control for control in snapshot["controls"]
                 if control.get("screen") == "renforge_sdk_underlay" and control.get("text") == "Under"]
        assert len(under) == 1, snapshot["controls"]
        assert under[0]["covered"] is True, under[0]
        reply = live.click_element(str(demo_copy), id=hide[0]["id"])
        assert reply.get("ok") is True, reply
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not client.eval_expr(
                'renpy.get_screen("renforge_sdk_modal_hide") is None'):
            time.sleep(0.1)
        assert client.eval_expr('renpy.get_screen("renforge_sdk_modal_hide") is None') is True
        assert client.get_var("renforge_sdk_under_clicks") == 0


def _observe_until(project: Path, predicate, *, timeout: float = 15.0) -> dict:
    """Observe (advancing past lines) until ``predicate(snapshot)`` holds; return that snapshot."""
    from renforge.tools import live

    deadline = time.monotonic() + timeout
    snapshot: dict = {}
    while time.monotonic() < deadline:
        # The deadline bounds the bridge request too; a reply after it is not used.
        snapshot = live.observe(str(project), screenshot=False, deadline=deadline)
        if time.monotonic() >= deadline:
            break
        if snapshot.get("stable") is True and predicate(snapshot):
            return snapshot
        if snapshot.get("stable") is True and snapshot.get("forward") == "dismiss":
            live.advance(str(project))
        time.sleep(0.2)
    raise AssertionError("observe never matched: %r" % snapshot)


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display")
@pytest.mark.parametrize("terminal", ["return", "$ renpy.full_restart()"])
def test_live_ending_detection_distinguishes_script_end_from_menu_restart(sdk, tmp_path, terminal):
    """A root script return is an ending; a restart to the main menu is not; a new run clears it."""
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools import live

    project = tmp_path / "ending_detection"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text('''
screen main_menu():
    textbutton "Begin" action Start("chapter")
screen say(who, what):
    text what id "what"
label main_menu:
    call screen main_menu
    return
label start:
    jump chapter
label chapter:
    call helper
    "Final line."
    %s
label helper:
    "A called scene."
    return
''' % terminal, encoding="utf-8")

    def begin(snapshot):
        return next((control for control in snapshot.get("controls", []) if control.get("text") == "Begin"), None)

    with launch_with_bridge(sdk, RenpyProject(project), startup_timeout=90, editor=False):
        menu = _observe_until(project, begin)
        assert menu["lifecycle"]["phase"] == "main_menu", menu
        assert menu["lifecycle"].get("ending") is None
        for run in range(2):
            clicked = live.click_element(str(project), id=begin(menu)["id"])
            assert clicked["ok"] is True, clicked
            # The story plays (the called scene, then the final line) before it ends.
            _observe_until(project, lambda s: (s.get("dialogue") or {}).get("what") == "Final line.")
            if terminal == "return":
                ended = _observe_until(project, lambda s: s["lifecycle"]["phase"] == "ended")
                ending = ended["lifecycle"]["ending"]
                assert ending["reason"] == "script_return", ended
                assert ending["statement"]["file"].endswith("script.rpy")
                assert ending["statement"]["line"] == 14
                # The evidence stays until a new run starts.
                assert live.observe(str(project), screenshot=False)["lifecycle"]["ending"] == ending
                menu = ended
            else:
                menu = _observe_until(project, lambda s: begin(s) is not None)
                assert menu["lifecycle"]["phase"] == "main_menu", menu
                assert menu["lifecycle"].get("ending") is None, menu


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_custom_layer_scaled_scrolling_menu(sdk, tmp_path: Path) -> None:
    """Entries a scaled viewport clips are listed everywhere, and the choice tools run their action."""
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.interaction import classify
    from renforge.project import RenpyProject

    project = _clipped_menu_project(tmp_path)
    with launch_with_bridge(sdk, RenpyProject(project), startup_timeout=90, editor=False) as session:
        deadline = time.monotonic() + 15
        snapshot, choices = None, []
        while time.monotonic() < deadline:
            snapshot = classify(session.client.observe(screenshot=False))
            choices = session.client.list_menu_choices()
            if snapshot["stable"] and len(choices) == 3:
                break
            time.sleep(0.1)
        # The 50-pixel viewport shows the first entry and the top of the second;
        # "Last" is clipped out of view and has no focus rectangle.
        assert [choice["text"] for choice in choices] == ["Repeat", "Repeat", "Last"]
        assert snapshot["forward"] == "choose", snapshot
        menu = [item for item in snapshot["controls"]
                if item["screen"] == "branch_picker" and item["role"] == "button" and item["semantic"]]
        assert len(menu) == 3, snapshot
        assert all(item["enabled"] and item["clickable"] for item in menu)
        assert {item["id"] for item in menu} == {
            "branch_picker/item/0", "branch_picker/item/1", "branch_picker/item/2"}
        # Clipped entries have no focus rectangle but still name their source line.
        assert all(item["source"] and item["source"].startswith("game/") for item in menu), menu
        viewport = next(item for item in snapshot["controls"] if item["role"] == "viewport")
        assert viewport["bounds"] == {"x": 100, "y": 80, "width": 300, "height": 50}, viewport
        listed = session.client.list_ui_elements()
        # list_ui_elements keeps its own ids; control_id links each to observe.
        assert {item["control_id"] for item in listed} == {item["id"] for item in snapshot["controls"]}
        # A caption two entries share needs its index; a stale observation is refused.
        assert session.client.select_choice(text="Repeat")["ok"] is False
        refused = session.client.select_choice(index=choices[-1]["index"], interaction=snapshot["interaction"],
                                               observation_id="stale")
        assert refused["ok"] is False and refused["error"] == "stale", refused
        reply = session.client.request("hover_element", {"id": "branch_picker/item/2"})
        assert reply["ok"] is False and reply["error"] == "UI element has no pointer target", reply
        assert session.client.get_var("rf_selected") == 0
        selected = session.client.select_choice(
            index=choices[-1]["index"], interaction=snapshot["interaction"],
            session_id=snapshot["session_id"], observation_id=snapshot["observation_id"])
        assert selected["ok"] and selected["via"] == "action", selected
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and session.client.get_var("rf_selected") != 3:
            time.sleep(0.1)
        assert session.client.get_var("rf_selected") == 3
        # The button's other action ran too, as a click on it would run it.
        assert session.client.get_var("rf_picked") == "Last"


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="autopilot needs a display (set DISPLAY, or run under xvfb)")
def test_autopilot_finishes_past_a_menu_with_clipped_entries(sdk, tmp_path: Path) -> None:
    """Autopilot reaches a clipped entry and tells two entries with one caption apart by index."""
    from renforge.autopilot import autopilot
    from renforge.project import RenpyProject

    report = autopilot(sdk, RenpyProject(_clipped_menu_project(tmp_path)), max_runs=3, max_steps=12, settle=0.5)

    assert report["ok"] is True, report
    assert report["crashes"] == []
    assert report["labels_unreached"] == []
    assert report["choices_explored"] >= 1
    # Two entries share the caption "Repeat": autopilot selects by the listed index.
    assert report["choice_errors"] == []


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_scene_tree_ids_are_unique_across_layers(sdk, demo_copy: Path) -> None:
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools import live

    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        client = session.client
        for layer, color in (("master", "#ff0000"), ("screens", "#0000ff")):
            client.eval_expr(
                'renpy.show("renforge_duplicate", what=Solid("%s", xsize=80, ysize=80), layer="%s")'
                % (color, layer)
            )
        client.eval_expr("renpy.restart_interaction()")
        time.sleep(0.5)

        scene = client.scene_tree(detail="raw")
        duplicates = [
            node for node in scene["nodes"]
            if node.get("tag") == "renforge_duplicate"
        ]
        assert {node["layer"] for node in duplicates} == {"master", "screens"}
        assert len({node["id"] for node in duplicates}) == 2

        measured = live.measure(
            str(demo_copy),
            action="gap",
            targets=[node["id"] for node in duplicates],
        )
        assert measured["ok"] is True, measured


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_scene_tree_reports_nested_nodes_custom_layers_and_limits(sdk, demo_copy: Path) -> None:
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools import live

    fixture = _add_sdk_fixtures(demo_copy)
    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90) as session:
        client = session.client
        client.eval_expr(
            'renpy.show_screen("%s", "X" * 100, 7, _layer="master")' % fixture["screen"]
        )
        client.eval_expr("renpy.restart_interaction()")
        time.sleep(0.5)

        scene = client.scene_tree(detail="raw")
        node_ids = [node["id"] for node in scene["nodes"]]
        assert len(node_ids) == len(set(node_ids))
        screen_nodes = [
            node for node in scene["nodes"]
            if node.get("screen") == fixture["screen"] and node.get("layer") == "master"
        ]
        nested_image = next(node for node in screen_nodes if node["type"] == "image")
        assert nested_image["bounds"]["x"] == 30
        assert nested_image["bounds"]["y"] == 40

        containers = client.scene_tree(types=["container"])

        text_limited = client.scene_tree(detail="raw", max_text_chars=16)
        truncated_text = [
            node["text"]
            for node in text_limited["nodes"]
            if node.get("text", "").endswith("…")
        ]
        assert truncated_text
        assert max(len(text) for text in truncated_text) == 17
        assert any((node.get("screen") or "").endswith("…") for node in text_limited["nodes"])
        for node in text_limited["nodes"]:
            for key in ("text", "screen", "action", "tag", "layer", "type"):
                if node.get(key) is not None:
                    assert len(node[key]) <= 17
            assert len(node["id"]) <= 257
        stable_id_node = next(
            node
            for node in text_limited["nodes"]
            if node["type"] == "image"
            and (node.get("bounds") or {}).get("x") == 30
            and (node.get("bounds") or {}).get("y") == 40
        )
        assert stable_id_node["id"] == nested_image["id"]
        by_stable_id = client.scene_tree(
            detail="raw",
            max_text_chars=16,
            ids=[stable_id_node["id"]],
        )
        assert [node["id"] for node in by_stable_id["nodes"]] == [stable_id_node["id"]]
        assert by_stable_id["nodes"][0]["bounds"] == stable_id_node["bounds"]
        by_full_screen = client.scene_tree(
            detail="raw",
            max_text_chars=16,
            screen=fixture["screen"],
        )
        assert any(
            node["id"] == stable_id_node["id"] and node["bounds"] == stable_id_node["bounds"]
            for node in by_full_screen["nodes"]
        )
        assert any(node["type"] == "button" for node in by_full_screen["nodes"])
        measured = live.measure(
            str(demo_copy),
            action="fit",
            targets=[stable_id_node["id"]],
            within={"x": 0, "y": 0, **scene["window"]},
        )
        assert measured["ok"] is True
        assert any(node.get("screen") == fixture["screen"] for node in containers["nodes"])

        limited = client.scene_tree(detail="raw", max_depth=0)
        assert limited["truncated"] is True
        assert limited["omitted"]["by_reason"]["max_depth"] > 0

        node_limited = client.scene_tree(detail="raw", max_nodes=1)
        assert len(node_limited["nodes"]) == 1
        assert node_limited["truncated"] is True
        assert node_limited["omitted"]["by_reason"]["max_nodes"] > 0


def _state_snapshot(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob('*') if path.is_file()}


def test_game_state_isolation_before_load_and_after_save(
    sdk, demo_copy: Path, tmp_path: Path, monkeypatch
) -> None:
    """Real state must neither leak into a session nor be changed by its writes."""
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.save_isolation import host_renpy_root

    project = RenpyProject(demo_copy)
    home = tmp_path / 'host-home'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('APPDATA', str(home / 'AppData' / 'Roaming'))
    monkeypatch.delenv('RENFORGE_ISOLATION', raising=False)
    (demo_copy / 'game' / 'script.rpy').write_text('''
default isolation_value = 0
label main_menu:
    return
label start:
    $ isolation_value = 41
    "Isolation test ready."
    while True:
        pause
''', encoding='utf-8')
    fixture = demo_copy / 'game' / 'zz_isolation_fixture.rpy'
    fixture.write_text('''
define config.save_directory = "renforge-isolation-canary"
define isolation_mp = MultiPersistent("renforge-isolation-canary")
''', encoding='utf-8')

    # Generate valid persistent, preference, multipersistent and slot canaries
    # with the same engine, rather than relying on invalid placeholder files.
    seed = tmp_path / 'seed'
    with launch_with_bridge(
        sdk, project, savedir=str(seed), home='temporary', startup_timeout=90,
    ) as session:
        client = session.client
        client.eval_expr("setattr(persistent, 'renforge_host_canary', 'HOST-STATE')")
        client.eval_expr("setattr(_preferences, 'text_cps', 13)")
        client.eval_expr("setattr(isolation_mp, 'marker', 'HOST-MULTIPERSISTENT')")
        client.eval_expr("isolation_mp.save()")
        client.eval_expr("renpy.save_persistent()")
        assert client.save_slot('host-canary', extra_info='HOST-SLOT')['ok']
    assert (seed / 'persistent').is_file()
    assert list(seed.glob('host-canary*.save'))

    host_saves = host_renpy_root() / 'renforge-isolation-canary'
    local_saves = demo_copy / 'game' / 'saves'
    extra_saves = tmp_path / 'extra-saves'
    host_mp = tmp_path / 'host-multipersistent'
    for target in (host_saves, local_saves, extra_saves):
        shutil.copytree(seed, target, dirs_exist_ok=True)
    shutil.copytree(seed / 'multipersistent', host_mp)
    assert (host_mp / 'renforge-isolation-canary').is_file()
    # Register an extra location during script loading, before persistent reads.
    # Also record those reads, so a later reset cannot hide an initial leak.
    with fixture.open('a', encoding='utf-8') as handle:
        handle.write('''
python early:
    import renpy as _isolation_test_engine
    _isolation_test_engine.config.extra_savedirs = [%r]
    _isolation_test_engine._isolation_test_reads = []
    _isolation_test_load = _isolation_test_engine.persistent.load
    def _isolation_test_record_load(filename, _original=_isolation_test_load):
        _isolation_test_engine._isolation_test_reads.append(filename)
        return _original(filename)
    _isolation_test_engine.persistent.load = _isolation_test_record_load
''' % str(extra_saves))
    # The explicit opt-out must still use ordinary engine discovery and state.
    with launch_with_bridge(
        sdk, project, savedir='existing', startup_timeout=90,
        extra_env={'RENPY_MULTIPERSISTENT': str(host_mp)},
    ) as session:
        assert session.client.eval_expr('persistent.renforge_host_canary') == 'HOST-STATE'
        assert session.client.eval_expr('_preferences.text_cps') == 13
        assert session.client.eval_expr('isolation_mp.marker') == 'HOST-MULTIPERSISTENT'
        assert session.session_root is None
    protected = (home, local_saves, extra_saves, host_mp)
    before = [_state_snapshot(root) for root in protected]

    with launch_with_bridge(
        sdk, project, savedir='temporary', startup_timeout=90,
        extra_env={'RENPY_MULTIPERSISTENT': str(host_mp)},
    ) as session:
        client = session.client
        root = session.session_root
        assert root is not None
        assert client.eval_expr("persistent.renforge_host_canary") is None
        assert client.eval_expr("_preferences.text_cps") != 13
        assert client.eval_expr("isolation_mp.marker") is None
        assert client.list_slots()['slots'] == []
        reads = client.eval_expr("__import__('renpy')._isolation_test_reads")
        assert reads
        assert all(Path(path).is_relative_to(session.temporary_savedir) for path in reads)
        locations = client.eval_expr("[item.directory for item in __import__('renpy').loadsave.location.locations]")
        assert locations == [str(session.temporary_savedir)]
        assert client.eval_expr("__import__('os').path.expanduser('~')") == str(session.temporary_home)
        # What a server deciding whether to reuse this game is told.
        info = client.session_info()
        assert info["save_locations"] == locations
        assert info["home"] == str(session.temporary_home)
        from renforge.save_isolation import path_in_session_root

        # A real isolated game must pass the reuse allowlist, or no external
        # isolated game could ever be reused.
        assert path_in_session_root(info["home"])
        assert all(path_in_session_root(item) for item in info["save_locations"])
        # Every reinitialization must retain the invariant, including reload's
        # storage reinitialization, even if the game sets extra_savedirs again.
        client.eval_expr('__import__("renpy").savelocation.init()')
        assert client.eval_expr("[item.directory for item in __import__('renpy').loadsave.location.locations]") == locations
        from renforge.save_isolation import SAVES_DIRNAME, import_host_slots

        # Resolve only the shared temp folder, as renforge_saves import does
        # (macOS /var -> /private/var); the session's own folders stay unfollowed.
        destination = root.parent.resolve() / root.name / SAVES_DIRNAME
        imported = import_host_slots(project.root, destination, slot='host-canary')
        assert imported['ok'], imported
        assert [slot['name'] for slot in client.list_slots()['slots']] == ['host-canary']
        client.eval_expr("setattr(persistent, 'renforge_host_canary', 'SESSION-STATE')")
        client.eval_expr("setattr(isolation_mp, 'marker', 'SESSION-MULTIPERSISTENT')")
        client.eval_expr('isolation_mp.save()')
        client.eval_expr('renpy.save_persistent()')
        deadline = time.monotonic() + 10
        while client.get_var('isolation_value') != 41 and time.monotonic() < deadline:
            time.sleep(0.1)
        assert client.get_var('isolation_value') == 41
        assert client.save_slot('session-canary', extra_info='SESSION-SLOT')['ok']
        client.set_var('isolation_value', 42)
        assert client.load_slot('session-canary')['ok']
        deadline = time.monotonic() + 10
        while client.get_var('isolation_value') != 41 and time.monotonic() < deadline:
            time.sleep(0.1)
        assert client.get_var('isolation_value') == 41
        assert client.control('reload_script')['ok']
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if client.ping().get('pong'):
                    break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            pytest.fail('isolated bridge did not return after script reload')
        assert client.eval_expr("[item.directory for item in __import__('renpy').loadsave.location.locations]") == locations
        assert client.eval_expr('persistent.renforge_host_canary') == 'SESSION-STATE'
        reads = client.eval_expr("__import__('renpy')._isolation_test_reads")
        assert all(Path(path).is_relative_to(session.temporary_savedir) for path in reads)
        assert (session.temporary_savedir / 'persistent').is_file()
        assert list(session.temporary_savedir.glob('session-canary*.save'))
        assert (session.temporary_savedir / 'multipersistent' / 'renforge-isolation-canary').is_file()
        assert [_state_snapshot(path) for path in protected] == before
    assert not root.exists()
    assert [_state_snapshot(path) for path in protected] == before


def test_isolated_language_launch_leaves_host_preferences_untouched(
    sdk, demo_copy: Path, tmp_path: Path, monkeypatch
) -> None:
    """``language`` persists as a preference; isolation must contain that write."""
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.save_isolation import host_renpy_root

    project = RenpyProject(demo_copy)
    home = tmp_path / 'host-home'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('APPDATA', str(home / 'AppData' / 'Roaming'))
    monkeypatch.delenv('RENFORGE_ISOLATION', raising=False)
    (demo_copy / 'game' / 'script.rpy').write_text('''
label main_menu:
    return
label start:
    "Language test ready."
    while True:
        pause
''', encoding='utf-8')
    (demo_copy / 'game' / 'zz_language_fixture.rpy').write_text('''
define config.save_directory = "renforge-language-canary"
translate french strings:
    old "Language test ready."
    new "Test de langue prete."
''', encoding='utf-8')

    # Seed the host save tree with files the engine itself wrote.
    seed = tmp_path / 'seed'
    with launch_with_bridge(
        sdk, project, savedir=str(seed), home='temporary', startup_timeout=90,
    ) as session:
        session.client.eval_expr("setattr(persistent, 'renforge_host_canary', 'HOST-STATE')")
        session.client.eval_expr('renpy.save_persistent()')
    assert (seed / 'persistent').is_file()
    host_saves = host_renpy_root() / 'renforge-language-canary'
    shutil.copytree(seed, host_saves)
    local_saves = demo_copy / 'game' / 'saves'
    shutil.copytree(seed, local_saves, dirs_exist_ok=True)

    def snapshot() -> dict[str, tuple[bytes, int]]:
        return {
            f'{root.name}/{path.relative_to(root)}': (path.read_bytes(), path.stat().st_mtime_ns)
            for root in (host_saves, local_saves)
            for path in root.rglob('*') if path.is_file()
        }

    before = snapshot()
    assert before

    with launch_with_bridge(
        sdk, project, savedir='temporary', language='french', startup_timeout=90,
    ) as session:
        client = session.client
        root = session.session_root
        assert root is not None
        assert client.get_state()['language'] == 'french'
        client.eval_expr('renpy.save_persistent()')
        assert (session.temporary_savedir / 'persistent').is_file()
    assert not root.exists()
    assert snapshot() == before


# --- one-shot commands, guard and saves on any 8.x engine ---

# Engine-independent screens, rather than a newer SDK's GUI template.
_MINIMAL_SCREENS = """
screen say(who, what):
    vbox:
        if who:
            text who id "who"
        text what id "what"

label main_menu:
    return
"""


def _installed_minor(sdk) -> tuple[int, int]:
    """The (major, minor) of the engine actually installed at ``sdk.root``, read as the resolver reads it.

    ``sdk.version`` is the version that was requested; a compatible SDK of a
    newer patch, or one from RENPY_SDK_HOME, can be installed instead.
    """
    from renforge.sdk import _sdk_internal_version

    installed = _sdk_internal_version(Path(sdk.root))
    assert installed is not None, sdk
    major, minor = installed.split(".")[:2]
    return int(major), int(minor)


def _minimal_game(root: Path, script: str) -> Path:
    """A one-file game that runs on every Ren'Py 8 engine."""
    (root / "game").mkdir(parents=True)
    (root / "game" / "script.rpy").write_text(_MINIMAL_SCREENS + script, encoding="utf-8")
    return root


def test_lint_leaves_the_players_persistent_data_alone(sdk, tmp_path: Path, monkeypatch) -> None:
    """Ren'Py writes persistent data whenever it starts, lint included."""
    from renforge import lint

    game = _minimal_game(tmp_path / "lint_game", """
define config.save_directory = "renforge-lint-canary"
label start:
    "Hello."
    return
""")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(lint, "get_or_install_sdk", lambda *_args, **_kwargs: sdk)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))

    result = lint.run_lint(game, timeout=180)

    assert "lint report" in result["raw"].lower(), result
    assert not (home / ".renpy").exists()
    assert not (home / "Library" / "RenPy").exists()
    assert not (home / "AppData" / "Roaming" / "RenPy").exists()
    assert not (game / "game" / "saves").exists()


def test_lint_keeps_its_private_savedir_when_the_game_sets_one_early(sdk, tmp_path: Path, monkeypatch) -> None:
    """A game's python early may point config.savedir at the player's folder; lint still reads and writes none of it."""
    from renforge import lint

    player = tmp_path / "player-saves"
    player.mkdir()
    game = _minimal_game(tmp_path / "early_savedir_game", """
python early:
    import os
    config.savedir = os.environ["RENFORGE_TEST_PLAYER_SAVEDIR"]

init python:
    # Persistent data was loaded from this folder just before init ran.
    with open(os.environ["RENFORGE_TEST_SAVEDIR_MARKER"], "w") as _marker:
        _marker.write(config.savedir)

label start:
    "Hello."
    return
""")
    marker = tmp_path / "savedir-used.txt"
    monkeypatch.setenv("RENFORGE_TEST_PLAYER_SAVEDIR", str(player))
    monkeypatch.setenv("RENFORGE_TEST_SAVEDIR_MARKER", str(marker))
    monkeypatch.setattr(lint, "get_or_install_sdk", lambda *_args, **_kwargs: sdk)

    result = lint.run_lint(game, timeout=180)

    assert "lint report" in result["raw"].lower(), result
    used = marker.read_text(encoding="utf-8")
    assert Path(used) != player and "renforge-tool-" in used, used
    assert sorted(path.name for path in player.iterdir()) == []


def test_native_dump_loads_its_adapter_on_this_engine(sdk, tmp_path: Path, monkeypatch) -> None:
    """The .rpe adapter form loads on every Ren'Py 8; the dump still lists the labels."""
    from renforge import dump as dump_module
    from renforge.dump import normalize_definitions, run_native_dump
    from renforge.project import RenpyProject

    # Before 8.4 the dump works without the adapter, so prove it ran.
    marker = tmp_path / "adapter-ran.txt"
    monkeypatch.setenv("RENFORGE_TEST_ADAPTER_MARKER", str(marker))
    monkeypatch.setattr(dump_module, "JSON_DUMP_ADAPTER_SOURCE", dump_module.JSON_DUMP_ADAPTER_SOURCE + (
        "\nimport os as _renforge_test_os\n"
        "open(_renforge_test_os.environ['RENFORGE_TEST_ADAPTER_MARKER'], 'w').write('loaded')\n"))

    game = _minimal_game(tmp_path / "dump_game", """
label start:
    "Hello."
    jump second
label second:
    return
""")
    raw = run_native_dump(sdk, RenpyProject(game), timeout=180)
    labels = {d["name"] for d in normalize_definitions(raw) if d["kind"] == "label"}
    assert {"main_menu", "start", "second"} <= labels
    assert marker.read_text(encoding="utf-8") == "loaded"


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_a_game_that_shadows_builtins_still_plays_saves_and_loads(sdk, tmp_path: Path) -> None:
    """Store names over a builtin and the bridge's imports; saves pickle; loads restart on any 8.x.

    Only names Ren'Py's own common code does not read are shadowed: a game's
    ``define max = Character(...)`` breaks the engine itself.
    """
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    game = _minimal_game(tmp_path / "shadow_game", """
define id = Character("Id")
define rf_dyn = DynamicCharacter("rf_who")
default types = ["sword", "shield"]
default json = {"save": 1}
default rf_progress = 0
default rf_who = "Ada"
default rf_counted = 0

init python:
    class RfCounter(object):
        # A field whose every read advances game state (8.0/8.1 interpolate
        # fields; calls in [...] came in 8.2).
        @property
        def next(self):
            store.rf_counted += 1
            return store.rf_counted

define rf_counter = RfCounter()

label start:
    $ rf_progress = 1
    id "First line, [rf_who] [rf_counter.next]."
    $ rf_progress = 2
    id "Second line."
    extend " And more."
    $ rf_progress = 3
    "Last line."
    return
""")
    def wait_for_progress(client, value):
        seen = None
        for _ in range(60):
            try:
                seen = client.get_var("rf_progress")
            except Exception:  # not defined yet, or the engine is restarting
                seen = None
            if seen == value:
                break
            time.sleep(0.25)
        return seen

    def wait_for_dialogue(client, done):
        """Poll the shown line until ``done(line)`` holds; return the last line seen."""
        dialogue = None
        for _ in range(40):
            dialogue = client.get_state().get("dialogue")
            if isinstance(dialogue, str) and done(dialogue):
                break
            time.sleep(0.25)
        return dialogue

    with launch_with_bridge(sdk, RenpyProject(game), startup_timeout=120, editor=False,
                            savedir="temporary") as session:
        client = session.client
        assert wait_for_progress(client, 1) == 1
        # rf_progress is set just before the line is said: wait for the line.
        state = client.get_state()
        for _ in range(40):
            if state.get("dialogue"):
                break
            time.sleep(0.25)
            state = client.get_state()
        assert state["current_label"] == "start", state
        # 8.0-8.2 call the say callbacks without the text; the bridge still records it.
        # 8.3+ report the displayed line; 8.0-8.2 the line as written, so the
        # bridge never runs the game's [expressions] again.
        if _installed_minor(sdk) >= (8, 3):
            assert state.get("dialogue") == "First line, Ada 1.", state
        else:
            assert state.get("dialogue") == "First line, [rf_who] [rf_counter.next].", state
        assert client.get_var("rf_counted") == 1
        # Ren'Py's own Characters keep name and dynamic as plain fields.
        assert client.eval_expr("_renforge_display_name(id)") == "Id"
        assert client.eval_expr("_renforge_display_name(rf_dyn)") == "Ada"
        assert client.get_var("types") == ["sword", "shield"]
        assert client.get_var("json") == {"save": 1}

        saved = client.save_slot("shadow-a")
        assert saved["ok"] is True, saved

        client.advance()
        assert wait_for_progress(client, 2) == 2
        # rf_progress is set just before the line is said: advance only once it shows.
        second = wait_for_dialogue(client, lambda line: line == "Second line.")
        assert second == "Second line.", second
        # extend shows the previous line plus its own text, on every engine.
        client.advance()
        dialogue = wait_for_dialogue(client, lambda line: line.endswith(" And more."))
        assert isinstance(dialogue, str) and dialogue.startswith("Second line.") and dialogue.endswith(" And more."), dialogue

        loaded = client.load_slot("shadow-a")
        assert loaded["ok"] is True, loaded
        assert wait_for_progress(client, 1) == 1
        assert client.ping().get("pong") is True


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_the_main_menu_start_button_starts_the_game(sdk, tmp_path: Path) -> None:
    """Clicking a main menu's Start starts the game, Back rolls it back, then it saves and loads, on any 8.x.

    ``Start()`` leaves the main menu's context by raising, and ``Rollback()``
    raises too (a BaseException on 8.5), so each click has to reach the engine
    and still get its reply.
    """
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject

    root = tmp_path / "menu_game"
    (root / "game").mkdir(parents=True)
    (root / "game" / "script.rpy").write_text(_MINIMAL_SCREENS.replace("label main_menu:\n    return\n", "") + """
# gui.init() installs Ren'Py's screen-based main menu, as the GUI template does.
init -2 python:
    gui.init(800, 600)

screen main_menu():
    vbox:
        textbutton "Start" action Start()
        textbutton "Quit" action Quit(confirm=False)

screen rf_quick_menu():
    textbutton "Back" action Rollback() yalign 1.0

init python:
    config.overlay_screens.append("rf_quick_menu")

default rf_progress = 0

label start:
    $ rf_progress = 1
    "First line."
    $ rf_progress = 2
    "Second line."
    return
""", encoding="utf-8")

    def wait_for(read, value):
        seen = None
        for _ in range(60):
            try:
                seen = read()
            except Exception:  # not defined yet, or the engine is restarting
                seen = None
            if seen == value:
                break
            time.sleep(0.25)
        return seen

    def labels(client):
        return [element.get("text") for element in client.list_ui_elements()]

    with launch_with_bridge(sdk, RenpyProject(root), startup_timeout=120, editor=False,
                            savedir="temporary") as session:
        client = session.client
        assert wait_for(lambda: "Start" in labels(client), True), labels(client)
        assert client.get_var("rf_progress") == 0

        clicked = client.click_element(text="Start", exact=True)
        assert clicked.get("ok") is True, clicked
        assert wait_for(lambda: client.get_var("rf_progress"), 1) == 1
        assert wait_for(lambda: client.get_state().get("dialogue"), "First line.") == "First line."
        assert client.get_state()["current_label"] == "start"

        client.advance()
        assert wait_for(lambda: client.get_state().get("dialogue"), "Second line.") == "Second line."
        # Back is shown once there is a line to roll back to; the line is
        # recorded before the frame that shows it is drawn.
        assert wait_for(lambda: "Back" in labels(client), True), labels(client)
        back = client.click_element(text="Back", exact=True)
        assert back.get("ok") is True, back
        assert wait_for(lambda: client.get_var("rf_progress"), 1) == 1
        assert wait_for(lambda: client.get_state().get("dialogue"), "First line.") == "First line."

        saved = client.save_slot("menu-a")
        assert saved["ok"] is True, saved
        client.advance()
        assert wait_for(lambda: client.get_state().get("dialogue"), "Second line.") == "Second line."
        loaded = client.load_slot("menu-a")
        assert loaded["ok"] is True, loaded
        assert wait_for(lambda: client.get_var("rf_progress"), 1) == 1


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display")
def test_live_act_edits_input_then_advances_to_a_decision(sdk, tmp_path: Path) -> None:
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools.live import _act, observe

    game_project = tmp_path / "play_fixture"
    (game_project / "game").mkdir(parents=True)
    (game_project / "game" / "script.rpy").write_text('''
# Use engine-independent fixture screens, rather than a newer SDK's GUI template.
screen say(who, what):
    vbox:
        if who:
            text who id "who"
        text what id "what"
screen input(prompt):
    vbox:
        text prompt
        input id "input"
screen choice(items):
    vbox:
        for item in items:
            textbutton item.caption action item.action

default rf_name = ""
label main_menu:
    return
label start:
    $ rf_name = renpy.input("Name?", default="Prefilled")
    "Hello [rf_name]."
    "Yes."
    "Yes."
    menu:
        "Finish":
            return
''', encoding="utf-8")
    with launch_with_bridge(sdk, RenpyProject(game_project), startup_timeout=90, editor=False) as session:
        snapshot = None
        for _ in range(80):
            snapshot = observe(str(game_project), screenshot=False)
            inputs = [item for item in snapshot.get("controls", []) if item["role"] == "input"]
            if snapshot.get("stable") and inputs:
                break
            time.sleep(0.1)
        assert snapshot is not None and inputs, snapshot

        edited = _act(str(game_project), snapshot["interaction"], inputs[0]["id"], text="Alex",
                     session_id=snapshot["session_id"], observation_id=snapshot["observation_id"],
                     submit=False, screenshot=False, timeout=10)
        assert edited["ok"] and edited["observation_status"] == "ready", edited
        assert edited["submitted"] is False
        typed = next(c for c in edited["observation"]["controls"] if c["id"] == inputs[0]["id"])
        assert typed["value"] == "Alex", typed  # the input reports what is typed so far
        current = edited["observation"]
        assert current["forward"] == "choose"
        assert any(item["role"] == "input" for item in current["controls"])
        assert session.client.get_var("rf_name") == ""

        progressed = _act(str(game_project), current["interaction"], inputs[0]["id"], text="Alex",
                         session_id=current["session_id"], observation_id=current["observation_id"],
                         timeout=20)
        assert progressed["ok"] and progressed["observation_status"] == "ready", progressed
        assert progressed["progress"]["stop"] == "choose", progressed
        assert session.client.get_var("rf_name") == "Alex"
        says = [line["what"] for line in progressed["progress"]["crossed"] if line["type"] == "say"]
        assert "Hello Alex." in says, says
        assert says.count("Yes.") == 2, says
        import hashlib
        assert hashlib.sha256(progressed["_png"]).hexdigest() == progressed["observation"]["frame_hash"]


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display")
def test_live_bounded_progression_restores_preferences_and_stops_at_custom_hub(sdk, tmp_path):
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools.live import _advance_until

    project = tmp_path / "bounded_progression"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text('''
screen say(who, what):
    vbox:
        if who:
            text who id "who"
        text what id "what"
screen navigation_hub():
    textbutton "Enter" action SetVariable("rf_clicked", True)
default rf_clicked = False
define hero = Character("[rf_name] (thinking)")
default rf_name = "Corin"
label main_menu:
    return
label start:
    $ _preferences.skip_unseen = False
    $ _preferences.skip_after_choices = True
    $ _preferences.text_cps = 40
    $ _preferences.transitions = 2
    hero "Hello [rf_name]."
    "Yes."
    "Yes."
    $ renpy.pause(0.2, hard=True)
    "Still here."
    show screen navigation_hub
    "Pick a destination."
    return
''', encoding="utf-8")
    with launch_with_bridge(sdk, RenpyProject(project), startup_timeout=90, editor=False) as session:
        result = _advance_until(str(project), max_steps=20, timeout=20, screenshot=False)
        assert result["stop"] == "choose", result
        assert result["mode"] == "skip"
        assert result["observation_status"] == "ready", result
        assert result["observation"]["dialogue"]["what"] == "Pick a destination."
        assert any(item["screen"] == "navigation_hub" for item in result["observation"]["controls"])
        assert session.client.get_var("rf_clicked") is False
        assert session.client.eval_expr("_preferences.skip_unseen") is False
        assert session.client.eval_expr("_preferences.skip_after_choices") is True
        assert session.client.eval_expr("_preferences.text_cps") == 40
        assert session.client.eval_expr("_preferences.transitions") == 2
        assert session.client.eval_expr("__import__('renpy').config.skipping") is None
        assert "_png" not in result
        says = [line for line in result["crossed"] if line["type"] == "say"]
        assert any(line["who"] == "Corin (thinking)" and line["what"] == "Hello Corin." for line in says)
        assert sum(line["what"] == "Yes." for line in says) == 2
        assert result["crossed_truncated"] is False


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display")
def test_live_native_skip_obeys_step_budget_and_returns_next_stable_line(sdk, tmp_path):
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools.live import _advance_until
    project = tmp_path / "step_budget"
    (project / "game").mkdir(parents=True)
    (project / "game" / "script.rpy").write_text('''
screen say(who, what):
    text what id "what"
screen choice(items):
    vbox:
        for item in items:
            textbutton item.caption action item.action
default rf_line = 0
default rf_finished = False
label main_menu:
    return
label start:
    while rf_line < 10:
        $ rf_line += 1
        "Line [rf_line]."
    menu:
        "Finish":
            $ rf_finished = True
            return
''', encoding="utf-8")
    with launch_with_bridge(sdk, RenpyProject(project), startup_timeout=90, editor=False) as session:
        first = _advance_until(str(project), max_steps=2, timeout=10, screenshot=False)
        assert first["stop"] == "max_steps" and first["steps"] == 2, first
        assert first["observation_status"] == "ready", first
        assert first["observation"]["dialogue"]["what"] == "Line 3."
        assert session.client.get_var("rf_line") == 3
        assert session.client.eval_expr("__import__('renpy').config.skipping") is None
        second = _advance_until(str(project), max_steps=20, timeout=15, screenshot=False)
        assert second["stop"] == "choose", second
        assert second["crossed_truncated"] is False
        assert session.client.get_var("rf_finished") is False
        assert session.client.get_var("rf_line") == 10
        assert session.client.eval_expr("__import__('renpy').config.skipping") is None


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display")
@pytest.mark.parametrize("terminal", ["custom_screen", "clean_exit", "nonzero_exit"])
def test_live_terminal_boundaries_do_not_invent_story_endings(sdk, tmp_path, monkeypatch, terminal):
    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools import live

    project = tmp_path / "terminal_boundary"
    (project / "game").mkdir(parents=True)
    ending = {"custom_screen": "call screen terminal",
              "clean_exit": "$ renpy.quit(status=0)",
              "nonzero_exit": "$ renpy.quit(status=1)"}[terminal]
    (project / "game" / "script.rpy").write_text("""
screen main_menu():
    textbutton "Begin" action Start("chapter")
screen say(who, what):
    text what id "what"
screen terminal():
    text "The End"
label main_menu:
    call screen main_menu
    return
label start:
    jump chapter
label chapter:
    "Final line."
    %s
""" % ending, encoding="utf-8")
    with launch_with_bridge(sdk, RenpyProject(project), startup_timeout=90, editor=False) as session:
        monkeypatch.setitem(live._SESSIONS, live._key(project), session)
        initial = live._advance_until(str(project), timeout=10, screenshot=False)
        start = next(control for control in initial["observation"]["controls"] if control["text"] == "Begin")
        result = live._act(str(project), control_id=start["id"], interaction=initial["observation"]["interaction"],
            timeout=10, screenshot=False)
        progress = result["progress"]
        assert progress["stop"] != "end", result
        assert progress["ending"] is None, result
        if terminal == "custom_screen":
            assert progress["stop"] == "none", result
            assert result["observation"]["lifecycle"] == {"phase": "playing", "ending": None}
        else:
            session.process.wait(timeout=10)
            # A fresh query has verified termination, even if the first lost
            # reply preceded the OS exit notification.
            status = live._advance_until(str(project), timeout=2, screenshot=False)
            assert status["stop"] == ("exited" if terminal == "clean_exit" else "crash"), status
            assert status["ending"] is None
            assert status["process"]["exit_code"] == (0 if terminal == "clean_exit" else 1)


@pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="live bridge needs a display (set DISPLAY, or run under xvfb)")
def test_live_play_loop_reaches_the_gate_refuses_stale_marks_repeats_and_chooses(sdk, demo_copy: Path) -> None:
    """The canonical loop on the demo, in one launch.

    observe; act with no id crosses the narration and stops on the modal gate;
    an old observation is refused; replaying from a save marks lines seen; a
    choice takes its branch. editor stays off so its screens are not choices.
    """
    import hashlib

    from renforge.bridge.launcher import launch_with_bridge
    from renforge.project import RenpyProject
    from renforge.tools.live import observe, play

    def first_line():
        for _ in range(100):
            snapshot = observe(str(demo_copy), screenshot=False)
            if snapshot.get("stable") and snapshot.get("dialogue"):
                return snapshot
            time.sleep(0.1)
        raise AssertionError(snapshot)

    # The copy keeps the demo's save directory name: an isolated savedir
    # keeps the "start" slot out of the real demo's saves.
    with launch_with_bridge(sdk, RenpyProject(demo_copy), startup_timeout=90, editor=False,
                            savedir="temporary") as session:
        first = first_line()
        assert first["seen"] is False, first
        assert session.client.save_slot("start")["ok"]

        gate = play(str(demo_copy), first["observation_id"])
        assert gate["ok"] and gate["action_outcome"] == "none", gate
        progress, observation = gate["progress"], gate["observation"]
        assert progress["stop"] == "choose" and progress["steps"] >= 1, progress
        assert observation["label"] == "village_gate", observation
        # The observed first line is not repeated; the transcript starts after it.
        assert first["dialogue"]["what"] == "The village of Emberfall sleeps under a bruised dawn sky."
        crossed = progress["crossed"]
        wisp = next(i for i, item in enumerate(crossed) if item.get("who") == "Wisp")
        village = next(i for i, item in enumerate(crossed) if item.get("label") == "village_gate")
        assert wisp < village, crossed
        assert not any(str(item.get("label", "")).startswith("_") for item in crossed), crossed
        assert not any(item.get("seen") for item in crossed), crossed
        control_ids = {item["id"] for item in observation["controls"]}
        assert {"village_gate_choices/demo_lantern_take", "village_gate_choices/demo_lantern_decline",
                "village_gate_choices/demo_locked_expr"} <= control_ids, observation
        assert all(item.get("screen") != "quick_menu" for item in observation["controls"])
        png = gate.get("_png")
        assert isinstance(png, bytes) and png.startswith(b"\x89PNG"), gate.keys()
        assert hashlib.sha256(png).hexdigest() == observation["frame_hash"]

        label_before = session.client.get_state().get("current_label")
        stale = play(str(demo_copy), first["observation_id"], "village_gate_choices/demo_lantern_take",
                     screenshot=False)
        assert stale["ok"] is False and stale["error"] == "stale", stale
        assert session.client.get_state().get("current_label") == label_before
        assert session.client.get_var("courage") == 0

        session.client.load_slot("start")
        again = play(str(demo_copy), first_line()["observation_id"], screenshot=False)
        assert again["progress"]["stop"] == "choose", again
        repeats = [item for item in again["progress"]["crossed"] if item["type"] == "say"]
        assert repeats and all(item.get("seen") is True for item in repeats), again["progress"]["crossed"]

        chose = play(str(demo_copy), again["observation"]["observation_id"],
                     "village_gate_choices/demo_lantern_take", screenshot=False)
        assert chose["ok"] and chose["action_outcome"] == "succeeded", chose
        assert session.client.get_var("courage") == 1
