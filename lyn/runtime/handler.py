"""Placeholder callable used for client-only `call()` runners during SSR."""

from __future__ import annotations

from typing import Any


def NOOP(*_args: Any, **_kwargs: Any) -> None:
    return None
