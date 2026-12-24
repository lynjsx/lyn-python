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
from typing import Any, Callable, Iterable, Iterator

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
    _session_cookie: str = "lyn_session"
    _dummy_hash: str | None = None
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
        session_cookie: str | None = None,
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
        if session_cookie is not None:
            if not _COOKIE_NAME_RE.fullmatch(str(session_cookie)):
                raise ValueError(f"Invalid cookie name {session_cookie!r}")
            cls._session_cookie = str(session_cookie)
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
    def session_cookie_name(cls) -> str:
        return cls._session_cookie

    @classmethod
    def begin_request(cls, request: Any = None) -> tuple[Token[Any], ...]:
        """Marks the start of a request (App does this): user changes stay inside it. Pass the result to end_request.
        `request` is the Request, or a function that makes it when it is first needed."""
        return (
            _in_request.set(True),
            _request_user_var.set(_UNSET),
            _request_resolved.set(_UNSET),
            _request_permissions.set({}),
            _request_box.set({"request": request, "cookies": []}),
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
    def request_scope(cls, request: Any = None) -> Iterator[None]:
        """Keeps login() / logout() and the resolver's answer inside the block. App, and the Flask, Django and FastAPI
        integrations, do this for every request; use it around a request handled without any of them."""
        tokens = cls.begin_request(request)
        try:
            yield
        finally:
            cls.end_request(tokens)

    @classmethod
    def current_request(cls) -> Any:
        """The Request being handled, or None outside one."""
        box = _request_box.get()
        if box is None:
            return None
        if callable(box.get("request")):
            box["request"] = box["request"]()
        return box.get("request")

    @classmethod
    def add_response_cookie(cls, cookie: str) -> bool:
        """Adds a `Set-Cookie` value to the answer of the request being handled. False outside a request."""
        box = _request_box.get()
        if box is None or "cookies" not in box:
            return False
        box["cookies"].append(cookie)
        return True

    @classmethod
    def take_response_cookies(cls) -> list[str]:
        """The `Set-Cookie` values login(), logout() and others made for this request's answer, once (App sends them)."""
        box = _request_box.get()
        if not box or not box.get("cookies"):
            return []
        cookies, box["cookies"] = box["cookies"], []
        return cookies

    @classmethod
    def in_request(cls) -> bool:
        return _in_request.get()

    @classmethod
    def changed_in_request(cls) -> bool:
        """True once login() or logout() ran while the current request is handled."""
        return "user" in (_request_box.get() or {})

    @classmethod
    def set_user(cls, user: Any) -> None:
        cls.login(user)

    SESSION_TTL = 14 * 86_400

    @classmethod
    def login(cls, user: Any, *, remember: int | None = None) -> None:
        """Sets the current user: for this request only while App handles one, else for the process (CLI, tests).

        `remember=` (seconds) also signs the browser in for the next requests: the answer carries the session cookie.
        """
        user = cls.public_user(user)
        if remember is not None:
            if _request_box.get() is None:
                raise LynError("Auth.login(remember=...) sets a cookie on the answer: call it while a request is handled")
            token = cls.encode_session(cls._session_payload(user), ttl=int(remember))
            cls._send_session_cookie(token, int(remember))
        if _in_request.get():
            cls._set_request_user(user)
        else:
            cls._session_user = user
            cls._cached_user = user
            cls._user_loaded = True
        cls._clear_permissions_cache()

    @classmethod
    def logout(cls) -> None:
        """Signs out. Inside a request that came with the session cookie, its token stops working at once and the
        answer clears the cookie."""
        if _in_request.get():
            req = cls.current_request()
            token = req.cookies.get(cls._session_cookie) if req is not None else None
            if token:
                cls.revoke_session(token)
            if token or any(c.startswith(f"{cls._session_cookie}=") for c in (_request_box.get() or {}).get("cookies", ())):
                cls._send_session_cookie("", 0)
            cls._set_request_user(None)
        else:
            cls._session_user = None
            cls._cached_user = None
            cls._user_loaded = False
            if _request_user_var.get() is not _UNSET:
                _request_user_var.set(None)
        cls._clear_permissions_cache()

    @classmethod
    def attempt(
        cls, credentials: dict[str, Any] | None = None, *, remember: int = SESSION_TTL, **fields: Any
    ) -> dict[str, Any] | None:
        """Checks a sign-in against the users table (Auth.configure) and, when it is right, signs the user in with a
        session cookie that lasts `remember` seconds. Every key but `password` picks the account.

        Returns the user without its password column, or None. A wrong email takes as long as a wrong password, and a
        hash made with fewer iterations than today's is replaced.
        """
        creds = {str(k): v for k, v in {**(credentials or {}), **fields}.items()}
        password = creds.pop("password", None)
        if not cls._has_users_table():
            raise LynError(f"Auth.attempt() reads the table {cls._table!r}: connect Db, or name it with Auth.configure(table=)")
        if not creds or not isinstance(password, str) or not password:
            return None
        from .db import Db

        columns = {c["name"] for c in Db.columns(cls._table)}
        usable = all(k in columns and isinstance(v, (str, int)) for k, v in creds.items())
        row = Db.table(cls._table).where(creds).first() if usable else None
        column = cls._password_column if cls._password_column in columns else "password_hash"
        stored = str((row or {}).get(column) or "")
        if cls._dummy_hash is None or cls.needs_rehash(cls._dummy_hash):
            cls._dummy_hash = cls.hash_password(secrets.token_hex(16))
        if not cls.verify_password(password, stored or cls._dummy_hash) or row is None or not stored:
            return None
        if cls.needs_rehash(stored):
            Db.table(cls._table).where(cls._id_column, row[cls._id_column]).update({column: cls.hash_password(password)})
        user = cls.public_user(row)
        in_request = _in_request.get()
        cls.login(user, remember=remember if in_request else None)
        return user

    @classmethod
    def id_of(cls, user: Any) -> Any:
        """The key of a user: the column configure(id_column=) names, whatever else the table calls `id`."""
        if isinstance(user, dict):
            return user[cls._id_column] if cls._id_column in user else user.get("id")
        return getattr(user, cls._id_column, getattr(user, "id", None))

    @classmethod
    def public_user(cls, user: Any) -> Any:
        """A user dict without its password columns; anything else as it is."""
        if not isinstance(user, dict):
            return user
        private = (cls._password_column, "password", "password_hash")
        return {k: v for k, v in user.items() if k not in private} if any(k in user for k in private) else user

    @classmethod
    def user_from_request(cls, request: Any) -> Any:
        """The user of the session cookie, or of an `Authorization: Bearer` token made by issue_token(); else None."""
        scheme, _, bearer = request.header("authorization").strip().partition(" ")
        if scheme.lower() == "bearer" and bearer.strip():
            data = cls.verify_token(bearer.strip())
        else:
            data = cls.decode_session(request.cookies.get(cls._session_cookie) or "")
        return cls.session_user(data)

    @classmethod
    def session_user(cls, data: dict[str, Any] | None) -> Any:
        """The user a session's payload stands for: the row of the users table as it is now for a session made by
        attempt() or login(remember=) (None once it's deleted), else the payload itself."""
        if data is None or "_ref" not in data:
            return data
        if not cls._has_users_table():
            return None
        from .db import Db

        return cls.public_user(Db.table(cls._table).where(cls._id_column, data.get("id")).first())

    @classmethod
    def _session_payload(cls, user: Any) -> dict[str, Any]:
        """What a token holds: the id alone for a row of the users table, so that a changed role or a deleted account
        counts from the next request on; else the user's own data."""
        uid = user.get(cls._id_column) if isinstance(user, dict) else getattr(user, cls._id_column, None)
        if uid is not None and cls._is_row(user, uid):
            return {"id": uid, "_ref": 1}
        if isinstance(user, dict):
            return user
        if uid is None:
            raise LynError(f"A user needs an {cls._id_column!r} to sign in with a session")
        return {"id": uid}

    @classmethod
    def _is_row(cls, user: Any, uid: Any) -> bool:
        """Whether `user` is a row of the users table, not somebody who merely has the same id: account 7 of GitHub
        isn't user 7. The id has the column's type, all keys are columns, and the address is the row's."""
        if not cls._has_users_table():
            return False
        from .db import Db

        row = Db.table(cls._table).where(cls._id_column, uid).first()
        if row is None or type(row[cls._id_column]) is not type(uid):
            return False
        if not isinstance(user, dict):
            return True
        return set(user) <= set(row) and user.get("email", row.get("email")) == row.get("email")

    @classmethod
    def _has_users_table(cls) -> bool:
        from .db import Db

        return Db.has_connection() and Db.has_table(cls._table)

    @classmethod
    def _send_session_cookie(cls, token: str, ttl: int) -> None:
        req = cls.current_request()
        secure = Env.is_production() or bool(req is not None and req.is_secure)
        box = _request_box.get()
        if box is not None:
            # One per answer: login() after logout() (or the other way round) replaces it
            box["cookies"] = [c for c in box.get("cookies", ()) if not c.startswith(f"{cls._session_cookie}=")]
        cls.add_response_cookie(cls.session_cookie(token, name=cls._session_cookie, ttl=ttl, secure=secure))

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
            # Never a user another request logged in or resolved: ask the resolver (or read the session) once per request.
            cached = _request_resolved.get()
            if cached is _UNSET:
                if cls._current_user_resolver is not None:
                    cached = cls._current_user_resolver()
                else:
                    req = cls.current_request()
                    cached = None if req is None else req.user if req.user is not None else cls.user_from_request(req)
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
        cls._session_cookie = "lyn_session"
        cls._current_user_resolver = None
        cls._gates = {}
        cls._session_user = None
        cls._cached_user = None
        cls._user_loaded = False
        cls._clear_permissions_cache()

    IMPERSONATION_COOKIE = "lyn_impersonator"

    @classmethod
    def can_impersonate(cls) -> bool:
        """False when the app says itself who is signed in (`current_user_resolver`): it wins from the session."""
        return cls._current_user_resolver is None

    @classmethod
    def impersonate(cls, user: Any) -> None:
        """Signs this browser in as `user` (a row of the users table, or an id), remembering who it was before so
        stop_impersonating() can go back. Lyn Studio's Impersonation uses it; it needs a request being handled. An id
        that the users table doesn't have is an error, and leaves the session as it is."""
        target = user
        if not isinstance(user, dict):
            target = cls.account(user) if cls._has_users_table() else {cls._id_column: user}
            if target is None:
                raise LynError(f"There is no account with the id {user!r}")
        if not cls.is_impersonating():
            before = cls.user()
            original = before.get(cls._id_column) if isinstance(before, dict) else getattr(before, cls._id_column, None)
        else:
            original = cls.impersonator_id()
        cls.login(target, remember=cls.SESSION_TTL)
        as_id = target.get(cls._id_column) if isinstance(target, dict) else getattr(target, cls._id_column, None)
        # Bound to the account taken over: once this browser signs in as anybody else, the mark means nothing
        cls._set_impersonation({"by": original, "as": as_id})

    @classmethod
    def stop_impersonating(cls) -> None:
        """Back to the user who started impersonating, or signed out when that was a guest."""
        original = cls.impersonator_id()
        cls._set_impersonation(None)
        row = None
        if original is not None and cls._has_users_table():
            from .db import Db

            row = Db.table(cls._table).where(cls._id_column, original).first()
        if row is not None:
            cls.login(row, remember=cls.SESSION_TTL)
        else:
            cls.logout()

    @classmethod
    def is_impersonating(cls) -> bool:
        return cls._impersonation() is not None

    @classmethod
    def impersonator_id(cls) -> Any:
        data = cls._impersonation()
        return data.get("by") if data else None

    @classmethod
    def _impersonation(cls) -> dict[str, Any] | None:
        box = _request_box.get()
        if box is not None and "impersonation" in box:
            return box["impersonation"]
        req = cls.current_request()
        token = req.cookies.get(cls.IMPERSONATION_COOKIE) if req is not None else None
        data = cls._verify(token, "impersonation") if token else None
        if not isinstance(data, dict):
            return None
        now = cls.user()
        now_id = now.get(cls._id_column) if isinstance(now, dict) else getattr(now, cls._id_column, None)
        return data if now is not None and str(now_id) == str(data.get("as")) else None

    @classmethod
    def _set_impersonation(cls, data: dict[str, Any] | None) -> None:
        box = _request_box.get()
        if box is None:
            raise LynError("Impersonation sets a cookie on the answer: start or stop it while a request is handled")
        box["impersonation"] = data
        req = cls.current_request()
        secure = Env.is_production() or bool(req is not None and req.is_secure)
        name = cls.IMPERSONATION_COOKIE
        box["cookies"] = [c for c in box.get("cookies", ()) if not c.startswith(f"{name}=")]
        if data is None:
            cookie = cls.session_cookie("", name=name, ttl=0, secure=secure)
        else:
            cookie = cls.session_cookie(cls._sign(dict(data), "impersonation", cls.SESSION_TTL), name=name, ttl=cls.SESSION_TTL, secure=secure)
        cls.add_response_cookie(cookie)

    @classmethod
    def account(cls, account_id: Any) -> dict[str, Any] | None:
        """The row of the users table with this id, without its password, or None. The id may come from a URL or a
        JSON body: it has to be the row's own ("007" isn't 7, and `True` isn't 1)."""
        if isinstance(account_id, bool) or not isinstance(account_id, (int, str)):
            return None
        # As text, so that one bigger than the database's integers is just not found
        row = cls._find_account(cls._id_column, str(account_id))
        return row if row is not None and str(row.get(cls._id_column)) == str(account_id) else None

    @classmethod
    def account_by_email(cls, email: str) -> dict[str, Any] | None:
        """account(), found by its `email` column."""
        text = str(email).strip()
        return cls._find_account("email", text) or cls._find_account("email", text.lower())

    @classmethod
    def _find_account(cls, column: str, value: str) -> dict[str, Any] | None:
        if not value or not cls._has_users_table():
            return None
        from .db import Db

        try:
            row = Db.table(cls._table).where(column, value).first()
        except Exception:
            Db.has_table(cls._table)  # (raises as well when it is the database that can't be reached)
            return None  # no such column, or (PostgreSQL) not a value of its type
        return cls.public_user(dict(row)) if row is not None else None

    @classmethod
    def impersonatable_accounts(cls, limit: int = 50, roles: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """The first accounts, for Studio and the console in development; with `roles`, only those with one of them."""
        from .db import Db

        if not Db.has_connection() or not Db.has_table(cls._table):
            return []
        from .table_reader import any_text

        with any_text(Db.connection()):
            columns = {c["name"] for c in Db.columns(cls._table)}
            if roles is not None and "role" not in columns:
                return []
            found = Db.table(cls._table).limit(int(limit))
            if roles is not None:
                found = found.where_in("role", roles)
            if cls._id_column in columns:
                found = found.order_by(cls._id_column, "asc")
            rows = found.get()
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
    def has_secret(cls) -> bool:
        """Whether the app has a key of its own to sign with (see secret)."""
        return bool(cls._secret or os.environ.get("LYN_APP_SECRET") or os.environ.get("APP_KEY"))

    @classmethod
    def secret(cls) -> str:
        """The app secret: `Auth.set_secret()`, else `LYN_APP_SECRET`, else `APP_KEY` (what `lynpy new` puts in .env).

        With neither, production (`LYN_ENV` / `APP_ENV` = production) raises; anywhere else a random secret is
        made for this process, so nothing is ever signed with a key anyone could know.
        """
        configured = cls._secret or os.environ.get("LYN_APP_SECRET") or os.environ.get("APP_KEY")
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
        return cls._sign(payload, "session", ttl)

    @classmethod
    def issue_token(cls, user: Any, *, type: str = "access", audience: str | None = None, ttl: int = 3600) -> str:
        """A signed token that isn't a cookie. An `access` token signs an API client in: it sends
        `Authorization: Bearer <token>`. Any other type (say, "password-reset") is only good for verify_token() with the
        same type. The payload can be read by whoever holds the token; it can't be changed."""
        data = dict(cls._session_payload(cls.public_user(user))) if type == "access" else dict(user)
        if audience is not None:
            data["_aud"] = str(audience)
        return cls._sign(data, cls._token_purpose(type), ttl)

    @classmethod
    def verify_token(
        cls, token: str | None, *, type: str = "access", audience: str | None = None, leeway: int = 0
    ) -> dict[str, Any] | None:
        """The payload of a token issue_token() made for this type and audience, or None. `leeway=` accepts it some
        seconds (at most an hour) after it expired, for servers whose clocks differ."""
        data = cls._verify(token or "", cls._token_purpose(type), leeway=min(max(int(leeway), 0), 3600))
        if data is None or data.pop("_aud", None) != (None if audience is None else str(audience)):
            return None
        return data

    @classmethod
    def revoke_token(cls, token: str | None, *, type: str = "access") -> bool:
        """Ends a token made by issue_token() before it expires. False for one that isn't valid."""
        sid, exp = cls._token_sid(token, cls._token_purpose(type))
        if sid is None:
            return False
        cls.revoke_sid(sid, exp)
        return True

    @staticmethod
    def _token_purpose(type: str) -> str:
        if not str(type or ""):
            raise ValueError("A token needs a type")
        return f"token:{type}"

    @classmethod
    def _sign(cls, payload: dict[str, Any], purpose: str, ttl: int) -> str:
        data = dict(payload)
        data["_exp"] = int(time.time()) + int(ttl)
        data["_iat"] = time.time()
        data["_sid"] = secrets.token_hex(16)
        # default=str: a user row of PostgreSQL or MySQL holds datetime, Decimal and UUID values
        raw = json.dumps(data, separators=(",", ":"), default=str).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        sig = hmac.new(cls.derived_key(purpose), b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{b64}.{sig}"

    @classmethod
    def decode_session(cls, token: str) -> dict[str, Any] | None:
        return cls._verify(token, "session")

    @classmethod
    def _verify(cls, token: str, purpose: str, *, leeway: int = 0) -> dict[str, Any] | None:
        try:
            if not token or "." not in token:
                return None
            b64, sig = str(token).split(".", 1)
            if not b64 or not sig:
                return None
            expected = hmac.new(cls.derived_key(purpose), b64.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig.encode("utf-8"), expected.encode("ascii")):
                return None
            pad = "=" * (-len(b64) % 4)
            parsed = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
            if not isinstance(parsed, dict) or not isinstance(parsed.get("_exp"), (int, float)):
                return None
            if time.time() > float(parsed["_exp"]) + leeway:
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
                data = cls.session_user(cls.decode_session(token))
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
