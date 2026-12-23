from __future__ import annotations

import math
from typing import Any

from starlette.responses import JSONResponse


def _json_safe(value: Any) -> Any:
    """``value`` with every infinite or NaN float, however nested, as its text.

    Python's JSON reader accepts ``1e309`` and ``NaN`` but JSONResponse cannot
    write them back, so echoing a rejected value would turn a 400 into a 500.
    The copy is made without recursion: a request can nest values deeper
    than Python's recursion limit allows a recursive walk.
    """

    def shallow(item: Any) -> Any:
        if isinstance(item, float) and not math.isfinite(item):
            return repr(item)
        if isinstance(item, dict):
            return {}
        if isinstance(item, (list, tuple)):
            return []
        return item

    root = shallow(value)
    pending = [(value, root)] if isinstance(value, (dict, list, tuple)) else []
    while pending:
        source, copy = pending.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, item in items:
            converted = shallow(item)
            if isinstance(copy, dict):
                copy[key] = converted
            else:
                copy.append(converted)
            if isinstance(item, (dict, list, tuple)):
                pending.append((item, converted))
    return root


def error_response(
    *,
    code: str,
    error: str,
    status_code: int,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    payload = {
        "ok": False,
        "error_code": code,
        "details": _json_safe(details or {}),
        "error": error,
    }
    return JSONResponse(payload, status_code=status_code)


def with_error_code(
    *,
    code: str,
    error: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "error_code": code,
        "details": details or {},
        "error": error,
    }


__all__ = ["error_response", "with_error_code"]
