"""Shared test setup."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_runtime_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Ambient environment settings must not leak launch or runtime state
    # between the developer machine and the test suite. Tests that exercise
    # platform defaults explicitly clear RENFORGE_RUNTIME_DIR themselves.
    monkeypatch.delenv("RENFORGE_ISOLATION", raising=False)
    monkeypatch.setenv("RENFORGE_RUNTIME_DIR", str(tmp_path / "renforge-runtime"))
    monkeypatch.setenv(
        "RENFORGE_COORDINATION_DIR", str(tmp_path / "renforge-coordination")
    )


@pytest.fixture(autouse=True)
def _no_ambient_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    # An exported RENFORGE_POLICY or allowlist must not deny or allow what a
    # test expects; policy tests set their own.
    for name in ("RENFORGE_POLICY", "RENFORGE_POLICY_ALLOW", "RENFORGE_POLICY_ALLOW_RISK"):
        monkeypatch.delenv(name, raising=False)
