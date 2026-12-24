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
import http.client
import itertools
import json
import logging
import os
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from .auth import MIN_SECRET_BYTES
from .env import Env

log = logging.getLogger("lyn")

SIG_HEADER = "x-lyn-service-sig"


# What a node answers when it refuses the call itself: a mistake in the setup, not the visitor's
_REFUSALS = ("Invalid service", "Service call ", "This node has no LYN_SERVICE_SECRET")
_SECRET_KEY_RE = re.compile(r"password|passwd|secret|token|api_?key", re.IGNORECASE)


class ServiceError(Exception):
    """Raised when an inter-service RPC call fails. `status` and `data` are what the node answered; `status` is None
    when no node could be reached."""

    def __init__(self, message: str, *, status: int | None = None, data: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.data = data


class _Unreachable(ServiceError):
    """The call never got to the node, so another one may have it."""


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
        base_url: str | list[str] | tuple[str, ...],
        *,
        secret: str | None = None,
        rpc_path: str = "/_lyn/rpc",
        timeout: float = 30.0,
    ) -> None:
        """Says where a service runs. Of several URLs (a list, or separated by commas) calls take turns, and a node that
        can't be reached is passed over. `timeout=` is how long a visitor's call may take."""
        given = base_url if isinstance(base_url, (list, tuple)) else str(base_url).split(",")
        urls = [u for u in (str(u).strip().rstrip("/") for u in given) if u]
        for url in urls:
            if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
                raise ValueError(f"Service {name!r}: {url!r} isn't an http(s) URL")
        if not urls:
            raise ValueError(f"Service {name!r} needs a URL")
        cls._registry[str(name)] = {
            "url": urls[0],
            "urls": urls,
            "turn": itertools.count(),
            "timeout": float(timeout),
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
        """The JSON form of `user` forwarded to a service node: a dict, else `to_dict()`, else `{"id": ...}`; without its
        passwords, secrets and tokens, which a service has no use for."""
        if user is None:
            return None
        to_dict = getattr(user, "to_dict", None)
        data = user if isinstance(user, dict) else to_dict() if callable(to_dict) else None
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if not _SECRET_KEY_RE.search(str(k))}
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
        args: list[Any] | dict[str, Any] | None = None,
        *,
        user: Any = None,
        timeout: float = 10.0,
    ) -> Any:
        """Runs a function on another node and returns what it returns. `args` is a list, or a dict of named ones."""
        cfg = cls._registry.get(str(service_name))
        if cfg is None:
            raise ServiceError(f"Unknown Lyn service '{service_name}'")
        if not cfg.get("secret"):
            raise ServiceError(
                f"Lyn service '{service_name}' has no secret: pass secret= to Service.register or set LYN_SERVICE_SECRET"
            )
        cls._check_secret(cfg["secret"])

        body = json.dumps(
            {
                "fn": str(fn_name),
                "args": dict(args) if isinstance(args, dict) else list(args or []),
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

        urls = cfg["urls"]
        first = next(cfg["turn"]) % len(urls)
        error: ServiceError = ServiceError(f"Lyn service '{service_name}' has no URL")
        for base in (*urls[first:], *urls[:first]):
            try:
                status, text = cls._post(f"{base}{cfg['rpc_path']}", body, headers, float(timeout))
                break
            except _Unreachable as exc:
                log.warning("Lyn service %s: %s", service_name, exc)
                error = exc
        else:
            raise error
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            # (a wrong address or a proxy's page: a fault on this side, whatever status it has; never the visitor's 404)
            raise ServiceError(f"Lyn service '{service_name}' gave no JSON (HTTP {status})", status=max(status, 502) if status != 500 else 500)
        if not 200 <= status < 300 or parsed.get("ok") is False:
            message = parsed.get("error") or f"Service RPC failed (HTTP {status})"
            raise ServiceError(str(message), status=status, data=parsed.get("data"))
        return parsed.get("result")

    @classmethod
    def forward(cls, service_name: str, fn_name: str, args: list[Any] | dict[str, Any], *, user: Any = None) -> Any:
        """A visitor's call, sent on to the service the function belongs to. An error the function raises for the visitor
        (RpcError, validate()) reaches them as it would without the service; a service that isn't there is a 503."""
        from .errors import RpcError

        timeout = cls._registry.get(str(service_name), {}).get("timeout", 30.0)
        try:
            return cls.call(service_name, fn_name, args, user=user, timeout=timeout)
        except ServiceError as exc:
            if isinstance(exc, _Unreachable) or (exc.status is not None and exc.status in (502, 503, 504)):
                log.error("Lyn service %s isn't available: %s", service_name, exc)
                raise RpcError(f"The {service_name} service is not available", 503) from exc
            if exc.status is None or not 400 <= exc.status < 500 or str(exc).startswith(_REFUSALS):
                raise
            raise RpcError(str(exc), exc.status, data=exc.data) from exc

    @staticmethod
    def _post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, str]:
        """(status, text). _Unreachable means the node never got the request; after that it may have run it."""
        parts = urlsplit(url)
        kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        conn = kind(parts.hostname or "", parts.port, timeout=min(timeout, 5.0))
        try:
            try:
                conn.connect()
            except OSError as exc:
                raise _Unreachable(f"{parts.netloc} can't be reached: {exc}") from exc
            conn.sock.settimeout(timeout)
            try:
                conn.request("POST", parts.path, body=body, headers=headers)
                res = conn.getresponse()
                return res.status, res.read().decode("utf-8", "replace")
            except (OSError, http.client.HTTPException) as exc:
                raise ServiceError(f"{parts.netloc} gave no answer: {exc!r}", status=504) from exc
        finally:
            conn.close()

    @classmethod
    def reset(cls) -> None:
        cls._registry = {}
        cls._secret = None
        with cls._nonce_lock:
            cls._seen_nonces = {}
