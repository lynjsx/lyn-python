"""Lightweight synchronous Domain Event Bus connecting business events to LiveHub, Mail, and Queue."""

from __future__ import annotations

from typing import Any, Callable


class Events:
    _listeners: dict[str, list[dict[str, Any]]] = {}

    @classmethod
    def on(cls, event_name: str, fn: Callable[[Any], Any] | None = None) -> Any:
        if fn is not None:
            cls._listeners.setdefault(str(event_name), []).append({"fn": fn, "once": False})
            return fn

        def decorator(func: Callable[[Any], Any]) -> Callable[[Any], Any]:
            cls._listeners.setdefault(str(event_name), []).append({"fn": func, "once": False})
            return func

        return decorator

    @classmethod
    def once(cls, event_name: str, fn: Callable[[Any], Any] | None = None) -> Any:
        if fn is not None:
            cls._listeners.setdefault(str(event_name), []).append({"fn": fn, "once": True})
            return fn

        def decorator(func: Callable[[Any], Any]) -> Callable[[Any], Any]:
            cls._listeners.setdefault(str(event_name), []).append({"fn": func, "once": True})
            return func

        return decorator

    @classmethod
    def emit(cls, event_name: str, payload: Any = None) -> list[Any]:
        key = str(event_name)
        entries = list(cls._listeners.get(key, []))
        if key in cls._listeners:
            cls._listeners[key] = [e for e in cls._listeners[key] if not e["once"]]
        return [entry["fn"](payload if payload is not None else {}) for entry in entries]

    @classmethod
    def clear(cls) -> None:
        cls._listeners = {}

    reset = clear
