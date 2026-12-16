"""Zero-dependency Auth: PBKDF2-HMAC-SHA256 password hashing, HMAC-SHA256 signed stateless sessions,
CSRF helpers, OAuth 2.0 PKCE S256 helpers, and session/security/CORS middlewares.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
from typing import Any, Callable

from .env import Env
from .errors import LynError

log = logging.getLogger("lyn")


class Auth:
    PASSWORD_ITERATIONS = 600_000
    _secret: str | None = None
    _generated: str | None = None
    _gen_lock = threading.Lock()

    @classmethod
    def set_secret(cls, value: str) -> None:
        cls._secret = str(value)

    @classmethod
    def secret(cls) -> str:
        """The app secret: `Auth.set_secret()`, else `LYN_APP_SECRET`.

        With neither, production (`LYN_ENV` / `APP_ENV` = production) raises; anywhere else a random secret is
        made for this process, so nothing is ever signed with a key anyone could know.
        """
        configured = cls._secret or os.environ.get("LYN_APP_SECRET")
        if configured:
            return configured
        if Env.is_production():
            raise LynError("LYN_APP_SECRET is not set: refusing to sign sessions or URLs in production")
        with cls._gen_lock:
            if cls._generated is None:
                cls._generated = secrets.token_hex(32)
                log.warning(
                    "LYN_APP_SECRET is not set: using a random secret for this process, "
                    "so sessions and signed URLs end when it stops"
                )
            return cls._generated

    @classmethod
    def derived_key(cls, purpose: str) -> bytes:
        """A key for one purpose (`session`, `storage`, ...), so a signature made for one is never valid for another."""
        return hmac.new(cls.secret().encode("utf-8"), f"lyn:{purpose}".encode("utf-8"), hashlib.sha256).digest()

    @classmethod
    def hash_password(cls, password: str, *, iterations: int | None = None) -> str:
        iterations = cls.PASSWORD_ITERATIONS if iterations is None else iterations
        salt = secrets.token_hex(16)
        dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt.encode("utf-8"), int(iterations), dklen=32)
        return f"pbkdf2${int(iterations)}${salt}${dk.hex()}"

    @classmethod
    def verify_password(cls, password: str, stored: str) -> bool:
        try:
            parts = str(stored).split("$")
            if len(parts) != 4 or parts[0] != "pbkdf2":
                return False
            iterations = int(parts[1])
            salt = parts[2]
            expected_hex = parts[3]
            dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt.encode("utf-8"), iterations, dklen=32)
            return hmac.compare_digest(dk.hex(), expected_hex)
        except Exception:
            return False

    @classmethod
    def needs_rehash(cls, stored: str, *, iterations: int | None = None) -> bool:
        """True if `stored` was hashed with fewer iterations than today's default: hash the password again at login."""
        target = cls.PASSWORD_ITERATIONS if iterations is None else int(iterations)
        parts = str(stored).split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2":
            return True
        try:
            return int(parts[1]) < target
        except ValueError:
            return True

    @classmethod
    def encode_session(cls, payload: dict[str, Any], *, ttl: int = 86_400) -> str:
        data = dict(payload)
        data["_exp"] = int(time.time()) + int(ttl)
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        sig = hmac.new(cls.derived_key("session"), b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{b64}.{sig}"

    @classmethod
    def decode_session(cls, token: str) -> dict[str, Any] | None:
        try:
            if not token or "." not in token:
                return None
            b64, sig = str(token).split(".", 1)
            if not b64 or not sig:
                return None
            expected = hmac.new(cls.derived_key("session"), b64.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected):
                return None
            pad = "=" * (-len(b64) % 4)
            parsed = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
            if not isinstance(parsed, dict) or not isinstance(parsed.get("_exp"), (int, float)):
                return None
            if time.time() > float(parsed["_exp"]):
                return None
            return parsed
        except LynError:
            raise
        except Exception:
            return None

    @classmethod
    def session_cookie(
        cls,
        token: str,
        *,
        name: str = "lyn_session",
        ttl: int = 86_400,
        secure: bool = True,
        same_site: str = "Lax",
    ) -> str:
        """A `Set-Cookie` value for a session token: HttpOnly, SameSite=Lax and Secure by default."""
        parts = [f"{name}={token}", "Path=/", f"Max-Age={int(ttl)}", "HttpOnly", f"SameSite={same_site}"]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    @classmethod
    def generate_csrf_token(cls) -> str:
        return secrets.token_urlsafe(24)

    @classmethod
    def verify_csrf(cls, session_token: str | None, provided_token: str | None) -> bool:
        if not session_token or not provided_token:
            return False
        return hmac.compare_digest(str(session_token), str(provided_token))

    @classmethod
    def pkce_pair(cls) -> dict[str, str]:
        verifier = secrets.token_urlsafe(32)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        return {"verifier": verifier, "challenge": challenge, "method": "S256"}

    @classmethod
    def oauth_authorize_url(
        cls,
        *,
        endpoint: str,
        client_id: str,
        redirect_uri: str,
        scope: str = "openid email profile",
        state: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        params: dict[str, str] = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
        }
        if state:
            params["state"] = state
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        return f"{endpoint}?{urllib.parse.urlencode(params)}"

    @classmethod
    def session_middleware(cls, cookie_name: str = "lyn_session") -> Callable[..., Any]:
        def middleware(req: Any, next_fn: Callable[..., Any]) -> Any:
            token = req.cookies.get(cookie_name)
            if token:
                data = cls.decode_session(token)
                if data is not None:
                    req.user = data
            return next_fn(req)

        return middleware

    @classmethod
    def security_headers_middleware(cls) -> Callable[..., Any]:
        def middleware(req: Any, next_fn: Callable[..., Any]) -> Any:
            res = next_fn(req)
            res.headers.setdefault("x-content-type-options", "nosniff")
            res.headers.setdefault("x-frame-options", "SAMEORIGIN")
            res.headers.setdefault("referrer-policy", "strict-origin-when-cross-origin")
            return res

        return middleware

    @classmethod
    def cors_middleware(
        cls,
        *,
        origin: str = "*",
        methods: str = "GET, POST, PUT, PATCH, DELETE, OPTIONS",
        headers: str = "Content-Type, Authorization, X-Lyn-Rpc, X-CSRF-TOKEN",
    ) -> Callable[..., Any]:
        from .http.response import Response

        def middleware(req: Any, next_fn: Callable[..., Any]) -> Any:
            if req.method == "OPTIONS":
                return Response(
                    b"",
                    status=204,
                    headers={
                        "access-control-allow-origin": origin,
                        "access-control-allow-methods": methods,
                        "access-control-allow-headers": headers,
                    },
                )
            res = next_fn(req)
            res.headers["access-control-allow-origin"] = origin
            return res

        return middleware
