"""Manages registered Python server functions callable via POST /_lyn/rpc (zero async/await)."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable

from .._net import rate_limit_address
from ..errors import AuthError, RateLimitError, RpcError
from ..service import Service

log = logging.getLogger("lyn")


@dataclass
class RpcEntry:
    name: str
    mod: Any
    fn_def: Any


def user_can(user: Any, ability: str) -> bool:
    """True if `user` has `ability`: explicit Auth gate, `user.can()`, RBAC Permission Objects, or dict `abilities`/`role`."""
    from ..auth import Auth
    from ..permissions import Permissions

    key = str(ability)
    if Auth.has_gate(key):
        return Auth.can(key, user=user)
    if hasattr(user, "can") and callable(user.can):
        return bool(user.can(key))
    if Permissions.allowed(key, user):
        return True
    if isinstance(user, dict):
        abilities = [str(a) for a in (user.get("abilities") or [])]
        role = str(user.get("role") or "")
        return key in abilities or role == key or role == "admin"
    return False


def declared_guards(fn: Any, name: str) -> Any:
    """The guards on a function given to the framework as an object (`Admin.register`), not found in a .lynpy file."""
    limit = getattr(fn, "_lyn_rate_limit", None)
    return SimpleNamespace(
        name=name,
        auth=SimpleNamespace(ability=fn._lyn_auth) if hasattr(fn, "_lyn_auth") else None,
        rate_limit=SimpleNamespace(**limit) if limit else None,
        permissions=[],
    )


def check_auth(fn_def: Any, user: Any) -> None:
    """Enforces a function's `@auth` / `@auth("ability")`: raises AuthError 401 or 403."""
    auth_ann = getattr(fn_def, "auth", None)
    if auth_ann is None:
        return
    if user is None:
        raise AuthError("Authentication required", 401)
    ability = auth_ann.ability
    if ability and not user_can(user, ability):
        raise AuthError(f"Forbidden ({ability} required)", 403)


def check_permissions(fn_def: Any, user: Any, fn: Any = None) -> None:
    """Enforces `@permission(...)` decorators on an endpoint or server RPC: raises AuthError 401 or 403."""
    from ..permissions import Permissions

    perms = list(getattr(fn, "_lyn_permissions", []) or []) if fn is not None else []
    if not perms and fn_def is not None:
        perms = list(getattr(fn_def, "permissions", []) or [])
    for perm in perms:
        if not getattr(perm, "enforce", True):
            continue
        if not Permissions.allowed(perm.key, user):
            if user is None:
                raise AuthError("Unauthenticated", 401)
            raise AuthError(f"Missing permission '{perm.key}'", 403)


def public_error(exc: BaseException, *, debug: bool) -> str:
    """The message a client may see for an unexpected exception: the real one only in debug mode."""
    return str(exc) if debug else "Internal Server Error"


def finite_float(val: Any) -> float:
    """`float(val)`, but NaN and infinity raise ValueError: NaN passes every `<` and `>` check."""
    num = float(val)
    if not math.isfinite(num):
        raise ValueError("not a finite number")
    return num


