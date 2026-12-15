"""Request-local shared context store (`context(key, default)`) with optional access policies."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Callable

_ctx_values: ContextVar[dict[str, Any] | None] = ContextVar("lyn_context_values", default=None)


class ContextStore:
    _policies: dict[str, dict[str, Any]] = {}

    @classmethod
    def reset(cls) -> None:
        _ctx_values.set({})

    @classmethod
    def clear_policies(cls) -> None:
        cls._policies.clear()

    @classmethod
    def define_policy(
        cls,
        key: str,
        *,
        server_only: bool = False,
        allow: list[str] | None = None,
        guard: Callable[[Any], bool] | None = None,
    ) -> None:
        cls._policies[str(key)] = {
            "server_only": server_only,
            "allow": list(allow) if allow is not None else None,
            "guard": guard,
        }

    @classmethod
    def write(cls, key: str, value: Any) -> Any:
        store = _ctx_values.get()
        if store is None:
            store = {}
            _ctx_values.set(store)
        store[str(key)] = value
        return value

    @classmethod
    def read(cls, key: str, default: Any = None) -> Any:
        store = _ctx_values.get()
        if store is None:
            store = {}
            _ctx_values.set(store)
        k = str(key)
        if k not in store:
            store[k] = default
        return store[k]

    @classmethod
    def all(cls) -> dict[str, Any]:
        store = _ctx_values.get()
        return dict(store) if store is not None else {}
