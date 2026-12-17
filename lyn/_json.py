"""JSON the server sends: always valid JSON, as the browser's JSON.stringify writes it.

Python's json.dumps writes NaN, Infinity and -Infinity, which no JSON parser (JSON.parse included) reads. Those
values are written as null instead, as JSON.stringify does. Floats keep their shortest round-trip form (repr).
"""

from __future__ import annotations

import json
import math
from typing import Any


def finite_only(value: Any) -> Any:
    """`value` with every NaN and ±Infinity float replaced by None (lists, tuples and dicts walked)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: finite_only(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [finite_only(v) for v in value]
    return value


def dumps(data: Any, **kwargs: Any) -> str:
    """json.dumps that never writes NaN or Infinity: they become null. The common case costs one call."""
    kwargs.setdefault("default", str)
    try:
        return json.dumps(data, allow_nan=False, **kwargs)
    except ValueError as exc:
        if "out of range float" not in str(exc).lower():
            raise
    return json.dumps(finite_only(_to_plain(data, kwargs["default"])), allow_nan=False, **kwargs)


def _to_plain(value: Any, default: Any, depth: int = 0) -> Any:
    """Objects json.dumps would hand to `default` are converted first, so a NaN inside what they turn into is found."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {k: _to_plain(v, default, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(v, default, depth + 1) for v in value]
    if depth > 100:
        return value
    return _to_plain(default(value), default, depth + 1)
