"""Microservices RPC mesh & `--split` service router with HMAC-SHA256 request signing.

A mesh call is a POST to the service node's RPC endpoint whose JSON body holds the function, its arguments,
the calling user, a timestamp and a nonce, signed with
`X-Lyn-Service-Sig: HMAC-SHA256(secret, "POST <rpc path>\n" + body)`, so a signature is valid for that one
method, path and body.
The receiving node checks the signature, refuses calls older than `MAX_SKEW` seconds or whose nonce it has
already seen, and runs the function as the forwarded user.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from .auth import MIN_SECRET_BYTES
from .env import Env

SIG_HEADER = "x-lyn-service-sig"


class ServiceError(Exception):
    """Raised when an inter-service RPC call fails."""


class Service:
    Error = ServiceError
    MAX_SKEW = 60
    _registry: dict[str, dict[str, Any]] = {}
    _secret: str | None = None
    _seen_nonces: dict[str, float] = {}
    _nonce_lock = threading.Lock()

    @classmethod
    def registry(cls) -> dict[str, dict[str, Any]]:
        return cls._registry

    @classmethod
    def register(
        cls,
        name: str,
        base_url: str,
        *,
        secret: str | None = None,
        rpc_path: str = "/_lyn/rpc",
    ) -> None:
        cls._registry[str(name)] = {
            "url": str(base_url).rstrip("/"),
            "secret": secret if secret is not None else os.environ.get("LYN_SERVICE_SECRET"),
            "rpc_path": str(rpc_path),
        }

    @classmethod
    def set_secret(cls, value: str | None) -> None:
        """The secret this node accepts mesh calls with (default: the `LYN_SERVICE_SECRET` env var)."""
        cls._secret = str(value) if value else None

    @classmethod
    def secret(cls) -> str | None:
        return cls._secret or os.environ.get("LYN_SERVICE_SECRET") or None

    @staticmethod
    def _check_secret(secret: str) -> None:
        # Whoever has one signed call can test guesses for the secret offline, and a right one is every user's account.
        if Env.is_production() and len(str(secret).encode("utf-8")) < MIN_SECRET_BYTES:
            raise ServiceError(
                f"The service secret is shorter than {MIN_SECRET_BYTES} bytes: refusing to use it in production "
                "(make one with: python -c 'import secrets; print(secrets.token_hex(32))')"
            )

    @classmethod
    def sign(cls, body: str | bytes, secret: str, *, method: str = "POST", path: str = "/_lyn/rpc") -> str:
        """HMAC-SHA256 over the method, the path and the body."""
        raw = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
        signed = f"{str(method).upper()} {path}\n".encode("utf-8") + bytes(raw)
        return hmac.new(str(secret).encode("utf-8"), signed, hashlib.sha256).hexdigest()

    @classmethod
    def verify_signature(
        cls,
        body: str | bytes,
        provided_sig: str | None,
        secret: str | None,
        *,
        method: str = "POST",
        path: str = "/_lyn/rpc",
    ) -> bool:
        if not provided_sig or not secret:
            return False
        expected = cls.sign(body, secret, method=method, path=path)
        return hmac.compare_digest(expected.encode("ascii"), str(provided_sig).encode("utf-8"))

    @classmethod
    def identity(cls, user: Any) -> Any:
        """The JSON form of `user` forwarded to a service node: a dict as is, else `to_dict()`, else `{"id": ...}`."""
        if user is None or isinstance(user, dict):
            return user
        to_dict = getattr(user, "to_dict", None)
        if callable(to_dict):
            return to_dict()
        uid = getattr(user, "id", None)
        return {"id": uid} if uid is not None else None

    @classmethod
    def verify_request(
        cls,
        body: bytes,
        provided_sig: str | None,
        *,
        now: float | None = None,
        method: str = "POST",
        path: str = "/_lyn/rpc",
    ) -> dict[str, Any]:
        """Checks a signed mesh call and returns its payload; raises RpcError (401, or 503 with no secret).

        `method` and `path` are this node's: the receiving request's method and its configured RPC path.
        """
        from .errors import RpcError

        secret = cls.secret()
        if not secret:
            raise RpcError("This node has no LYN_SERVICE_SECRET, so it accepts no service mesh calls", 503)
        cls._check_secret(secret)
        if not cls.verify_signature(body, provided_sig, secret, method=method, path=path):
            raise RpcError("Invalid service signature", 401)
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise RpcError("Invalid service payload", 400) from exc
        if not isinstance(payload, dict):
            raise RpcError("Invalid service payload", 400)
        ts = payload.get("ts")
        nonce = payload.get("nonce")
        current = time.time() if now is None else float(now)
        if not isinstance(ts, (int, float)) or abs(current - float(ts)) > cls.MAX_SKEW:
            raise RpcError("Service call expired", 401)
        if not isinstance(nonce, str) or not nonce:
            raise RpcError("Service call has no nonce", 401)
        if not cls._first_use(nonce, current):
            raise RpcError("Service call replayed", 401)
        return payload

    @classmethod
    def _first_use(cls, nonce: str, current: float) -> bool:
        """Records a nonce; False if this process, or another one sharing its `Cache` store, has seen it."""
        from .cache import Cache

        with cls._nonce_lock:
            for n, exp in list(cls._seen_nonces.items()):
                if exp < current:
                    del cls._seen_nonces[n]
            if nonce in cls._seen_nonces:
                return False
            cls._seen_nonces[nonce] = current + 2 * cls.MAX_SKEW
        # A custom store without add() can't do this in one step: then a nonce counts per process.
        if not hasattr(Cache.store(), "add"):
            return True
        digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        return bool(Cache.add(f"lyn:nonce:{digest}", 1, ttl=2 * cls.MAX_SKEW))

    @classmethod
    def call(
        cls,
        service_name: str,
        fn_name: str,
        args: list[Any] | None = None,
        *,
        user: Any = None,
        timeout: float = 10.0,
    ) -> Any:
        cfg = cls._registry.get(str(service_name))
        if cfg is None:
            raise ServiceError(f"Unknown Lyn service '{service_name}'")
        if not cfg.get("secret"):
            raise ServiceError(
                f"Lyn service '{service_name}' has no secret: pass secret= to Service.register or set LYN_SERVICE_SECRET"
            )
        cls._check_secret(cfg["secret"])

        url = f"{cfg['url']}{cfg['rpc_path']}"
        body = json.dumps(
            {
                "fn": str(fn_name),
                "args": list(args or []),
                "user": cls.identity(user),
                "ts": int(time.time()),
                "nonce": secrets.token_hex(16),
            },
            default=str,
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Lyn-Rpc": "1",
            "X-Lyn-Service-Sig": cls.sign(body, cfg["secret"], method="POST", path=cfg["rpc_path"]),
        }

        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=float(timeout)) as res:
                parsed = json.loads(res.read().decode("utf-8"))
                if parsed.get("ok") is False:
                    raise ServiceError(parsed.get("error") or f"Service RPC failed (HTTP {res.status})")
                return parsed.get("result")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(err_body)
                msg = parsed.get("error") or f"Service RPC failed (HTTP {exc.code})"
            except Exception:
                msg = f"Service RPC failed (HTTP {exc.code})"
            raise ServiceError(msg) from exc

    @classmethod
    def reset(cls) -> None:
        cls._registry = {}
        cls._secret = None
        with cls._nonce_lock:
            cls._seen_nonces = {}
