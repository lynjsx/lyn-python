"""Built-in helpers injected into every compiled .lynpy module."""

from __future__ import annotations

import re
from typing import Any, Callable

from ..admin import Admin, admin
from ..auth import Auth
from ..cache import Cache
from ..db import Db
from ..env import Env
from ..errors import ValidationError
from ..events import Events
from ..mail import Mail
from ..permissions import Permission, Permissions, is_allowed, isAllowed, permission
from ..queue import Queue
from ..schedule import Schedule
from ..service import Service
from ..storage import Storage
from .live_hub import Live, LiveHub
from .page import Page
from .raw_html import RawHtml
from .z_index import ZIndex

_INT_RE = re.compile(r"^-?\d+$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_NUMBER_RE = re.compile(r"^-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$")
_NUMERIC_RULES = frozenset({"integer", "int", "numeric"})
_KNOWN_RULES = frozenset({"required", "string", "integer", "int", "numeric", "email", "min", "max", "in"})


def _number(val: Any) -> float | None:
    """The numeric value of an int, float or numeric string (bools aren't numbers), else None."""
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str) and _NUMBER_RE.match(val.strip()):
        return float(val.strip())
    return None


# --- Decorators (also parsed statically by Analyzer) ---


def route(path: str, method: str | list[str] | None = None, methods: list[str] | None = None) -> Callable[[Any], Any]:
    def decorator(fn: Any) -> Any:
        m = methods or ([method] if isinstance(method, str) else (method or ["GET"]))
        fn._lyn_route = {"path": path, "methods": [x.upper() for x in m]}
        return fn

    return decorator


def auth(ability: str | Callable[..., Any] | None = None) -> Any:
    if callable(ability):
        ability._lyn_auth = None
        return ability

    def decorator(fn: Any) -> Any:
        fn._lyn_auth = ability
        return fn

    return decorator


def rate_limit(max: int = 60, per: int = 60) -> Callable[[Any], Any]:
    def decorator(fn: Any) -> Any:
        fn._lyn_rate_limit = {"max": max, "per": per}
        return fn

    return decorator


def service(name: str = "default") -> Callable[[Any], Any]:
    def decorator(fn: Any) -> Any:
        fn._lyn_service = name
        return fn

    return decorator


# --- Idiomatic helper functions ---


def env(key: str, default: Any = None) -> Any:
    return Env.get(key, default)


def raw_html(html: Any) -> RawHtml:
    return RawHtml(html)


def z_index(layer: str = "base", offset: int = 0) -> int:
    return ZIndex.get(layer, offset)


def z_index_next(layer: str = "modal") -> int:
    return ZIndex.next(layer)


def z_index_release(layer: str, value: int) -> None:
    ZIndex.release(layer, value)


def live_notify(channel: str, payload: Any = None) -> Any:
    return LiveHub.notify(channel, payload)


def dispatch_job(name: str, payload: dict[str, Any] | None = None, **opts: Any) -> str:
    return Queue.dispatch(name, payload or {}, **opts)


def job_progress(job_id: str) -> dict[str, Any] | None:
    return Queue.progress(job_id)


def emit_event(name: str, payload: Any = None) -> list[Any]:
    return Events.emit(name, payload if payload is not None else {})


def navigate(_url: str, **_opts: Any) -> None:
    return None


def validate(data: dict[str, Any], rules: dict[str, str | list[str]]) -> dict[str, Any]:
    """Validates input dict against Lyn rule strings (`required|string|int|numeric|email|min:N|max:N|in:a,b`).

    `min` / `max` compare the number for a field with `int` / `integer` / `numeric`, else a string's length. Returns a dict of validated fields, or raises `ValidationError` (HTTP 422). An unknown rule
    name raises ValueError: a typo never passes silently.
    """
    inp = {str(k): v for k, v in (data or {}).items()} if isinstance(data, dict) else {}
    clean: dict[str, Any] = {}
    errors: dict[str, list[str]] = {}

    for field, rule_spec in rules.items():
        key = str(field)
        val = inp.get(key)
        parts = rule_spec if isinstance(rule_spec, list) else str(rule_spec).split("|")
        rule_names = {str(r).strip().partition(":")[0] for r in parts}
        # With integer / numeric, min and max compare the number ("100" with max:10 fails), not the text length.
        numeric_field = bool(rule_names & _NUMERIC_RULES)
        field_errs: list[str] = []

        for raw_rule in parts:
            rule = str(raw_rule).strip()
            if not rule:
                continue
            name, _, arg = rule.partition(":")
            if name not in _KNOWN_RULES:
                raise ValueError(f"Unknown validation rule '{name}' for field '{key}'")
            if name == "required":
                if val is None or (isinstance(val, str) and not val.strip()) or (isinstance(val, (list, dict)) and not val):
                    field_errs.append("is required")
            elif name == "string":
                if val is not None and not isinstance(val, str):
                    field_errs.append("must be a string")
            elif name in ("integer", "int"):
                if val is not None and not (
                    (isinstance(val, int) and not isinstance(val, bool))
                    or (isinstance(val, str) and _INT_RE.match(val))
                ):
                    field_errs.append("must be an integer")
            elif name == "numeric":
                if val is not None and _number(val) is None:
                    field_errs.append("must be a number")
            elif name == "email":
                if val is not None and str(val) != "" and not _EMAIL_RE.match(str(val)):
                    field_errs.append("must be a valid email")
            elif name in ("min", "max"):
                lim = float(arg)
                shown = int(lim) if lim.is_integer() else lim
                num = _number(val) if numeric_field else (
                    val if isinstance(val, (int, float)) and not isinstance(val, bool) else None
                )
                if num is not None:
                    if (name == "min" and num < lim) or (name == "max" and num > lim):
                        field_errs.append(f"must be at {'least' if name == 'min' else 'most'} {shown}")
                elif isinstance(val, str) and not numeric_field:
                    if (name == "min" and len(val) < lim) or (name == "max" and len(val) > lim):
                        field_errs.append(f"must be at {'least' if name == 'min' else 'most'} {shown} characters")
            elif name == "in":
                allowed = arg.split(",")
                if val is not None and str(val) not in allowed:
                    field_errs.append(f"must be one of: {', '.join(allowed)}")

        if field_errs:
            errors[key] = field_errs
        elif key in inp:
            clean[key] = val

    if errors:
        raise ValidationError(errors)
    return clean


__all__ = [
    "Admin",
    "Permission",
    "Permissions",
    "Page",
    "Env",
    "Db",
    "Cache",
    "Queue",
    "Schedule",
    "Storage",
    "Mail",
    "Auth",
    "Events",
    "Service",
    "Live",
    "LiveHub",
    "RawHtml",
    "ZIndex",
    "admin",
    "permission",
    "is_allowed",
    "isAllowed",
    "route",
    "auth",
    "rate_limit",
    "service",
    "env",
    "raw_html",
    "z_index",
    "z_index_next",
    "z_index_release",
    "live_notify",
    "dispatch_job",
    "job_progress",
    "emit_event",
    "navigate",
    "validate",
]
