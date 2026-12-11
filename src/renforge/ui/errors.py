from __future__ import annotations

import math
from typing import Any

from starlette.responses import JSONResponse


def _json_safe(value: Any) -> Any:
    """``value`` with every infinite or NaN float, however nested, as its text.

    Python's JSON reader accepts ``1e309`` and ``NaN`` but JSONResponse cannot
    write them back, so echoing a rejected value would turn a 400 into a 500.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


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
