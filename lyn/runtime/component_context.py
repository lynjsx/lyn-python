"""Tracks rendered islands during an HTTP request and resolves cross-file child components."""

from __future__ import annotations

import inspect
from contextvars import ContextVar
from typing import Any, Callable

from .._json import dumps as json_dumps

from ..errors import LynError
from .live_hub import LiveHub
from .raw_html import RawHtml

_island_seq: ContextVar[int] = ContextVar("lyn_island_seq", default=0)
_islands_var: ContextVar[list[dict[str, Any]] | None] = ContextVar("lyn_islands", default=None)
_resolver_var: ContextVar[Callable[[str], tuple[Any, str] | None] | None] = ContextVar(
    "lyn_component_resolver", default=None
)


class ComponentContext:
    @classmethod
    def reset(cls, resolver: Callable[[str], tuple[Any, str] | None] | None = None) -> None:
        _island_seq.set(0)
        _islands_var.set([])
        _resolver_var.set(resolver)
        LiveHub.begin_page()

    @classmethod
    def next_island_id(cls) -> str:
        seq = _island_seq.get() + 1
        _island_seq.set(seq)
        return f"i{seq}"

    @classmethod
    def islands(cls) -> list[dict[str, Any]]:
        lst = _islands_var.get()
        if lst is None:
            lst = []
            _islands_var.set(lst)
        return lst

    @classmethod
    def json_safe(cls, val: Any) -> bool:
        if val is None or isinstance(val, (bool, int, float, str)):
            return True
        if isinstance(val, (list, tuple)):
            return all(cls.json_safe(v) for v in val)
        if isinstance(val, dict):
            return all(isinstance(k, str) and cls.json_safe(v) for k, v in val.items())
        return False

    @classmethod
    def record_island(
        cls,
        *,
        id: str,
        component: str,
        file: str,
        state: dict[str, Any],
        props: dict[str, Any],
        live: dict[str, Any],
    ) -> None:
        cls.islands().append(
            {
                "id": id,
                "component": component,
                "file": file,
                "state": state,
                "props": props,
                "live": live,
            }
        )

    @staticmethod
    def script_json(data: Any) -> str:
        """JSON safe inside <script>: `<`, `>`, `&`, U+2028 and U+2029 as \\uXXXX, so no `</script>` or `<!--` can
        appear and end the block early or keep it from ending."""
        return (
            json_dumps(data)  # (NaN and ±Infinity as null: JSON.parse reads no other)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )

    @classmethod
    def wrap_island(
        cls,
        html: Any,
        *,
        id: str,
        component: str,
        state: dict[str, Any],
        props: dict[str, Any],
        live: dict[str, Any],
        has_root_tag: bool,
        contents: bool = False,
    ) -> RawHtml:
        """`contents`: the wrapper of an island without one root element takes no part in the page's layout (its
        markup is one element or another, as state says)."""
        body = str(html)
        if not has_root_tag:
            style = ' style="display:contents"' if contents else ""
            body = (
                f'<div data-pe-id="{RawHtml.escape(id)}" '
                f'data-pe-comp="{RawHtml.escape(component)}"{style}>{body}</div>'
            )
        payload: dict[str, Any] = {"state": state, "props": props}
        if live:
            payload["live"] = live
        encoded = cls.script_json(payload)
        return RawHtml(
            f'{body}<script type="application/json" data-pe-state="{RawHtml.escape(id)}">{encoded}</script>'
        )

    @classmethod
    def call_component(
        cls,
        name: str,
        current_globals: dict[str, Any],
        kwargs: dict[str, Any],
        *,
        permission: Any = None,
    ) -> Any:
        # 1. Same module first
        fn = current_globals.get(name)
        if callable(fn):
            return cls._invoke(fn, kwargs, permission=permission)

        # 2. Project-wide cross-file resolver
        resolver = _resolver_var.get()
        if resolver is not None:
            resolved = resolver(name)
            if resolved is not None:
                mod, comp_name = resolved
                target = getattr(mod, comp_name, None)
                if callable(target):
                    return cls._invoke(target, kwargs, permission=permission)

        raise LynError(f"Unknown Lyn component <{name}>")

    @staticmethod
    def _auth_allows(ability: str | None) -> bool:
        from ..auth import Auth
        from .server_registry import user_can

        user = Auth.user()
        return user is not None and (not ability or user_can(user, ability))

    @classmethod
    def _invoke(cls, fn: Callable[..., Any], kwargs: dict[str, Any], *, permission: Any = None) -> Any:
        from ..permissions import Permissions

        sig = inspect.signature(fn)
        params = sig.parameters
        if permission is not None and "permission" not in params:
            if not Permissions.allowed(str(permission)):
                return RawHtml("")

        if hasattr(fn, "_lyn_auth") and not cls._auth_allows(fn._lyn_auth):
            return RawHtml("")
        for perm_meta in getattr(fn, "_lyn_permissions", []) or []:
            if getattr(perm_meta, "enforce", True) and not Permissions.allowed(perm_meta.key):
                return RawHtml(getattr(perm_meta, "fallback", ""))

        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        call_kw: dict[str, Any] = {}
        if permission is not None and ("permission" in params or has_varkw):
            call_kw["permission"] = permission
        for k, v in kwargs.items():
            if k in params or has_varkw:
                call_kw[k] = v
            elif k == "class" and "class_name" in params:
                call_kw["class_name"] = v
            elif k == "class" and "className" in params:
                call_kw["className"] = v
            elif "-" in k:
                snake = k.replace("-", "_")
                if snake in params:
                    call_kw[snake] = v
        return fn(**call_kw)