class RateLimiter:
    """Sliding-window limiter keyed by name and client IP (`Request.client_ip`: the socket peer, or the address
    a trusted proxy forwarded; an IPv6 client counts by its /64 network). Idle keys are pruned so the table stays
    bounded."""

    MAX_KEYS = 50_000

    def __init__(self) -> None:
        self._buckets: dict[str, list[float]] = {}
        self._windows: dict[str, float] = {}
        self._lock = threading.Lock()
        self._calls = 0

    def hit(self, name: str, rl: Any, request: Any) -> None:
        ip = (getattr(request, "client_ip", None) or getattr(request, "remote_ip", "local")) if request is not None else "local"
        key = f"{name}:{rate_limit_address(ip)}"
        per = float(rl.per)
        now = time.monotonic()
        with self._lock:
            self._calls += 1
            if self._calls % 1000 == 0 or len(self._buckets) >= self.MAX_KEYS:
                self._prune(now)
            self._windows[key] = per
            bucket = [t for t in self._buckets.get(key, []) if now - t <= per]
            if len(bucket) >= int(rl.max):
                self._buckets[key] = bucket
                raise RateLimitError(f"Rate limit exceeded for {name}()", retry_after=int(per))
            bucket.append(now)
            self._buckets[key] = bucket
        # With a shared Cache store (file, Redis) the limit holds for all processes together
        from ..cache import Cache

        if Cache.within_limit(key, int(rl.max), per) is False:
            raise RateLimitError(f"Rate limit exceeded for {name}()", retry_after=int(per))

    def _prune(self, now: float) -> None:
        # Each key lives as long as its own window: a busy per-minute limit must not reset a per-day one.
        for k in [k for k, b in self._buckets.items() if not b or now - b[-1] > self._windows.get(k, 0.0)]:
            del self._buckets[k]
        if len(self._buckets) >= self.MAX_KEYS:
            # Still too many recent keys: drop the least recently used half.
            oldest = sorted(self._buckets.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)
            for k, _ in oldest[: len(oldest) // 2]:
                del self._buckets[k]
        self._windows = {k: w for k, w in self._windows.items() if k in self._buckets}

    def __len__(self) -> int:
        return len(self._buckets)


class ServerRegistry:
    MAX_BATCH = 100

    def __init__(self) -> None:
        self._entries: dict[str, RpcEntry] = {}
        self.rate_limiter = RateLimiter()
        self.guard: Callable[..., bool] | None = None
        self.auth_resolver: Callable[[Any], Any] | None = None
        self.config: Any = None

    @property
    def debug(self) -> bool:
        return bool(self.config is not None and self.config.debug_enabled())

    def register(self, name: str, mod: Any, fn_def: Any) -> None:
        self._entries[str(name)] = RpcEntry(name=str(name), mod=mod, fn_def=fn_def)

    def is_registered(self, name: str) -> bool:
        return str(name) in self._entries

    def names(self) -> list[str]:
        return list(self._entries.keys())

    def dispatch(
        self, payload: dict[str, Any], *, request: Any = None, user: Any = None, trusted: bool = False
    ) -> dict[str, Any]:
        """Runs one call (`{"fn", "args"}`) or a batch (`{"batch": [...]}`).

        `trusted` marks a verified, signed call from another node of the service mesh (see `Service`): that
        node already applied rate limits, and `user` is the identity it forwarded.
        """
        if isinstance(payload, dict) and isinstance(payload.get("batch"), list):
            batch = payload["batch"]
            if len(batch) > self.MAX_BATCH:
                raise RpcError(f"Batch exceeds maximum size ({self.MAX_BATCH})", 400)
            results: list[dict[str, Any]] = []
            for item in batch:
                try:
                    if not isinstance(item, dict):
                        raise RpcError("Invalid batch item", 400)
                    args = item.get("args")
                    res = self.invoke_one(
                        str(item.get("fn", "")),
                        args if isinstance(args, list) else [],
                        request=request,
                        user=user,
                        trusted=trusted,
                    )
                    results.append({"ok": True, "result": res})
                except RpcError as exc:
                    results.append({"ok": False, "status": exc.status, "error": str(exc), "data": exc.data})
                except Exception as exc:
                    log.exception("Lyn RPC %r failed", item.get("fn") if isinstance(item, dict) else None)
                    results.append({"ok": False, "status": 500, "error": public_error(exc, debug=self.debug)})
            return {"ok": True, "results": results}

        fn_name = str(payload.get("fn", ""))
        args = payload.get("args")
        if not isinstance(args, (list, dict)):
            args = []
        result = self.invoke_one(fn_name, args, request=request, user=user, trusted=trusted)
        return {"ok": True, "result": result}

    def invoke_one(
        self, fn_name: str, args: list[Any] | dict[str, Any], *, request: Any = None, user: Any = None, trusted: bool = False
    ) -> Any:
        entry = self._entries.get(fn_name)
        if entry is None:
            raise RpcError(f"Unknown server function '{fn_name}'", 404)

        # On the node that runs a `@service("name")` (`--split=name`), only the mesh may call it, never a browser.
        svc = getattr(entry.fn_def, "service", None)
        if svc is not None and not trusted and os.environ.get("LYN_SPLIT_ROLE", "") == svc.name:
            raise AuthError(f"'{fn_name}' runs on the '{svc.name}' service node and accepts only signed mesh calls", 403)

        current_user = user
        if current_user is None and not trusted and self.auth_resolver is not None:
            current_user = self.auth_resolver(request)

        # Global RPC guard
        if self.guard is not None and not self.guard(fn_name, args, request, current_user):
            raise AuthError("Forbidden", 403)

        # `@auth` and `@permission` decorator checks
        check_auth(entry.fn_def, current_user)
        check_permissions(entry.fn_def, current_user, fn=getattr(entry.mod, entry.fn_def.name, None))

        # `@rate_limit` decorator check (a signed mesh call was already counted by the node that received it)
        rl = getattr(entry.fn_def, "rate_limit", None)
        if rl is not None and not trusted:
            self.rate_limiter.hit(fn_name, rl, request)

        # `@service("name")` remote offload in `--split` mode when this process isn't the service worker
        svc = getattr(entry.fn_def, "service", None)
        if svc is not None and svc.name in Service.registry() and os.environ.get("LYN_SPLIT_ROLE", "") != svc.name:
            return Service.call(svc.name, fn_name, args if isinstance(args, list) else list(args.values()), user=current_user)

        return self._call_with_params(entry.mod, entry.fn_def, args)

    # Kept for callers of the old private API.
    def _enforce_rate_limit(self, fn_name: str, rl: Any, request: Any) -> None:
        self.rate_limiter.hit(fn_name, rl, request)

    def _call_with_params(self, mod: Any, fn_def: Any, args: list[Any] | dict[str, Any]) -> Any:
        fn = getattr(mod, fn_def.name)
        params = fn_def.params
        if isinstance(args, dict):
            return self._call_with_named_params(fn, fn_def, params, args)
        pos_params = [p for p in params if p.kind in ("req", "opt")]
        req_count = sum(1 for p in params if p.kind == "req")
        has_rest = any(p.kind == "rest" for p in params)
        kw_params = {p.name: p for p in params if p.kind in ("keyreq", "keyopt")}
        has_keyrest = any(p.kind == "keyrest" for p in params)

        kw_in: dict[str, Any] = {}
        if (kw_params or has_keyrest) and args and isinstance(args[-1], dict) and len(args) > req_count:
            kw_in = args[-1]
            args = args[:-1]

        if len(args) < req_count:
            raise RpcError(f"{fn_def.name}() expects at least {req_count} argument(s), got {len(args)}", 400)
        if len(args) > len(pos_params) and not has_rest:
            raise RpcError(f"{fn_def.name}() takes at most {len(pos_params)} argument(s), got {len(args)}", 400)

        # Keyword arguments: only names the function declares (any name with **kwargs, but never a positional
        # parameter's), each coerced like a positional argument.
        pos_names = {p.name for p in pos_params}
        kw: dict[str, Any] = {}
        for raw_key, val in kw_in.items():
            key = str(raw_key)
            if key in kw_params:
                kw[key] = self._coerce(kw_params[key], val)
            elif has_keyrest and key not in pos_names and key.isidentifier():
                kw[key] = val
            else:
                raise RpcError(f"{fn_def.name}() got an unexpected keyword argument '{key}'", 400)
        missing = [name for name, p in kw_params.items() if p.kind == "keyreq" and name not in kw]
        if missing:
            raise RpcError(f"{fn_def.name}() missing keyword argument(s): {', '.join(missing)}", 400)

        return fn(*self._coerce_positional(params, args), **kw)

    def _call_with_named_params(self, fn: Any, fn_def: Any, params: list[Any], named: dict[str, Any]) -> Any:
        by_name = {p.name: p for p in params if p.kind not in ("rest", "keyrest")}
        has_keyrest = any(p.kind == "keyrest" for p in params)
        kw: dict[str, Any] = {}
        for raw_key, val in named.items():
            key = str(raw_key)
            if key in by_name:
                kw[key] = self._coerce(by_name[key], val)
            elif has_keyrest and key.isidentifier():
                kw[key] = val
            else:
                raise RpcError(f"{fn_def.name}() got an unexpected keyword argument '{key}'", 400)
        missing = [p.name for p in params if p.kind in ("req", "keyreq") and p.name not in kw]
        if missing:
            raise RpcError(f"{fn_def.name}() missing required argument(s): {', '.join(missing)}", 400)
        return fn(**kw)

    def _coerce_positional(self, params: list[Any], args: list[Any]) -> list[Any]:
        out: list[Any] = []
        pos_params = [p for p in params if p.kind in ("req", "opt")]
        for idx, val in enumerate(args):
            out.append(self._coerce(pos_params[idx], val) if idx < len(pos_params) else val)
        return out

    @staticmethod
    def _coerce(param: Any, val: Any) -> Any:
        ann = (param.annotation or "").strip()
        try:
            if ann == "int" and not isinstance(val, bool) and val is not None:
                return int(val)
            if ann == "float" and not isinstance(val, bool) and val is not None:
                return finite_float(val)
            if ann == "bool" and val is not None:
                return bool(val) if not isinstance(val, str) else val.lower() in ("1", "true", "yes")
            if ann == "str" and val is not None:
                return str(val)
        except (ValueError, TypeError, OverflowError) as exc:
            raise RpcError(f"Invalid argument '{param.name}': expected {ann}", 400) from exc
        return val
