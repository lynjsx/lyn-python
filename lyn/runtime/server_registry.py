"""Manages registered Python server functions callable via POST /_lyn/rpc (zero async/await)."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..errors import AuthError, RateLimitError, RpcError


@dataclass
class RpcEntry:
    name: str
    mod: Any
    fn_def: Any


class ServerRegistry:
    MAX_BATCH = 100

    def __init__(self) -> None:
        self._entries: dict[str, RpcEntry] = {}
        self._rate_buckets: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self.guard: Callable[..., bool] | None = None
        self.auth_resolver: Callable[[Any], Any] | None = None

    def register(self, name: str, mod: Any, fn_def: Any) -> None:
        self._entries[str(name)] = RpcEntry(name=str(name), mod=mod, fn_def=fn_def)

    def is_registered(self, name: str) -> bool:
        return str(name) in self._entries

    def names(self) -> list[str]:
        return list(self._entries.keys())

    def dispatch(self, payload: dict[str, Any], *, request: Any = None, user: Any = None) -> dict[str, Any]:
        if isinstance(payload, dict) and isinstance(payload.get("batch"), list):
            batch = payload["batch"]
            if len(batch) > self.MAX_BATCH:
                raise RpcError(f"Batch exceeds maximum size ({self.MAX_BATCH})", 400)
            results: list[dict[str, Any]] = []
            for item in batch:
                try:
                    res = self.invoke_one(
                        str(item.get("fn", "")),
                        item.get("args") or [],
                        request=request,
                        user=user,
                    )
                    results.append({"ok": True, "result": res})
                except RpcError as exc:
                    results.append({"ok": False, "status": exc.status, "error": str(exc), "data": exc.data})
                except Exception as exc:
                    results.append({"ok": False, "status": 500, "error": str(exc)})
            return {"ok": True, "results": results}

        fn_name = str(payload.get("fn", ""))
        args = payload.get("args")
        if not isinstance(args, list):
            args = []
        result = self.invoke_one(fn_name, args, request=request, user=user)
        return {"ok": True, "result": result}

    def invoke_one(self, fn_name: str, args: list[Any], *, request: Any = None, user: Any = None) -> Any:
        entry = self._entries.get(fn_name)
        if entry is None:
            raise RpcError(f"Unknown server function '{fn_name}'", 404)

        current_user = user
        if current_user is None and self.auth_resolver is not None:
            current_user = self.auth_resolver(request)

        # Global RPC guard
        if self.guard is not None and not self.guard(fn_name, args, request, current_user):
            raise AuthError("Forbidden", 403)

        # `@auth` decorator check
        auth_ann = getattr(entry.fn_def, "auth", None)
        if auth_ann is not None:
            if current_user is None:
                raise AuthError("Authentication required", 401)
            ability = auth_ann.ability
            if ability:
                if hasattr(current_user, "can") and callable(current_user.can):
                    if not current_user.can(ability):
                        raise AuthError(f"Forbidden ({ability} required)", 403)
                elif isinstance(current_user, dict):
                    abilities = [str(a) for a in (current_user.get("abilities") or [])]
                    role = str(current_user.get("role") or "")
                    if ability not in abilities and role != ability and role != "admin":
                        raise AuthError(f"Forbidden ({ability} required)", 403)

        # `@rate_limit` decorator check
        rl = getattr(entry.fn_def, "rate_limit", None)
        if rl is not None:
            self._enforce_rate_limit(fn_name, rl, request)

        # `@service("name")` remote offload in `--split` mode when this process isn't the service worker
        svc = getattr(entry.fn_def, "service", None)
        if svc is not None:
            from ..service import Service

            split_role = os.environ.get("LYN_SPLIT_ROLE", "")
            if split_role != svc.name and svc.name in Service.registry():
                return Service.call(svc.name, fn_name, args)

        return self._call_with_params(entry.mod, entry.fn_def, args)

    def _call_with_params(self, mod: Any, fn_def: Any, args: list[Any]) -> Any:
        fn = getattr(mod, fn_def.name)
        params = fn_def.params
        req_count = sum(1 for p in params if p.kind == "req")
        has_kw = any(p.kind in ("keyreq", "keyopt", "keyrest") for p in params)

        if not has_kw:
            if len(args) < req_count:
                raise RpcError(f"{fn_def.name}() expects at least {req_count} argument(s), got {len(args)}", 400)
            coerced = self._coerce_positional(params, args)
            return fn(*coerced)

        if args and isinstance(args[-1], dict) and len(args) > req_count:
            pos = self._coerce_positional(params, args[:-1])
            kw = args[-1]
            return fn(*pos, **kw)
        return fn(*self._coerce_positional(params, args))

    def _coerce_positional(self, params: list[Any], args: list[Any]) -> list[Any]:
        out: list[Any] = []
        pos_params = [p for p in params if p.kind in ("req", "opt")]
        for idx, val in enumerate(args):
            if idx < len(pos_params):
                ann = (pos_params[idx].annotation or "").strip()
                try:
                    if ann == "int" and not isinstance(val, bool) and val is not None:
                        val = int(val)
                    elif ann == "float" and not isinstance(val, bool) and val is not None:
                        val = float(val)
                    elif ann == "bool" and val is not None:
                        val = bool(val) if not isinstance(val, str) else val.lower() in ("1", "true", "yes")
                    elif ann == "str" and val is not None:
                        val = str(val)
                except (ValueError, TypeError) as exc:
                    raise RpcError(f"Invalid argument '{pos_params[idx].name}': expected {ann}", 400) from exc
            out.append(val)
        return out

    def _enforce_rate_limit(self, fn_name: str, rl: Any, request: Any) -> None:
        ip = getattr(request, "remote_ip", "local") if request is not None else "local"
        key = f"{fn_name}:{ip}"
        now = time.monotonic()
        with self._lock:
            bucket = self._rate_buckets.setdefault(key, [])
            bucket[:] = [t for t in bucket if now - t <= rl.per]
            if len(bucket) >= rl.max:
                raise RateLimitError(f"Rate limit exceeded for {fn_name}()", retry_after=rl.per)
            bucket.append(now)
