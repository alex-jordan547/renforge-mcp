from __future__ import annotations

import asyncio
import heapq
import json
from pathlib import Path
from typing import Any

from ..runtime_paths import state_path_candidates
from .ws import WebSocketHub, build_ws_envelope


def _coerce_timestamp(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _journal_paths(project_root: Path) -> tuple[Path, ...]:
    """Return the runtime and legacy activity journals, runtime first."""
    return state_path_candidates(project_root, "activity.jsonl")


def _parse_line(raw: str) -> dict[str, Any] | None:
    line = raw.strip()
    if not line:
        return None
    try:
        payload = json.loads(line)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def read_recent_activity(project_root: Path, limit: int = 20) -> list[dict[str, Any]]:
    if limit <= 0:
        return []

    # Merge both journals before applying the bounded limit: an older process may
    # have appended to the legacy journal after the runtime journal was written,
    # so concatenating the files would drop the newest entries. Keep only the
    # newest ``limit`` envelopes in a bounded heap, so a long-lived journal costs
    # O(limit) memory per dashboard poll instead of one envelope per line; the
    # running index keeps the last-written entry winning the timestamp tie.
    retained: list[tuple[int, int, dict[str, Any]]] = []
    sequence = 0
    for path in _journal_paths(project_root):
        try:
            with path.open("r", encoding="utf-8") as fp:
                for raw in fp:
                    payload = _parse_line(raw)
                    if payload is None:
                        continue
                    envelope = build_ws_envelope(
                        kind="activity",
                        type="activity",
                        timestamp=_coerce_timestamp(payload.get("ts")),
                        payload=payload,
                    )
                    rank = (int(envelope["timestamp"]), sequence)
                    sequence += 1
                    if len(retained) < limit:
                        heapq.heappush(retained, (rank[0], rank[1], envelope))
                    elif (rank[0], rank[1]) > (retained[0][0], retained[0][1]):
                        heapq.heapreplace(retained, (rank[0], rank[1], envelope))
        except (OSError, UnicodeError):
            continue

    retained.sort(key=lambda event: (event[0], event[1]))
    return [envelope for _, _, envelope in retained]


async def tail_activity(project_root: Path, hub: WebSocketHub, stop_event: asyncio.Event) -> None:
    paths = _journal_paths(project_root)
    offsets: dict[Path, int] = {path: 0 for path in paths}

    while not stop_event.is_set():
        batches: list[list[dict[str, Any]]] = []
        for path in paths:
            try:
                if path.stat().st_size < offsets[path]:
                    offsets[path] = 0
                with path.open("r", encoding="utf-8") as fp:
                    fp.seek(offsets[path])
                    lines = fp.readlines()
                    offsets[path] = fp.tell()
            except Exception:
                continue
            payloads = [payload for payload in map(_parse_line, lines) if payload is not None]
            if payloads:
                batches.append(payloads)

        # Watch the legacy journal as well, so a dashboard stays live while an
        # older RenForge process still appends to the in-project file.
        for payloads in batches:
            for payload in payloads:
                timestamp = int(payload.get("ts", 0) or 0)
                await hub.broadcast(
                    build_ws_envelope(
                        kind="activity",
                        type="activity",
                        timestamp=timestamp if timestamp else None,
                        payload=payload,
                    )
                )

        await asyncio.sleep(0.4)
