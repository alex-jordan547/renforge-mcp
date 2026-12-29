"""Guards for the shared bridge test harness (``bridge_harness`` and conftest.py).

These test the ``running_bridge`` fixture itself, not RenForge: a fixture that
fails to start must not leak the listener and pump threads into later tests.
"""

from __future__ import annotations

import pytest


def test_a_failed_bridge_setup_stops_the_listener_and_pump_and_keeps_the_cause(request, monkeypatch):
    """The fixture raises before its yield; its cleanup must still run, and say why it failed."""
    import threading
    import time

    import renforge.bridge.control as control

    def refuse(*_args, **_kwargs):
        raise ValueError("not ready")

    before = {thread.ident for thread in threading.enumerate()}
    monkeypatch.setattr(control, "read_bridge_info", refuse)
    with pytest.raises(AssertionError) as raised:
        request.getfixturevalue("running_bridge")
    assert isinstance(raised.value.__cause__, ValueError)

    def leaked():
        return [thread.name for thread in threading.enumerate()
                if thread.ident not in before and thread.is_alive()
                and (thread.name == "renforge.bridge.listener" or "pump" in thread.name)]

    deadline = time.monotonic() + 3.0
    while leaked() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert leaked() == []
