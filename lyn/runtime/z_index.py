"""Semantic Z-Index layer manager with SSR + browser parity."""

from __future__ import annotations

from contextvars import ContextVar

_z_store: ContextVar[dict[str, int] | None] = ContextVar("lyn_z_index", default=None)

LAYERS: dict[str, int] = {
    "base": 0,
    "dropdown": 1000,
    "sticky": 1100,
    "overlay": 1200,
    "modal": 1300,
    "popover": 1400,
    "toast": 1500,
    "tooltip": 1600,
}


class ZIndex:
    @classmethod
    def reset(cls) -> None:
        _z_store.set({})

    @classmethod
    def get(cls, layer: str = "base", offset: int = 0) -> int:
        return LAYERS.get(str(layer or "base"), 0) + int(offset or 0)

    @classmethod
    def next(cls, layer: str = "modal") -> int:
        store = _z_store.get()
        if store is None:
            store = {}
            _z_store.set(store)
        key = str(layer or "modal")
        cur = store.get(key, cls.get(key, 0))
        nxt = cur + 1
        store[key] = nxt
        return nxt

    @classmethod
    def release(cls, layer: str, value: int) -> None:
        store = _z_store.get()
        if store is None:
            return
        key = str(layer or "modal")
        if store.get(key) == value:
            store[key] = max(cls.get(key, 0), int(value) - 1)
