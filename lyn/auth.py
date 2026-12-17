"""Zero-dependency Auth: PBKDF2-HMAC-SHA256 password hashing, HMAC-SHA256 signed stateless sessions,
CSRF helpers, OAuth 2.0 PKCE S256 helpers, and session/security/CORS middlewares.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar, Token
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
from typing import Any, Callable, Iterator

from .env import Env
from .errors import LynError

log = logging.getLogger("lyn")

_UNSET = object()
_request_user_var: ContextVar[Any] = ContextVar("lyn_auth_request_user", default=_UNSET)
# True while App handles a request: Auth.login()/logout() then change only this request's user, and the
# current_user_resolver's answer is cached for this request only, never for the whole process.
_in_request: ContextVar[bool] = ContextVar("lyn_auth_in_request", default=False)
_request_resolved: ContextVar[Any] = ContextVar("lyn_auth_request_resolved", default=_UNSET)
# The user login() set, and the permissions Permissions.grant() gave, during this request. A holder, not the value: a framework may run parts of one request in
# copies of its context (FastAPI's threads), where a ContextVar set in one is not seen in the others.
_request_box: ContextVar[dict[str, Any] | None] = ContextVar("lyn_auth_request_box", default=None)
# Permissions.effective_permissions() answers for this request; None outside one.
_request_permissions: ContextVar[dict[str, list[str]] | None] = ContextVar("lyn_auth_permissions", default=None)
MIN_SECRET_BYTES = 32
_COOKIE_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_COOKIE_VALUE_RE = re.compile(r"[!#-+\--:<-\[\]-~]*")
# PBKDF2 iteration counts accepted from a stored hash: a huge count would make verifying it a denial of service.
MIN_PASSWORD_ITERATIONS = 1_000
MAX_PASSWORD_ITERATIONS = 10_000_000


class Auth:
    PASSWORD_ITERATIONS = 600_000
    _secret: str | None = None
    _generated: str | None = None
    _gen_lock = threading.Lock()
    _table: str = "users"
    _id_column: str = "id"
    _password_column: str = "password"
    _login_redirect: str = "/login"
    _current_user_resolver: Callable[[], Any] | None = None
    _gates: dict[str, Callable[..., bool]] = {}
    _session_user: Any = None
    _cached_user: Any = None
    _user_loaded: bool = False

    @classmethod
    def configure(
        cls,
        *,
        table: str | None = None,
        id_column: str | None = None,
        password_column: str | None = None,
        login_redirect: str | None = None,
        current_user_resolver: Callable[[], Any] | None = _UNSET,  # type: ignore[assignment]
    ) -> None:
        if table is not None:
            cls._table = str(table).strip() or "users"
        if id_column is not None:
            cls._id_column = str(id_column).strip() or "id"
        if password_column is not None:
            cls._password_column = str(password_column).strip() or "password"
        if login_redirect is not None:
            cls._login_redirect = str(login_redirect).strip() or "/login"
        if current_user_resolver is not _UNSET:
            cls._current_user_resolver = current_user_resolver
        cls.clear_cache()

    @classmethod
    def table_name(cls) -> str:
        return cls._table

    @classmethod
    def id_column(cls) -> str:
        return cls._id_column

    @classmethod
    def password_column(cls) -> str:
        return cls._password_column

    @classmethod
    def login_redirect(cls) -> str:
        return cls._login_redirect

    @classmethod
    def push_request_user(cls, user: Any) -> Token[Any]:
        return _request_user_var.set(user)

    @classmethod
    def pop_request_user(cls, token: Token[Any]) -> None:
        _request_user_var.reset(token)

    @classmethod
    def begin_request(cls) -> tuple[Token[Any], ...]:
        """Marks the start of a request (App does this): user changes stay inside it. Pass the result to end_request."""
        return (
            _in_request.set(True),
            _request_user_var.set(_UNSET),
            _request_resolved.set(_UNSET),
            _request_permissions.set({}),
            _request_box.set({}),
        )

    @classmethod
    def end_request(cls, tokens: tuple[Token[Any], ...]) -> None:
        _request_box.reset(tokens[4])
        _request_permissions.reset(tokens[3])
        _request_resolved.reset(tokens[2])
        _request_user_var.reset(tokens[1])
        _in_request.reset(tokens[0])

    @classmethod
    @contextmanager
    def request_scope(cls) -> Iterator[None]:
        """Keeps login() / logout() and the resolver's answer inside the block. App, and the Flask, Django and FastAPI
        integrations, do this for every request; use it around a request handled without any of them."""
        tokens = cls.begin_request()
        try:
            yield
        finally:
            cls.end_request(tokens)

    @classmethod
    def in_request(cls) -> bool:
        return _in_request.get()

    @classmethod
    def set_user(cls, user: Any) -> None:
        cls.login(user)

    @classmethod
    def login(cls, user: Any) -> None:
        """Sets the current user: for this request only while App handles one, else for the process (CLI, tests)."""
        if _in_request.get():
            cls._set_request_user(user)
        else:
            cls._session_user = user
            cls._cached_user = user
            cls._user_loaded = True
        cls._clear_permissions_cache()

    @classmethod
    def logout(cls) -> None:
        """Clears the current user (this request's only, inside a request). Use revoke_session() for the token."""
        if _in_request.get():
            cls._set_request_user(None)
        else:
            cls._session_user = None
            cls._cached_user = None
            cls._user_loaded = False
            if _request_user_var.get() is not _UNSET:
                _request_user_var.set(None)
        cls._clear_permissions_cache()

    @staticmethod
    def _set_request_user(user: Any) -> None:
        box = _request_box.get()
        if box is not None:
            box["user"] = user
        if box is None or _request_user_var.get() is not _UNSET:
            _request_user_var.set(user)

    @classmethod
    def user(cls) -> Any:
        req_u = _request_user_var.get()
        if req_u is not _UNSET:
            return req_u
        box = _request_box.get()
        if box and "user" in box:
            return box["user"]
        if _in_request.get():
            # Never a user another request logged in or resolved: ask the resolver once per request.
            if cls._current_user_resolver is None:
                return None
            cached = _request_resolved.get()
            if cached is _UNSET:
                cached = cls._current_user_resolver()
                _request_resolved.set(cached)
            return cached
        if cls._current_user_resolver is not None:
            # Asked each time unless login() was called: this may be a request of another framework (a Django template
            # with a component in it), and the next one is somebody else's.
            return cls._cached_user if cls._user_loaded else cls._current_user_resolver()
        return cls._session_user

    @classmethod
    def check(cls) -> bool:
        return cls.user() is not None

    @classmethod
    def guest(cls) -> bool:
        return cls.user() is None

    @classmethod
    def define_gate(cls, ability: str, callback: Callable[..., bool]) -> None:
        cls._gates[str(ability)] = callback

    @classmethod
    def has_gate(cls, ability: str) -> bool:
        return str(ability) in cls._gates

    @classmethod
    def can(cls, ability: str, *args: Any, user: Any = _UNSET) -> bool:
        target = cls.user() if user is _UNSET else user
        if target is None:
            return False
        key = str(ability)
        if key in cls._gates:
            return bool(cls._gates[key](target, *args))
        if not args:
            from .permissions import Permissions

            return Permissions.allowed(key, target)
        return False

    @classmethod
    def clear_cache(cls) -> None:
        cls._cached_user = None
        cls._user_loaded = False
        cls._clear_permissions_cache()

    @classmethod
    def reset(cls) -> None:
        # The secret set with set_secret() goes too: one suite's (or tenant's) key must not sign the next one's
        # sessions. The random per-process fallback stays, as it would in a long-running worker.
        cls._secret = None
        cls._table = "users"
        cls._id_column = "id"
        cls._password_column = "password"
        cls._login_redirect = "/login"
        cls._current_user_resolver = None
        cls._gates = {}
        cls._session_user = None
        cls._cached_user = None
        cls._user_loaded = False
        cls._clear_permissions_cache()

    @classmethod
    def impersonatable_accounts(cls, limit: int = 50) -> list[dict[str, Any]]:
        from .db import Db

        if not Db.has_connection() or not Db.has_table(cls._table):
            return []
        try:
            rows = Db.table(cls._table).order_by(cls._id_column, "asc").limit(int(limit)).get()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            clean = dict(row)
            clean.pop(cls._password_column, None)
            clean.pop("password", None)
            clean.pop("password_hash", None)
            out.append(clean)
        return out

    @staticmethod
    def _clear_permissions_cache() -> None:
        try:
            from .permissions import Permissions

            Permissions.clear_cache()
        except Exception:
            pass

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
            if Env.is_production() and len(configured.encode("utf-8")) < MIN_SECRET_BYTES:
                raise LynError(
                    f"LYN_APP_SECRET is shorter than {MIN_SECRET_BYTES} bytes: refusing to sign sessions or URLs in "
                    "production (make one with: python -c 'import secrets; print(secrets.token_hex(32))')"
                )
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
            if not MIN_PASSWORD_ITERATIONS <= iterations <= MAX_PASSWORD_ITERATIONS:
                return False
            salt = parts[2]
            expected_hex = parts[3]
            dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt.encode("utf-8"), iterations, dklen=32)
            return hmac.compare_digest(dk.hex().encode("ascii"), expected_hex.encode("utf-8"))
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
        """A signed session token that ends after `ttl` seconds. Each token has its own id (`_sid`), so a new
        one is made at every login and revoke_session() can end one before it expires."""
        data = dict(payload)
        data["_exp"] = int(time.time()) + int(ttl)
        data["_iat"] = time.time()
        data["_sid"] = secrets.token_hex(16)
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
            if not hmac.compare_digest(sig.encode("utf-8"), expected.encode("ascii")):
                return None
            pad = "=" * (-len(b64) % 4)
            parsed = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
            if not isinstance(parsed, dict) or not isinstance(parsed.get("_exp"), (int, float)):
                return None
            if time.time() > float(parsed["_exp"]):
                return None
            if cls.is_revoked(parsed.get("_sid")) or cls.is_cut_off(parsed.get("id"), parsed.get("_iat")):
                return None
            return parsed
        except LynError:
            raise
        except Exception:
            return None

    REVOKED_PREFIX = "lyn:revoked-session:"

    @classmethod
    def revoke_session(cls, token: str | None) -> bool:
        """Ends a session token before it expires (logout): its id is kept in `Cache` until then.

        Use a shared Cache store (Redis, file) when several processes serve the app. Returns False for a token
        that isn't valid (nothing to revoke).
        """
        sid, exp = cls._token_sid(token, "session")
        if sid is None:
            return False
        cls.revoke_sid(sid, exp)
        return True

    @classmethod
    def revoke_sid(cls, sid: str, expires_at: float) -> None:
        from .cache import Cache

        ttl = max(1.0, float(expires_at) - time.time())
        Cache.put(cls.REVOKED_PREFIX + str(sid), 1, ttl=ttl)

    @classmethod
    def is_revoked(cls, sid: Any) -> bool:
        if not isinstance(sid, str) or not sid:
            return False
        from .cache import Cache

        return bool(Cache.get(cls.REVOKED_PREFIX + sid))

    CUTOFF_PREFIX = "lyn:session-cutoff:"

    @classmethod
    def revoke_user_sessions(cls, user_id: Any) -> None:
        """Ends every session token made so far for the user with this id (the payload's `id`): call it when a
        password changes or an account is disabled. Like revoke_session(), it needs a shared Cache store when several
        processes serve the app."""
        from .cache import Cache

        Cache.put(cls.CUTOFF_PREFIX + str(user_id), time.time())

    @classmethod
    def is_cut_off(cls, user_id: Any, issued_at: Any) -> bool:
        """True for a token made before revoke_user_sessions(user_id); one without an issue time counts as older."""
        if not isinstance(user_id, (str, int)) or isinstance(user_id, bool):
            return False
        from .cache import Cache

        cutoff = Cache.get(cls.CUTOFF_PREFIX + str(user_id))
        if cutoff is None:
            return False
        return not isinstance(issued_at, (int, float)) or float(issued_at) <= float(cutoff)

    @classmethod
    def _token_sid(cls, token: str | None, purpose: str) -> tuple[str | None, float]:
        """The `_sid` and `_exp` of a validly signed token for `purpose`, else (None, 0)."""
        try:
            b64, sig = str(token or "").split(".", 1)
            expected = hmac.new(cls.derived_key(purpose), b64.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig.encode("utf-8"), expected.encode("ascii")):
                return None, 0.0
            parsed = json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode("utf-8"))
            sid, exp = parsed.get("_sid"), parsed.get("_exp")
            if isinstance(sid, str) and sid and isinstance(exp, (int, float)):
                return sid, float(exp)
        except LynError:
            raise
        except Exception:
            pass
        return None, 0.0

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
        # A `;` or a line break in any of them would add cookie attributes or headers.
        if not _COOKIE_NAME_RE.fullmatch(str(name)) or not _COOKIE_VALUE_RE.fullmatch(str(token)):
            raise ValueError("Invalid cookie name or value")
        if same_site not in ("Lax", "Strict", "None"):
            raise ValueError("same_site must be Lax, Strict or None")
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
        return hmac.compare_digest(str(session_token).encode("utf-8"), str(provided_token).encode("utf-8"))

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
