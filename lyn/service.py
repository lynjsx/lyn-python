"""Microservices RPC mesh & `--split` service router with HMAC-SHA256 request signing."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request
from typing import Any


class ServiceError(Exception):
    """Raised when an inter-service RPC call fails."""


class Service:
    Error = ServiceError
    _registry: dict[str, dict[str, Any]] = {}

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
    def sign(cls, body: str | bytes, secret: str) -> str:
        raw = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
        return hmac.new(str(secret).encode("utf-8"), raw, hashlib.sha256).hexdigest()

    @classmethod
    def verify_signature(cls, body: str | bytes, provided_sig: str | None, secret: str | None) -> bool:
        if not provided_sig or not secret:
            return False
        expected = cls.sign(body, secret)
        return hmac.compare_digest(expected, str(provided_sig))

    @classmethod
    def call(cls, service_name: str, fn_name: str, args: list[Any] | None = None, *, timeout: float = 10.0) -> Any:
        cfg = cls._registry.get(str(service_name))
        if cfg is None:
            raise ServiceError(f"Unknown Lyn service '{service_name}'")

        url = f"{cfg['url']}{cfg['rpc_path']}"
        body = json.dumps({"fn": str(fn_name), "args": list(args or [])}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Lyn-Rpc": "1",
        }
        if cfg.get("secret"):
            headers["X-Lyn-Service-Sig"] = cls.sign(body, cfg["secret"])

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
