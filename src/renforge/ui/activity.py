from __future__ import annotations

import asyncio
import json
from collections import deque
from pathlib import Path
from typing import Any

from ..runtime_paths import activity_log_path, legacy_project_state_path
from .ws import WebSocketHub, build_ws_envelope


def _coerce_timestamp(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def read_recent_activity(project_root: Path, limit: int = 20) -> list[dict[str, Any]]:
    if limit <= 0:
        return []

    paths = (legacy_project_state_path(project_root, "activity.jsonl"), activity_log_path(project_root))
    events: deque[dict[str, Any]] = deque(maxlen=limit)
    for path in paths:
        try:
            with path.open("r", encoding="utf-8") as fp:
                for raw in fp:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        payload = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(payload, dict):
                        continue

                    timestamp = _coerce_timestamp(payload.get("ts"))
                    events.append(
                        build_ws_envelope(kind="activity", type="activity", timestamp=timestamp, payload=payload)
                    )
        except (OSError, UnicodeError):
            continue

    return list(events)


async def tail_activity(project_root: Path, hub: WebSocketHub, stop_event: asyncio.Event) -> None:
    path = activity_log_path(project_root)
    offset = 0

    while not stop_event.is_set():
        if not path.exists():
            await asyncio.sleep(0.8)
            continue

        try:
            size = path.stat().st_size
            if size < offset:
                offset = 0
            with path.open("r", encoding="utf-8") as fp:
                fp.seek(offset)
                lines = fp.readlines()
                offset = fp.tell()
        except Exception:
            await asyncio.sleep(0.8)
            continue

        for raw in lines:
            line = raw.strip()
            if not line:
                continue
            try:
                raw_payload = json.loads(line)
                if not isinstance(raw_payload, dict):
                    continue
                payload = dict(raw_payload)
            except Exception:
                continue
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
