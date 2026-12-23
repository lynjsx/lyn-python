"""Built-in Application Admin Console served at `/_lyn/admin` for lyn-python (.lynpy).

Automatically discovers app admin HTTP endpoints (@route), server functions (RPC),
admin-only `.lynpy` functions decorated with `@admin`, and programmatically registered
callables (`Admin.register()`), groups them into top-level tabs, and renders typed
interactive views (stats, table, chart, log, detail, form, import, action, custom)
plus Granular RBAC Access Control and built-in interactive documentation.

Security:
  - Works in both development and production (unlike Studio, which is dev-only).
  - Fail-closed in production: requires guard, ability, authenticate, or LYN_ADMIN_PASSWORD*.
  - Every `/_lyn/admin/api/*` call requires `X-Lyn-Admin: 1` + same-origin / Sec-Fetch-Site checks.
  - Every invocation enforces item-level `ability` plus the target function's `@auth`,
    `@permission`, and `@rate_limit` decorators.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html as _html
import inspect
import ipaddress
import json
import logging
import os
import platform
import re
import secrets
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from . import _masking, error_details
from ._net import host_name, is_local_host, is_local_visitor, is_loopback, rate_limit_address, remote_header
from .admin import Admin
from .auth import Auth
from .cache import Cache, MemoryStore
from .db import Db
from .env import Env
from .errors import AuthError, LynError, RateLimitError, RpcError, ValidationError
from .http.request import Request
from .http.response import Response, shown_address, without_controls
from .http.uploaded_file import UploadedFile
from .permissions import Permissions
from .port_info import ADMIN_FEATURES, admin_docs, admin_text, fill, framework, json_for_script, read_ui_file
from .runtime.server_registry import check_auth, check_permissions, declared_guards, finite_float, user_can

# A parameter's type in the words the page knows: it converts what is typed, or a CSV's cells, by it
_VALUE_TYPES = {"int": "int", "float": "float", "bool": "bool", "str": "string", "list": "array", "dict": "array"}
_ADMIN_ROLES = frozenset({"admin", "super", "superadmin", "super_admin", "owner"})
log = logging.getLogger("lyn")

# Sign-in attempts at one account from all new addresses together, per window of seconds
_ACCOUNT_ATTEMPTS, _ACCOUNT_WINDOW = 20, 300
# How long an address that signed in to an account is exempt from that account's limit
_KNOWN_ADDRESS_SECONDS = 30 * 86_400


class _LoginLimiter:
    """Sliding-window brute-force limiter for `/_lyn/admin/api/login`: 10 tries a minute from one address, and 20 in
    5 minutes on one account from all addresses together that haven't signed in to it in the last 30 days (so other
    people's guesses can't lock its owner out). At most MAX_KEYS of them are tracked: idle ones are dropped first,
    then the oldest."""

    MAX_KEYS = 10_000

    def __init__(self) -> None:
        self._buckets: dict[str, list[float]] = {}
        self._windows: dict[str, float] = {}
        self._known: dict[str, float] = {}
        self._lock = threading.Lock()

    def attempt(self, key: str, max_attempts: int = 10, decay_seconds: int = 60) -> tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            if key not in self._buckets and len(self._buckets) >= self.MAX_KEYS:
                for k in [k for k, b in self._buckets.items() if not b or now - b[-1] >= self._windows.get(k, 0.0)]:
                    del self._buckets[k]
                if len(self._buckets) >= self.MAX_KEYS:
                    oldest = sorted(self._buckets, key=lambda k: self._buckets[k][-1] if self._buckets[k] else 0.0)
                    for k in oldest[: len(oldest) // 2]:
                        del self._buckets[k]
                self._windows = {k: w for k, w in self._windows.items() if k in self._buckets}
            self._windows[key] = decay_seconds
            bucket = [t for t in self._buckets.get(key, []) if now - t < decay_seconds]
            if len(bucket) >= max_attempts:
                retry = max(1, int(decay_seconds - (now - bucket[0])))
                self._buckets[key] = bucket
                return False, retry
            bucket.append(now)
            self._buckets[key] = bucket
        # With a shared Cache store (file, Redis) the limit holds for all processes together
        if Cache.within_limit(key, max_attempts, decay_seconds) is False:
            return False, decay_seconds
        return True, 0

    def clear(self, key: str, decay_seconds: int = 60) -> None:
        Cache.clear_limit(key, decay_seconds)
        with self._lock:
            self._buckets.pop(key, None)
            self._windows.pop(key, None)

    def remember(self, key: str) -> None:
        """`key` names an account and an address that has just signed in to it."""
        now = time.monotonic()
        with self._lock:
            self._known.pop(key, None)
            self._known[key] = now + _KNOWN_ADDRESS_SECONDS
            while len(self._known) > self.MAX_KEYS:
                del self._known[next(iter(self._known))]
        if not isinstance(Cache.store(), MemoryStore):
            try:
                Cache.put(key, 1, ttl=_KNOWN_ADDRESS_SECONDS)
            except Exception as exc:
                log.warning("Lyn Admin remembers a sign-in in this process only: the cache store failed (%s)", type(exc).__name__)

    def is_known(self, key: str) -> bool:
        with self._lock:
            if self._known.get(key, 0.0) > time.monotonic():
                return True
        if isinstance(Cache.store(), MemoryStore):
            return False
        try:
            return Cache.get(key) is not None
        except Exception:
            return False

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._windows.clear()
            self._known.clear()


def _text(body: dict[str, Any], key: str) -> str:
    """A text field of a JSON body: "" when it is left out or null, an error (422) when it is something else."""
    value = body.get(key)
    if value is None:
        return ""
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError(f"'{key}' must be text")
    return value


def _list(body: dict[str, Any], key: str, of: tuple[type, ...]) -> list[Any]:
    value = body.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or any(isinstance(v, bool) or not isinstance(v, of) for v in value):
        raise ValueError(f"'{key}' must be a list of {'names' if of == (str,) else 'ids'}")
    return value


def _row_id(value: Any, key: str) -> int:
    """The id of a role or group, as the number or the digits a page sends."""
    text = str(value)
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not (text.isascii() and text.isdigit() and 0 < int(text[:20]) < 2**63):
        raise ValueError(f"'{key}' must be the id of a role or group")
    return int(text)


class _AccountsUnreachable(Exception):
    """The database didn't say who the app's accounts are; its error is the `__cause__`."""


@contextmanager
def _accounts() -> Iterator[None]:
    """Around what reads the app's accounts: an error in it says that they can't be read, not that there are none."""
    try:
        yield
    except (LynError, _AccountsUnreachable):
        raise
    except Exception as exc:
        raise _AccountsUnreachable(str(exc)) from exc


class _RbacAccess:
    """What one caller may change in Access Control. Without full access nobody can hand out, take away or edit a
    permission they don't hold themselves."""

    def __init__(self, user: Any, full: bool) -> None:
        self.user = user
        self.full = full

    def require(self, keys: list[str]) -> None:
        if self.full:
            return
        for raw in keys:
            for key in Permissions.split_keys(raw):
                if not user_can(self.user, key):
                    raise AuthError(f"You don't hold the '{key}' permission yourself", 403)

    def require_role(self, role_id: int) -> None:
        if self.full:
            return
        role = Permissions.get_role(role_id)
        if role is None:
            raise ValueError(f"Role #{role_id} not found.")
        self.require(role["permissions"])

    def require_group(self, group_id: int) -> None:
        if self.full:
            return
        group = Permissions.get_user_group(group_id)
        if group is None:
            raise ValueError(f"User group #{group_id} not found.")
        self.require(group["effectivePermissions"])


class AdminPanel:
    PREFIX = "/_lyn/admin"
    HEADER = "X-Lyn-Admin"
    HOSTS_ENV = "LYN_ADMIN_HOSTS"
    COOKIE_NAME = "_lyn_admin_session"
    # Lets somebody who isn't an administrator manage roles and groups, within the permissions they hold
    RBAC_ABILITY = "admin.rbac"

    _login_limiter = _LoginLimiter()
    _dummy_hash: str | None = None

    def __init__(
        self,
        project: Any,
        *,
        title: str = "Lyn Admin",
        guard: Callable[[Request], bool] | None = None,
        ability: str | None = None,
        authenticate: Callable[..., Any] | None = None,
        built_in_login: bool = True,
        require_login: bool | None = None,
        auto_discover: bool = True,
        include_all: bool = False,
        allow_loopback_dev: bool = False,
        allowed_hosts: list[str] | tuple[str, ...] = (),
        prefix: str = PREFIX,
        rpc_path: str = "/_lyn/rpc",
        studio_url: str | Callable[[], str | None] | None = None,
    ) -> None:
        self.project = project
        self.title = str(title or "Lyn Admin")
        self.guard = guard
        self.ability = str(ability).strip() if ability is not None and str(ability).strip() else None
        self.authenticate = authenticate
        self.built_in_login = bool(built_in_login)
        self.require_login = require_login
        self.auto_discover = bool(auto_discover)
        self.include_all = bool(include_all)
        self.allow_loopback_dev = bool(allow_loopback_dev)
        self.allowed_hosts = [str(h) for h in (allowed_hosts or ())]
        clean = "/" + str(prefix or self.PREFIX).strip("/")
        if shown_address(clean) is None:
            raise ValueError(f"The Admin Console's prefix must be a path of this site, like {self.PREFIX}, not {prefix!r}")
        self.prefix = self.PREFIX if clean == "/" else clean
        self.rpc_path = str(rpc_path or "/_lyn/rpc")
        self.studio_url = studio_url

    @classmethod
    def reset_login_limiter(cls) -> None:
        cls._login_limiter.reset()

    @classmethod
    def has_env_credentials(cls) -> bool:
        for k in ("LYN_ADMIN_PASSWORD_HASH", "LYN_ADMIN_PASSWORD"):
            v = Env.get(k) or os.environ.get(k)
            if isinstance(v, str) and v.strip():
                return True
        return False

    @classmethod
    def encode_session(cls, user: dict[str, Any], *, ttl: int = 86_400, source: dict[str, Any] | None = None) -> str:
        """`source` names the credential the login used (see `_credential`): the session ends when it changes. Without
        one, the app itself vouched for the user (`authenticate`)."""
        now = time.time()
        data = {"user": user, "_exp": int(now) + int(ttl), "_iat": now, "_sid": secrets.token_hex(16)}
        data["src"] = source if source is not None else {"kind": "app"}
        raw = json.dumps(data, separators=(",", ":"), default=str).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        sig = hmac.new(Auth.derived_key("admin_session"), b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{b64}.{sig}"

    @classmethod
    def decode_session(cls, token: str | None, *, quick: bool = False) -> dict[str, Any] | None:
        """The user of a session token. `quick`: also of one from the quick sign-in, which is only for requests that
        could sign in that way themselves."""
        if not token or "." not in str(token):
            return None
        try:
            b64, sig = str(token).split(".", 1)
            if not b64 or not sig:
                return None
            expected = hmac.new(Auth.derived_key("admin_session"), b64.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig.encode("utf-8"), expected.encode("ascii")):
                return None
            pad = "=" * (-len(b64) % 4)
            parsed = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
            if not isinstance(parsed, dict) or not isinstance(parsed.get("_exp"), (int, float)):
                return None
            if time.time() > float(parsed["_exp"]):
                return None
            if Auth.is_revoked(parsed.get("_sid")):
                return None
            user = parsed.get("user")
            if not isinstance(user, dict) or Auth.is_cut_off(user.get("id"), parsed.get("_iat")):
                return None
            return cls._recheck(user, parsed.get("src"), quick)
        except (LynError, _AccountsUnreachable):
            raise
        except Exception:
            return None

    @staticmethod
    def _credential(kind: str, value: str | None, **extra: Any) -> dict[str, Any]:
        """What a session's login rests on: an account row or the LYN_ADMIN_* variables, with a keyed digest of the
        password hash, so that a changed password ends the session."""
        raw = str(value or "").encode("utf-8")
        mark = hmac.new(Auth.derived_key("admin_credential"), raw, hashlib.sha256).hexdigest()[:32]
        return {"kind": kind, "mark": mark, **extra}

    @classmethod
    def _env_credential(cls) -> dict[str, Any]:
        who = cls._env_str("LYN_ADMIN_EMAIL") or cls._env_str("LYN_ADMIN_USER") or "admin"
        secret = cls._env_str("LYN_ADMIN_PASSWORD_HASH") or cls._env_str("LYN_ADMIN_PASSWORD")
        return cls._credential("env", f"{who}\n{secret}" if secret else None)

    @staticmethod
    def _stored_password(row: dict[str, Any]) -> str | None:
        for col in (Auth.password_column(), "password_hash", "password"):
            if isinstance(row.get(col), str) and row[col]:
                return row[col]
        return None

    @classmethod
    def _db_credential(cls, row: dict[str, Any], **extra: Any) -> dict[str, Any] | None:
        id_col = Auth.id_column() if Auth.id_column() in row else "id"
        if row.get(id_col) is None:
            return None
        with _accounts():
            fresh = Db.table(Auth.table_name()).where(id_col, row[id_col]).first()
        if fresh is None:
            return None
        return cls._credential("db", cls._stored_password(dict(fresh)), col=id_col, id=row[id_col], **extra)

    @classmethod
    def _recheck(cls, user: dict[str, Any], source: Any, quick: bool = False) -> dict[str, Any] | None:
        """The session's user as of now, or None when the account is gone or its password has changed since. A role
        taken away in the database counts at the next request, not when the session ends a day later."""
        if not isinstance(source, dict):
            return None  # an older one that doesn't say how it was made: maybe without a password
        if source.get("kind") == "app":
            return user
        if source.get("kind") == "env":
            same = hmac.compare_digest(cls._env_credential()["mark"], str(source.get("mark")))
            return user if same and cls.has_env_credentials() else None
        if source.get("kind") != "db" or (source.get("dev") and (not quick or Env.is_production() or cls.has_env_credentials())):
            return None
        with _accounts():
            row = Db.table(Auth.table_name()).where(str(source["col"]), source["id"]).first()
        if row is None:
            return None
        row = dict(row)
        mark = cls._credential("db", cls._stored_password(row))["mark"]
        return cls._normalize_user(row) if hmac.compare_digest(mark, str(source.get("mark"))) else None

    @classmethod
    def revoke_session(cls, token: str | None) -> bool:
        """Ends an admin session token before it expires (logout)."""
        sid, exp = Auth._token_sid(token, "admin_session")
        if sid is None:
            return False
        Auth.revoke_sid(sid, exp)
        return True

    @classmethod
    def session_cookie(cls, token: str, *, secure: bool = False, clear: bool = False) -> str:
        if clear:
            parts = [f"{cls.COOKIE_NAME}=", "Path=/", "Max-Age=0", "HttpOnly", "SameSite=Lax"]
        else:
            parts = [f"{cls.COOKIE_NAME}={token}", "Path=/", "Max-Age=86400", "HttpOnly", "SameSite=Lax"]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    def handles(self, path: str) -> bool:
        return path == self.prefix or path.startswith(self.prefix + "/")

    def handle(self, request: Request) -> Response:
        try:
            return self._handle(request)
        except RpcError:
            raise  # what it says is for the visitor
        except _AccountsUnreachable as exc:
            return self._with_security_headers(self._closed(request, exc))
        except Exception as exc:
            if not request.path.startswith(self.prefix + "/api/"):
                raise  # the app's own error page
            return self._with_security_headers(self._unexpected(request, exc))

    def _unexpected(self, request: Request, exc: Exception, **more: Any) -> Response:
        log.error("Lyn Admin request failed", exc_info=exc)
        request.unexpected_error = exc
        return Response.json({"ok": False, **error_details.fields(exc, self.project.config, request), **more}, status=500)

    def _closed(self, request: Request, exc: _AccountsUnreachable) -> Response:
        """The answer while the app's accounts can't be read. Whether the console has a sign-in, and who may use it, isn't
        known then, so nobody gets in: the developer neither. The reason is in the log."""
        cause = exc.__cause__ or exc
        log.error("Lyn Admin is closed: the accounts of the app can't be read", exc_info=cause)
        request.unexpected_error = cause
        reason = (
            "The database can't be reached, so Lyn can't check whether this console asks for a sign-in. "
            "The server's terminal or log has the details."
        )
        if request.path.startswith(self.prefix + "/api/") or self._expects_json(request):
            return Response.json({"ok": False, "error": reason}, status=503)
        return Response.html("" if request.method == "HEAD" else self._render_forbidden_html(reason), status=403)

    def _handle(self, request: Request) -> Response:
        sub = request.path[len(self.prefix) :]
        is_api = sub.startswith("/api/")

        # Always enforce Host allow-list (and loopback peer in dev-loopback mode) before login endpoints too
        host_err = self._host_error(request)
        if host_err is not None:
            return self._with_security_headers(host_err)

        if (
            self.allow_loopback_dev
            and self.guard is None
            and self.ability is None
            and self.authenticate is None
            and not self.has_env_credentials()
        ):
            refused = self._local_only_error(request)
            if refused is not None:
                return self._with_security_headers(refused)

        # Built-in login page and auth endpoints (accessible before admin session exists)
        if sub == "/login":
            if request.method not in ("GET", "HEAD"):
                return self._with_security_headers(
                    Response.json({"error": "Method Not Allowed"}, status=405, headers={"allow": "GET, HEAD"})
                )
            self.project.boot()
            html = "" if request.method == "HEAD" else self._render_login_html(request)
            return self._with_security_headers(Response.html(html, status=200))

        if sub in ("/api/login", "/api/logout", "/api/dev-login"):
            call_err = self._require_admin_call(request)
            if call_err is not None:
                return self._with_security_headers(call_err)
            if sub == "/api/login":
                return self._with_security_headers(self._api_login(request))
            if sub == "/api/dev-login":
                return self._with_security_headers(self._api_dev_login(request))
            return self._with_security_headers(self._api_logout(request))

        refused = self._access_error(request, is_api)
        if refused is not None:
            return self._with_security_headers(refused)

        if sub in ("", "/"):
            if request.method not in ("GET", "HEAD"):
                return self._with_security_headers(
                    Response.json({"error": "Method Not Allowed"}, status=405, headers={"allow": "GET, HEAD"})
                )
            html = "" if request.method == "HEAD" else self._render_html()
            return self._with_security_headers(Response.html(html, status=200))

        if is_api:
            call_err = self._require_admin_call(request)
            if call_err is not None:
                return self._with_security_headers(call_err)
            action = sub[5:]
            return self._with_security_headers(self._handle_api(action, request))

        return self._with_security_headers(Response.text("Not Found", status=404))

    # -------------------------------------------------------------------------
    # Discovery & Reflection

    def discover(self, *, filter_by_current_user: bool = False, user: Any = None) -> dict[str, Any]:
        if self.project.config.hot_reload:
            self.project.refresh()
        self.project.boot()

        items: list[dict[str, Any]] = []
        handlers: dict[str, dict[str, Any]] = {}
        seen_fn_keys: set[tuple[str, str]] = set()
        seen_ids: set[str] = set()

        def register_item(item: dict[str, Any], handler_entry: dict[str, Any]) -> None:
            if filter_by_current_user and not self._can_user_access_item(item, user):
                return
            if item["id"] in seen_ids:
                return
            seen_ids.add(item["id"])
            items.append(item)
            handlers[item["id"]] = handler_entry

        # 1. HTTP Endpoints (@route on plain functions)
        for ep in self.project.endpoint_routes:
            fn_obj = getattr(ep.mod, ep.fn_def.name, None)
            if not callable(fn_obj):
                continue
            seen_fn_keys.add((ep.file, ep.fn_def.name))
            built = self._inspect_function(
                fn_obj=fn_obj,
                fn_def=ep.fn_def,
                kind="endpoint",
                file_path=ep.file,
                endpoint=ep,
            )
            if built is not None:
                register_item(
                    built,
                    {"fn": fn_obj, "fn_def": ep.fn_def, "meta": built},
                )

        # 2. Public Server Functions (RPCs called from browser event handlers)
        for entry in self.project.all_functions():
            fn_def = entry["fn_def"]
            if not fn_def.called_from_handlers:
                continue
            if (entry["file"], fn_def.name) in seen_fn_keys:
                continue
            seen_fn_keys.add((entry["file"], fn_def.name))
            fn_obj = getattr(entry["mod"], fn_def.name, None)
            if not callable(fn_obj):
                continue
            built = self._inspect_function(
                fn_obj=fn_obj,
                fn_def=fn_def,
                kind="rpc",
                file_path=entry["file"],
                endpoint=None,
            )
            if built is not None:
                register_item(
                    built,
                    {"fn": fn_obj, "fn_def": fn_def, "meta": built},
                )

        # 3. Admin-only plain .lynpy functions (not endpoints and not called from browser JSX, explicitly @admin)
        named: dict[str, set[str]] = {}
        for entry in self.project.all_functions():
            if getattr(getattr(entry["mod"], entry["fn_def"].name, None), "_lyn_admin", None) is not None:
                named.setdefault(entry["fn_def"].name, set()).add(entry["file"])
        for entry in self.project.all_functions():
            fn_def = entry["fn_def"]
            if (entry["file"], fn_def.name) in seen_fn_keys:
                continue
            seen_fn_keys.add((entry["file"], fn_def.name))
            fn_obj = getattr(entry["mod"], fn_def.name, None)
            if not callable(fn_obj):
                continue
            if getattr(fn_obj, "_lyn_admin", None) is None:
                continue
            built = self._inspect_function(
                fn_obj=fn_obj,
                fn_def=fn_def,
                kind="admin_rpc",
                file_path=entry["file"],
                endpoint=None,
                # Of functions with one name in several files, each has its file's in its id
                in_file=len(named[fn_def.name]) > 1,
            )
            if built is not None:
                register_item(
                    built,
                    {"fn": fn_obj, "fn_def": fn_def, "meta": built},
                )

        # 4. Programmatically registered handlers via Admin.register(...)
        for reg_id, reg_entry in Admin.registered().items():
            handler = reg_entry["handler"]
            meta: Admin = reg_entry["meta"]
            src = self._callable_source(handler)
            item = self._build_item(
                item_id=f"registered:{reg_id}",
                kind="admin_rpc",
                fn_name=reg_id,
                fn_obj=handler,
                fn_def=None,
                admin_meta=meta,
                endpoint=None,
                source=src,
                discovery="registered",
            )
            register_item(item, {"fn": handler, "fn_def": None, "meta": item})

        # Sort items within groups
        items.sort(key=lambda it: (int(it["order"]), str(it["title"]).lower(), str(it["id"])))

        # Aggregate groups with metadata from Admin.group() and item groupOrder
        registered_groups = Admin.groups()
        group_map: dict[str, dict[str, Any]] = {}
        for item in items:
            key = str(item["group"]).lower()
            reg = registered_groups.get(key)
            if key not in group_map:
                name = reg["name"] if reg else item["group"]
                group_map[key] = {
                    "name": name,
                    "slug": "",
                    "icon": reg["icon"] if reg else "",
                    "order": reg["order"] if reg else (item["groupOrder"] if item["groupOrder"] is not None else item["order"]),
                    "description": reg["description"] if reg else "",
                    "count": 0,
                    "types": {},
                }
            else:
                if reg is None and item["groupOrder"] is not None and item["groupOrder"] < group_map[key]["order"]:
                    group_map[key]["order"] = item["groupOrder"]
            group_map[key]["count"] += 1
            t = item["type"]
            group_map[key]["types"][t] = group_map[key]["types"].get(t, 0) + 1

        groups = list(group_map.values())
        groups.sort(key=lambda g: (int(g["order"]), str(g["name"]).lower()))
        # Two groups never share a tab, and none takes the place of the console's own: "R&D" and "R D", or two names
        # without a Latin letter, would come to the same slug
        taken = {"overview", "rbac", "docs"}
        for group in groups:
            base = slug = self._slugify(group["name"])
            n = 1
            while slug in taken:
                n += 1
                slug = f"{base}-{n}"
            group["slug"] = slug
            taken.add(slug)
        for item in items:  # (each is its handler's `meta` too)
            item["groupSlug"] = group_map[str(item["group"]).lower()]["slug"]

        return {"groups": groups, "items": items, "handlers": handlers}

    def _inspect_function(
        self,
        *,
        fn_obj: Callable[..., Any],
        fn_def: Any,
        kind: str,
        file_path: str,
        endpoint: Any,
        in_file: bool = False,
    ) -> dict[str, Any] | None:
        adm: Admin | None = getattr(fn_obj, "_lyn_admin", None)
        method = (endpoint.methods[0] if endpoint and endpoint.methods else "POST") if endpoint is not None else "POST"
        item_id = f"endpoint:{method}:{endpoint.pattern}" if endpoint is not None else f"{kind}:{fn_def.name}"
        if in_file:
            item_id += ":" + self.project.rel_path(file_path).replace(os.sep, "/")
        source = f"{self.project.rel_path(file_path)}:{fn_def.line}"

        if adm is not None:
            if adm.hidden:
                return None
            return self._build_item(
                item_id=item_id,
                kind=kind,
                fn_name=fn_def.name,
                fn_obj=fn_obj,
                fn_def=fn_def,
                admin_meta=adm,
                endpoint=endpoint,
                source=source,
                discovery="attribute",
            )

        if not self.include_all and not (self.auto_discover and self._matches_admin_convention(fn_def, file_path, endpoint)):
            return None

        inferred = self._infer_admin_meta(fn_obj, fn_def, file_path, endpoint)
        return self._build_item(
            item_id=item_id,
            kind=kind,
            fn_name=fn_def.name,
            fn_obj=fn_obj,
            fn_def=fn_def,
            admin_meta=inferred,
            endpoint=endpoint,
            source=source,
            discovery="all" if self.include_all else "convention",
        )

    def _matches_admin_convention(self, fn_def: Any, file_path: str, endpoint: Any) -> bool:
        if endpoint is not None:
            p = str(endpoint.pattern).lower()
            if p == "/admin" or p.startswith("/admin/") or p == "/api/admin" or p.startswith("/api/admin/") or "/admin/" in p:
                return True
        short = str(fn_def.name).lower()
        # (from the project's folder on: an app may itself be in a folder called admin)
        norm_file = "/" + self.project.rel_path(str(file_path)).replace("\\", "/").lower()
        if short.startswith("admin_") or "/admin/" in norm_file:
            return True
        auth_ann = getattr(fn_def, "auth", None)
        if auth_ann is not None and auth_ann.ability and "admin" in str(auth_ann.ability).lower():
            return True
        return False

    def _infer_admin_meta(self, fn_obj: Callable[..., Any], fn_def: Any, file_path: str, endpoint: Any) -> Admin:
        short = str(fn_def.name)
        group = "General"
        if endpoint is not None:
            segs = [
                s
                for s in str(endpoint.pattern).strip("/").split("/")
                if s and not s.startswith("{") and not s.startswith(":")
            ]
            while segs and segs[0].lower() in ("api", "admin"):
                segs.pop(0)
            if segs:
                group = self._humanize(segs[0])
        else:
            parent_dir = os.path.basename(os.path.dirname(file_path))
            if parent_dir and parent_dir.lower() not in ("ui", "api", "actions", "admin", "pages"):
                group = self._humanize(parent_dir)

        lower = short.lower()
        method = endpoint.methods[0] if (endpoint is not None and endpoint.methods) else "POST"
        sig = inspect.signature(fn_obj)
        has_params = False
        has_upload_param = False
        for p in sig.parameters.values():
            if self._is_upload_param(p):
                has_upload_param = True
            if not self._is_request_param(p):
                has_params = True

        ep_path_low = str(endpoint.pattern).lower() if endpoint is not None else ""
        if (has_upload_param and re.search(r"(import|csv|bulk)", f"{lower} {ep_path_low}")) or re.match(
            r"^(import_|csv_import|bulk_import)", lower
        ):
            panel_type = Admin.IMPORT
        elif re.search(r"(stats|metrics|kpi|summary|overview|counts)", lower):
            panel_type = Admin.STATS
        elif re.search(r"(audit|log|logs|activity|activities|events|feed|history)", lower):
            panel_type = Admin.LOG
        elif re.search(r"(chart|breakdown|series|trend|distribution)", lower):
            panel_type = Admin.CHART
        elif re.search(r"(health|status|info|config|detail|inspect|get_|show_)", lower):
            panel_type = Admin.DETAIL
        elif method == "GET" or re.match(r"^(list_|all_|search_|find_|browse_|fetch_)", lower):
            panel_type = Admin.TABLE
        elif method == "DELETE" or re.match(
            r"^(delete_|remove_|purge_|prune_|clear_|reset_|flush_|run_|trigger_|dispatch_|revoke_|suspend_|ban_)",
            lower,
        ):
            panel_type = Admin.ACTION
        else:
            panel_type = Admin.FORM if has_params else Admin.ACTION

        danger = method == "DELETE" or bool(
            re.search(r"(delete|remove|purge|prune|flush|revoke|reset|drop|destroy|ban|suspend)", lower)
        )
        title = self._humanize(short)
        return Admin(
            group=group,
            type=panel_type,
            title=title,
            danger=danger,
            confirm=f"Are you sure you want to run {title}?" if danger else None,
        )

    def _build_item(
        self,
        *,
        item_id: str,
        kind: str,
        fn_name: str,
        fn_obj: Callable[..., Any],
        fn_def: Any,
        admin_meta: Admin,
        endpoint: Any,
        source: str,
        discovery: str,
    ) -> dict[str, Any]:
        title = admin_meta.title.strip() if admin_meta.title and admin_meta.title.strip() else self._humanize(fn_name)
        description = admin_meta.description.strip() if admin_meta.description.strip() else self._doc_summary(fn_obj)

        placeholders = list(endpoint.param_names) if endpoint is not None else []
        params = self._extract_params(fn_obj, fn_def, admin_meta.fields, placeholders, endpoint)
        has_upload = any(p["input"] == "file" for p in params)
        has_required = any(p["required"] and (p["default"] is None or p["default"] == "") for p in params)
        # Only what is read is loaded by itself, and again by Refresh: never a form that was sent by hand
        auto_load = Admin.default_auto_load(admin_meta.type) and (
            admin_meta.auto_load if admin_meta.auto_load is not None else not has_required
        )

        # Extract ability: explicit @admin(ability=...) > @auth(ability) > first enforced @permission(key)
        auth_ability = admin_meta.ability
        if auth_ability is None and fn_def is not None:
            auth_ann = getattr(fn_def, "auth", None)
            if auth_ann is not None and auth_ann.ability:
                auth_ability = str(auth_ann.ability)
        if auth_ability is None:
            perms = list(getattr(fn_obj, "_lyn_permissions", []) or [])
            for pm in perms:
                if getattr(pm, "enforce", True):
                    auth_ability = pm.key
                    break

        default_submit = {
            Admin.TABLE: "Load",
            Admin.LOG: "Load",
            Admin.STATS: "Fetch",
            Admin.CHART: "Fetch",
            Admin.DETAIL: "Fetch",
            Admin.FORM: "Submit",
            Admin.ACTION: "Run Action",
            Admin.IMPORT: "Import CSV",
        }.get(admin_meta.type, "Execute")

        method = endpoint.methods[0] if (endpoint is not None and endpoint.methods) else "POST"
        # (`/users/:id` is written /users/{id} for the page)
        path = re.sub(r"(?<=/):(\w+)(?=/|$)", r"{\1}", without_controls(endpoint.pattern)) if endpoint is not None else None

        attrs_desc: list[str] = []
        if admin_meta and not admin_meta.hidden:
            attrs_desc.append(f"@admin({admin_meta.group}:{admin_meta.type})")
        if fn_def is not None:
            if getattr(fn_def, "auth", None) is not None:
                ab = fn_def.auth.ability
                attrs_desc.append(f"@auth({ab!r})" if ab else "@auth")
            if getattr(fn_def, "rate_limit", None) is not None:
                rl = fn_def.rate_limit
                attrs_desc.append(f"@rate_limit({rl.max}/{rl.per}s)")
        for pm in getattr(fn_obj, "_lyn_permissions", []) or []:
            attrs_desc.append(f"@permission({pm.key!r})")

        return {
            "id": item_id,
            "kind": kind,
            "group": admin_meta.group,
            "groupSlug": self._slugify(admin_meta.group),
            "groupOrder": admin_meta.group_order,
            "type": admin_meta.type,
            "title": title,
            "description": description,
            "icon": admin_meta.icon,
            "order": admin_meta.order,
            "ability": auth_ability,
            "method": method,
            "path": path,
            "fn": fn_name,
            "placeholders": placeholders,
            "hasUpload": has_upload,
            "params": params,
            "columns": list(admin_meta.columns),
            "attributes": attrs_desc,
            "source": source,
            "confirm": admin_meta.confirm,
            "danger": admin_meta.danger,
            "autoLoad": auto_load,
            "submitLabel": admin_meta.submit_label.strip() if admin_meta.submit_label and admin_meta.submit_label.strip() else default_submit,
            "discovery": discovery,
        }

    @classmethod
    def _extract_params(
        cls,
        fn_obj: Callable[..., Any],
        fn_def: Any,
        field_overrides: dict[str, dict[str, Any]],
        placeholders: list[str],
        endpoint: Any,
    ) -> list[dict[str, Any]]:
        sig = inspect.signature(fn_obj)
        from_path = set(placeholders)
        ann_by_name: dict[str, str] = {}
        if fn_def is not None:
            for pd in fn_def.params:
                if pd.annotation:
                    ann_by_name[pd.name] = str(pd.annotation)

        takes_body = endpoint is not None and any(m in ("POST", "PUT", "PATCH") for m in endpoint.methods)
        out: list[dict[str, Any]] = []
        for pname, param in sig.parameters.items():
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if cls._is_request_param(param, ann_by_name.get(pname)):
                continue

            py_type, nullable = cls._param_type_info(param, ann_by_name.get(pname))
            optional = param.default is not inspect.Parameter.empty
            default_val: Any = None
            if optional:
                raw_def = param.default
                if raw_def is None or isinstance(raw_def, (bool, int, float, str, list, dict)):
                    default_val = raw_def

            override = field_overrides.get(pname) or {}
            is_upload = cls._is_upload_param(param, ann_by_name.get(pname))
            if isinstance(override.get("type"), str):
                inp_type = override["type"].strip().lower()
            elif is_upload:
                inp_type = "file"
            else:
                inp_type = cls._infer_input_type(pname, py_type)

            source = "arg"
            if endpoint is not None:
                if pname in from_path:
                    source = "path"
                elif is_upload:
                    source = "file"
                elif takes_body:
                    source = "body"
                else:
                    source = "query"

            options: list[dict[str, str]] = []
            raw_opts = override.get("options")
            if isinstance(raw_opts, dict):
                for k, v in raw_opts.items():
                    options.append({"value": str(k), "label": str(v)})
                if "type" not in override:
                    inp_type = "select"
            elif isinstance(raw_opts, (list, tuple)):
                for opt in raw_opts:
                    if isinstance(opt, dict) and "value" in opt:
                        options.append({"value": str(opt["value"]), "label": str(opt.get("label", opt["value"]))})
                    else:
                        options.append({"value": str(opt), "label": str(opt)})
                if "type" not in override:
                    inp_type = "select"

            out.append(
                {
                    "name": pname,
                    "label": str(override["label"]) if isinstance(override.get("label"), str) else cls._humanize(pname),
                    "pyType": py_type,
                    "valueType": _VALUE_TYPES.get(py_type, "mixed"),
                    "input": inp_type,
                    "source": source,
                    "required": bool(override["required"]) if "required" in override else (not optional and not nullable),
                    "nullable": nullable,
                    "default": override["default"] if "default" in override else default_val,
                    "placeholder": str(override.get("placeholder") or ""),
                    "help": str(override.get("help") or ""),
                    "options": options,
                    "min": override.get("min"),
                    "max": override.get("max"),
                    "step": override.get("step", "1" if py_type == "int" else ("any" if py_type == "float" else None)),
                    "rows": int(override.get("rows", 3)),
                }
            )
        return out

    # -------------------------------------------------------------------------
    # API Dispatchers

    def _handle_api(self, action: str, request: Request) -> Response:
        try:
            if action == "schema":
                return self._api_schema(request)
            if action == "docs":
                if request.method != "GET":
                    return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "GET"})
                return Response.json({"ok": True, **admin_docs()})
            if action == "invoke":
                return self._api_invoke(request)
            if action == "rbac":
                return self._api_rbac_state(request)
            if action == "rbac/permissions":
                return self._api_rbac_permissions(request)
            if action == "rbac/roles":
                return self._api_rbac_roles(request)
            if action == "rbac/groups":
                return self._api_rbac_groups(request)
            if action == "rbac/inspect":
                return self._api_rbac_inspect(request)
            return Response.json({"ok": False, "error": "Unknown admin API endpoint"}, status=404)
        except _AccountsUnreachable as exc:
            return self._unexpected(request, exc.__cause__)  # (whoever asks this is let in already)
        except RpcError as exc:
            return Response.json({"ok": False, "error": _masking.message(exc)}, status=exc.status)
        except ValueError as exc:
            return Response.json({"ok": False, "error": _masking.message(exc)}, status=422)

    def _rbac_access(self, request: Request) -> _RbacAccess:
        """What the caller may do in Access Control; raises AuthError 403 without the right to open it.

        Entering the console is not enough: a support account let in by `ability="support.console"` could give
        itself the `*` role.
        """
        user = self._active_admin_user(request)
        if user is None:
            # The app's own guard let in somebody it doesn't name, or the developer is on their own machine.
            full = self.guard is not None or self.allow_loopback_dev
        else:
            full = (
                self._is_console_admin(user)
                or (self.allow_loopback_dev and not self._should_require_login())
                # `authenticate` vouches for its users when it doesn't tell them apart by role.
                or (self.authenticate is not None and self.ability is None and self.guard is None and not user.get("role"))
            )
        access = _RbacAccess(user, full)
        if not full and not user_can(user, self.RBAC_ABILITY):
            raise AuthError(f"Access Control needs an admin role or the '{self.RBAC_ABILITY}' permission", 403)
        return access

    def _api_rbac_state(self, request: Request) -> Response:
        if request.method != "GET":
            return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "GET"})
        if self.project.config.hot_reload:
            self.project.refresh()
        self.project.boot()
        self._rbac_access(request)
        db_available = Db.has_connection()  # (its tables may be missing: the first change makes them)
        perms = Permissions.discover_in_project(self.project)
        roles = Permissions.list_roles() if db_available else []
        groups = Permissions.list_user_groups() if db_available else []
        users = self._rbac_users()
        return Response.json(
            {
                "ok": True,
                "dbAvailable": db_available,
                "permissions": perms,
                "roles": roles,
                "groups": groups,
                "users": users,
            }
        )

    def _api_rbac_permissions(self, request: Request) -> Response:
        self.project.boot()
        access = self._rbac_access(request)
        if request.method == "POST":
            body = request.json
            if not isinstance(body, dict):
                return Response.json({"ok": False, "error": "JSON payload required"}, status=400)
            saved = Permissions.save_custom_permission(
                key=_text(body, "key"),
                label=_text(body, "label"),
                category=_text(body, "category"),
                description=_text(body, "description"),
            )
            return Response.json({"ok": True, "permission": saved})
        if request.method == "DELETE":
            body = request.json
            key = _text(body, "key") if isinstance(body, dict) else str(request.query.get("key") or "")
            if not key.strip():
                return Response.json({"ok": False, "error": "Permission key is required"}, status=400)
            access.require([key])  # this takes the key away from every role
            deleted = Permissions.delete_custom_permission(key)
            return Response.json({"ok": True, "deleted": deleted})
        return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "POST, DELETE"})

    def _api_rbac_roles(self, request: Request) -> Response:
        self.project.boot()
        access = self._rbac_access(request)
        if request.method == "POST":
            body = request.json
            if not isinstance(body, dict):
                return Response.json({"ok": False, "error": "JSON payload required"}, status=400)
            rid = _row_id(body.get("id"), "id") if body.get("id") not in (None, "", 0) else None
            name = _text(body, "name")
            slug = _text(body, "slug") or None
            description = _text(body, "description")
            perms = _list(body, "permissions", (str,))
            access.require(perms)
            if rid is not None:
                access.require_role(rid)

            role = (
                Permissions.update_role(rid, name, description, perms, slug)
                if rid is not None
                else Permissions.create_role(name, slug, description, perms)
            )
            return Response.json({"ok": True, "role": role})
        if request.method == "DELETE":
            body = request.json
            raw_id = body.get("id") if isinstance(body, dict) else request.query.get("id")
            try:
                rid = _row_id(raw_id, "id")
            except ValueError:
                return Response.json({"ok": False, "error": "Role id is required"}, status=400)
            access.require_role(rid)
            return Response.json({"ok": True, "deleted": Permissions.delete_role(rid)})
        return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "POST, DELETE"})

    def _api_rbac_groups(self, request: Request) -> Response:
        self.project.boot()
        access = self._rbac_access(request)
        if request.method == "POST":
            body = request.json
            if not isinstance(body, dict):
                return Response.json({"ok": False, "error": "JSON payload required"}, status=400)
            gid = _row_id(body.get("id"), "id") if body.get("id") not in (None, "", 0) else None
            name = _text(body, "name")
            slug = _text(body, "slug") or None
            description = _text(body, "description")
            role_ids = [_row_id(x, "roleIds") for x in _list(body, "roleIds", (int, str))]
            member_ids = [str(x) for x in _list(body, "memberIds", (int, str))]
            for role_id in role_ids:
                access.require_role(role_id)
            if gid is not None:
                access.require_group(gid)

            group = (
                Permissions.update_user_group(gid, name, description, role_ids, member_ids, slug)
                if gid is not None
                else Permissions.create_user_group(name, slug, description, role_ids, member_ids)
            )
            return Response.json({"ok": True, "group": group})
        if request.method == "DELETE":
            body = request.json
            raw_id = body.get("id") if isinstance(body, dict) else request.query.get("id")
            try:
                gid = _row_id(raw_id, "id")
            except ValueError:
                return Response.json({"ok": False, "error": "User group id is required"}, status=400)
            access.require_group(gid)
            return Response.json({"ok": True, "deleted": Permissions.delete_user_group(gid)})
        return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "POST, DELETE"})

    def _api_rbac_inspect(self, request: Request) -> Response:
        if request.method != "GET":
            return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "GET"})
        self.project.boot()
        self._rbac_access(request)
        user_id = str(request.query.get("userId") or "").strip()
        if not user_id:
            return Response.json({"ok": False, "error": "Specify userId"}, status=400)
        info = Permissions.inspect_user(user_id)
        # (An app may keep its users elsewhere: then those that have groups or roles here are the known ones)
        known = Auth.account(user_id) is not None if self._has_db_users_table() else bool(info["groups"] or info["roles"])
        if not known:
            return Response.json({"ok": False, "error": "No such user"}, status=404)
        check_key = str(request.query.get("check") or "").strip()
        if check_key:
            info["check"] = {
                "key": check_key,
                "allowed": Permissions.allowed(check_key, info["user"]),
            }
        # The row may hold anything (API tokens, TOTP secrets, reset codes): the inspector shows who it is, no more.
        info["user"] = self._normalize_user(info["user"])
        return Response.json({"ok": True, **info})

    @staticmethod
    def _rbac_users() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in Auth.impersonatable_accounts(200):
            uid = str(Auth.id_of(row) if Auth.id_of(row) is not None else "")
            out.append(
                {
                    "id": uid,
                    "name": str(row.get("name") or row.get("email") or f"#{uid}"),
                    "email": str(row.get("email") or ""),
                    "role": str(row.get("role") or ""),
                }
            )
        return out

    def _api_schema(self, request: Request) -> Response:
        user = self._user_if_known(request)
        filter_by_user = self.ability is not None or self.guard is not None
        discovered = self.discover(filter_by_current_user=filter_by_user, user=user)
        items = discovered["items"]
        groups = discovered["groups"]

        by_type: dict[str, int] = {}
        endpoints_count = 0
        rpcs_count = 0
        admin_rpcs_count = 0
        for it in items:
            by_type[it["type"]] = by_type.get(it["type"], 0) + 1
            if it["kind"] == "endpoint":
                endpoints_count += 1
            elif it["kind"] == "rpc":
                rpcs_count += 1
            else:
                admin_rpcs_count += 1

        permissions_count = roles_count = groups_count = 0
        try:  # (whoever signs in without the database still gets to the tools that work)
            permissions_count = len(Permissions.discover_in_project(self.project))
            if Permissions.has_tables():
                roles_count, groups_count = len(Permissions.list_roles()), len(Permissions.list_user_groups())
        except Exception as exc:
            log.warning("The permissions can't be read: %s", _masking.message(exc))

        studio_val = self.studio_url() if callable(self.studio_url) else self.studio_url
        guarded = (
            self.guard is not None
            or self.ability is not None
            or self.authenticate is not None
            or self.has_env_credentials()
        )
        return Response.json(
            {
                "ok": True,
                "title": self.title,
                "prefix": self.prefix,
                "rpcPath": self.rpc_path,
                "studioUrl": shown_address(studio_val),
                "mode": "guarded" if guarded else "dev-loopback",
                "loggedIn": user is not None,
                "loginAvailable": self._login_available(),
                "user": user,
                "framework": framework(self.project.config.extension),
                "features": list(ADMIN_FEATURES),
                "text": admin_text(),
                "pythonVersion": platform.python_version(),
                "rbacSummary": {
                    "permissions": permissions_count,
                    "roles": roles_count,
                    "groups": groups_count,
                },
                "counts": {
                    "total": len(items),
                    "groups": len(groups),
                    "endpoints": endpoints_count,
                    "rpcs": rpcs_count,
                    "adminRpcs": admin_rpcs_count,
                    "byType": by_type,
                },
                "groups": groups,
                "items": items,
            }
        )

    def _api_invoke(self, request: Request) -> Response:
        if request.method != "POST":
            return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "POST"})
        payload = request.json
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str) or not payload["id"].strip():
            return Response.json({"ok": False, "error": "Specify an admin item id"}, status=400)
        item_id = payload["id"].strip()
        args = payload.get("args") if isinstance(payload.get("args"), dict) else {}

        user = self._user_if_known(request)
        discovered = self.discover(filter_by_current_user=False, user=user)
        target = discovered["handlers"].get(item_id)
        if target is None:
            return Response.json({"ok": False, "error": f"Unknown admin action '{item_id}'"}, status=404)

        meta = target["meta"]
        if not self._can_user_access_item(meta, user):
            return Response.json({"ok": False, "error": "Forbidden"}, status=403)

        fn_obj = target["fn"]
        fn_def = target["fn_def"]

        t0 = time.perf_counter()
        tok = Auth.push_request_user(user)
        try:
            # The app's guard on every server function (Config.rpc_guard) holds for calls from here too.
            rpc_guard = self.project.server_registry.guard
            if meta["kind"] != "endpoint" and rpc_guard is not None and not rpc_guard(meta["fn"], args, request, user):
                raise AuthError("Forbidden", 403)
            guards = fn_def if fn_def is not None else declared_guards(fn_obj, item_id)
            check_auth(guards, user)
            check_permissions(guards, user, fn=fn_obj)
            if guards.rate_limit is not None:
                self.project.server_registry.rate_limiter.hit(f"admin:{guards.name}", guards.rate_limit, request)

            bound_kwargs = self._bind_invoke_args(fn_obj, fn_def, args, request)
            result = fn_obj(**bound_kwargs)
            ms = round((time.perf_counter() - t0) * 1000.0, 2)

            if isinstance(result, Response):
                try:
                    body_val: Any = json.loads(result.body_string)
                except Exception:
                    body_val = result.body_string
                return Response.json(
                    {
                        "ok": result.status < 400,
                        "status": result.status,
                        "result": body_val,
                        "durationMs": ms,
                    },
                    status=result.status if result.status >= 400 else 200,
                )

            return Response.json({"ok": True, "status": 200, "result": result, "durationMs": ms})
        except ValidationError as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return Response.json(
                {
                    "ok": False,
                    "status": 422,
                    "error": _masking.message(exc),
                    "errors": exc.errors,
                    "durationMs": ms,
                },
                status=422,
            )
        except RpcError as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            body: dict[str, Any] = {"ok": False, "status": exc.status, "error": _masking.message(exc), "durationMs": ms}
            if exc.data is not None:
                body["data"] = exc.data
            hdrs = {"retry-after": str(exc.retry_after)} if isinstance(exc, RateLimitError) else None
            return Response.json(body, status=exc.status, headers=hdrs)
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return self._unexpected(request, exc, status=500, durationMs=ms)
        finally:
            Auth.pop_request_user(tok)

    @classmethod
    def _bind_invoke_args(
        cls,
        fn_obj: Callable[..., Any],
        fn_def: Any,
        raw_args: dict[str, Any],
        request: Request,
    ) -> dict[str, Any]:
        sig = inspect.signature(fn_obj)
        ann_by_name = {p.name: str(p.annotation) for p in fn_def.params if p.annotation} if fn_def is not None else {}
        bound: dict[str, Any] = {}
        missing: list[str] = []

        for pname, param in sig.parameters.items():
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if cls._is_request_param(param, ann_by_name.get(pname)):
                bound[pname] = request
                continue
            if pname in raw_args:
                py_type, _ = cls._param_type_info(param, ann_by_name.get(pname))
                bound[pname] = cls._coerce_value(raw_args[pname], py_type, pname)
            elif param.default is inspect.Parameter.empty:
                missing.append(pname)

        if missing:
            raise RpcError(f"Missing required argument(s): {', '.join(missing)}", 400)
        return bound

    @staticmethod
    def _coerce_value(val: Any, py_type: str, pname: str) -> Any:
        if val is None:
            return None
        try:
            if py_type == "bool":
                if isinstance(val, bool):
                    return val
                if isinstance(val, str):
                    return val.strip().lower() in ("1", "true", "yes", "on")
                return bool(val)
            if py_type == "int" and not isinstance(val, bool):
                return int(val)
            if py_type == "float" and not isinstance(val, bool):
                return finite_float(val)
            if py_type == "str":
                return str(val)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RpcError(f"Invalid argument '{pname}': expected {py_type}", 400) from exc
        return val

    # -------------------------------------------------------------------------
    # Access Control & Built-in Login / Dev-Login / Logout

    def _can_user_access_item(self, item: dict[str, Any], user: Any) -> bool:
        ability = item.get("ability")
        if not isinstance(ability, str) or not ability:
            return True
        if self.ability is not None or self.guard is not None or user is not None:
            return user_can(user, ability) if user is not None else False
        return self.allow_loopback_dev

    def _access_error(self, request: Request, is_api: bool) -> Response | None:
        if self.guard is not None:
            if self.guard(request) is not True:
                if is_api:
                    return Response.json({"ok": False, "error": "Forbidden"}, status=403)
                return Response.html(
                    self._render_forbidden_html("Your request was rejected by the configured admin guard."),
                    status=403,
                )
            return None

        self.project.boot()
        Auth.clear_cache()

        needs_login = self._should_require_login()
        # (only asked for where it counts: an open console goes on while the accounts can't be read)
        admin_session = self._admin_session_user(request) if needs_login or self.ability is not None else None

        if self.ability is not None:
            active_user = admin_session or self._active_non_admin_user(request)
            if active_user is None:
                if not is_api and not self._expects_json(request):
                    if self.built_in_login:
                        return Response.html(self._render_login_html(request), status=200)
                    return Response.redirect(Auth.login_redirect(), status=302, allow_external=True)
                return Response.json({"ok": False, "error": "Unauthenticated"}, status=401)
            if not self._user_satisfies_ability(active_user, self.ability):
                if is_api:
                    return Response.json({"ok": False, "error": "Forbidden"}, status=403)
                return Response.html(
                    self._render_forbidden_html(f"Signed-in account lacks the required '{self.ability}' permission."),
                    status=403,
                )
            return None

        if needs_login:
            if admin_session is None:
                if not is_api and not self._expects_json(request):
                    if self.built_in_login:
                        return Response.html(self._render_login_html(request), status=200)
                    return Response.redirect(Auth.login_redirect(), status=302, allow_external=True)
                return Response.json({"ok": False, "error": "Unauthenticated"}, status=401)
            if self.authenticate is None and not self._is_console_admin(admin_session):
                if is_api:
                    return Response.json({"ok": False, "error": "Forbidden"}, status=403)
                return Response.html(self._render_forbidden_html("Signed-in account is not an administrator."), status=403)
            return None

        if self.allow_loopback_dev:
            return self._local_only_error(request)

        return Response.json({"ok": False, "error": "Forbidden"}, status=403)

    @staticmethod
    def _is_console_admin(user: Any) -> bool:
        """An administrator of the whole console: an admin role, the `admin` ability or the `*` permission."""
        if user is None:
            return False
        role = str(user.get("role") or "").strip().lower() if isinstance(user, dict) else ""
        return role in _ADMIN_ROLES or user_can(user, "admin") or user_can(user, "*")

    @staticmethod
    def _user_satisfies_ability(user: Any, ability: str) -> bool:
        if Auth.has_gate(ability):
            return Auth.can(ability, user=user)
        return user_can(user, ability)

    def _should_require_login(self) -> bool:
        if self.require_login is not None:
            return bool(self.require_login)
        if self.ability is not None or self.authenticate is not None or self.has_env_credentials():
            return True
        return self._has_db_users_table()

    def _has_auth_backend(self) -> bool:
        return self.authenticate is not None or self.has_env_credentials() or self._has_db_users_table()

    def _login_available(self) -> bool:
        try:
            return self._has_auth_backend()
        except _AccountsUnreachable:
            return False

    @staticmethod
    def _has_db_users_table() -> bool:
        with _accounts():
            return Db.has_connection() and Db.has_table(Auth.table_name())

    def made_by_console(self, request: Request) -> bool:
        """Whether the console's page makes this call of an endpoint or a server function. It says so in a header, or its
        address is the Referer: then the sign-in to the console counts."""
        if self._require_admin_call(request) is None:
            return True
        page = urlsplit(request.header("referer"))
        return (
            self.handles(page.path)
            and page.netloc.lower() == request.header("host").strip().lower()
            and request.header("sec-fetch-site").strip().lower() in ("", "same-origin")
            and request.header("sec-fetch-dest").strip().lower() in ("", "empty")  # (not a link that was followed)
        )

    def session_user(self, request: Request) -> dict[str, Any] | None:
        """Whoever is signed in to the console."""
        return self._admin_session_user(request)

    def _admin_session_user(self, request: Request) -> dict[str, Any] | None:
        tok = request.cookies.get(self.COOKIE_NAME)
        if not tok:
            return None
        return self.decode_session(tok, quick=self._is_local_dev_quick_login_allowed(request))

    def _active_non_admin_user(self, request: Request) -> dict[str, Any] | None:
        u = request.user
        if u is None and self.project.config.auth_resolver is not None:
            u = self.project.config.auth_resolver(request)
        if u is None:
            with _accounts():
                u = Auth.user_from_request(request) or Auth.user()
        return self._normalize_user(u)

    def _active_admin_user(self, request: Request) -> dict[str, Any] | None:
        sess = self._admin_session_user(request)
        if sess is not None:
            return sess
        return self._active_non_admin_user(request)

    def _user_if_known(self, request: Request) -> dict[str, Any] | None:
        """Who uses the console, for one that is let in already: nobody while the accounts can't be read. What asks for no
        account goes on then, as it is of use while the database is down, too; what does is refused."""
        try:
            return self._active_admin_user(request)
        except _AccountsUnreachable as exc:
            log.warning("The accounts of the app can't be read: %s", _masking.message(exc.__cause__))
            return None

    @staticmethod
    def _normalize_user(user: Any) -> dict[str, Any] | None:
        if isinstance(user, dict):
            return {
                "id": Auth.id_of(user),
                "name": user.get("name") or user.get("fullName") or user.get("email"),
                "email": user.get("email"),
                "role": user.get("role"),
            }
        if user is not None:
            return {
                "id": Auth.id_of(user),
                "name": getattr(user, "name", getattr(user, "email", None)),
                "email": getattr(user, "email", None),
                "role": getattr(user, "role", None),
            }
        return None

    def _api_login(self, request: Request) -> Response:
        if request.method != "POST":
            return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "POST"})

        payload = request.json
        if not isinstance(payload, dict):
            return Response.json({"ok": False, "error": "Send a JSON object"}, status=400)
        given = payload
        identity = self._typed(given.get("email")).strip() or self._typed(given.get("username")).strip()
        password = self._typed(given.get("password"))

        address = rate_limit_address(request.client_ip)
        bucket = f"lyn_admin_login:{address}"
        ok_rate, retry = self._login_limiter.attempt(bucket, 10, 60)
        # And per account: many addresses (a botnet) get no more guesses at one password than one does. An address
        # that has signed in to the account isn't held up by the others, so they can't lock its owner out.
        account = "lyn_admin_account:" + hashlib.sha256(identity.lower().encode("utf-8", "replace")).hexdigest()
        known = f"{account}:{address}"
        if ok_rate and identity and password and not self._login_limiter.is_known(known):
            ok_rate, retry = self._login_limiter.attempt(account, _ACCOUNT_ATTEMPTS, _ACCOUNT_WINDOW)
        if not ok_rate:
            return Response.json(
                {"ok": False, "error": f"Too many login attempts. Try again in {retry}s."},
                status=429,
                headers={"retry-after": str(retry)},
            )

        if not identity or not password:
            return Response.json({"ok": False, "error": "Email/username and password are required."}, status=422)

        self.project.boot()
        user: dict[str, Any] | None = None
        source: dict[str, Any] | None = None

        # 1. Custom authenticate callback
        if self.authenticate is not None:
            sig = inspect.signature(self.authenticate)
            positional = [
                p
                for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
            if has_varargs or len(positional) >= 3:
                res = self.authenticate(identity, password, request)
            else:
                res = self.authenticate(identity, password)
            if res is True:
                user = {"id": identity, "name": identity, "email": identity, "role": "admin"}
            elif isinstance(res, dict):
                user = self._normalize_user(res)
                if Auth.id_column() in res or "id" in res:
                    Auth.login(res)
        elif self.has_env_credentials():
            # 2. Environment credentials
            env_user = self._env_str("LYN_ADMIN_EMAIL") or self._env_str("LYN_ADMIN_USER") or "admin"
            env_hash = self._env_str("LYN_ADMIN_PASSWORD_HASH")
            env_pass = self._env_str("LYN_ADMIN_PASSWORD")
            user_ok = hmac.compare_digest(env_user.lower().encode("utf-8"), identity.lower().encode("utf-8"))
            pass_ok = False
            if env_hash is not None:
                pass_ok = Auth.verify_password(password, env_hash)
            elif env_pass is not None:
                pass_ok = hmac.compare_digest(env_pass.encode("utf-8"), password.encode("utf-8"))
            if user_ok and pass_ok:
                user = {"id": "env-admin", "name": env_user, "email": env_user, "role": "admin"}
                source = self._env_credential()
        elif self._has_db_users_table():
            # 3. Database users table via Auth
            table = Auth.table_name()
            row: dict[str, Any] | None = None
            with _accounts():
                cols = {str(c.get("name") or "").lower() for c in Db.columns(table)}
                if "email" in cols:
                    row = Db.table(table).where("email", identity.lower()).first()
                    if row is None and identity != identity.lower():
                        row = Db.table(table).where("email", identity).first()
                if row is None and "username" in cols:
                    row = Db.table(table).where("username", identity).first()

            stored_pw = self._stored_password(row) if row is not None else None
            if row is None or stored_pw is None:
                # Same cost as a real check, so the answer time doesn't tell which accounts exist.
                if AdminPanel._dummy_hash is None:
                    AdminPanel._dummy_hash = Auth.hash_password(secrets.token_hex(16))
                Auth.verify_password(password, AdminPanel._dummy_hash)
            elif Auth.verify_password(password, stored_pw):
                Auth.login(row)
                user = self._normalize_user(row)
                self._rehash_if_needed(table, row, password, stored_pw)
                source = self._db_credential(row)
        else:
            return Response.json(
                {
                    "ok": False,
                    "error": "No authentication backend configured. Connect a DB with a users table, set LYN_ADMIN_PASSWORD, or pass authenticate= to app.admin().",
                },
                status=400,
            )

        if user is None:
            return Response.json({"ok": False, "error": "Invalid email/username or password."}, status=401)

        Auth.clear_cache()
        if self.ability is not None and not self._user_satisfies_ability(user, self.ability):
            Auth.logout()
            return Response.json(
                {"ok": False, "error": f"Account does not have the required '{self.ability}' permission."},
                status=403,
            )

        if self.ability is None and self.guard is None and self.authenticate is None and not self._is_console_admin(user):
            # An account in the app's users table is not an administrator for having a password.
            Auth.logout()
            return Response.json(
                {"ok": False, "error": "This account is not an administrator (its role, or the 'admin' ability)."}, status=403
            )

        # The address's own count stays: signing in to one account must not buy more guesses at another.
        self._login_limiter.clear(account, _ACCOUNT_WINDOW)
        self._login_limiter.remember(known)
        token = self.encode_session(user, source=source)
        cookie = self.session_cookie(token, secure=request.is_secure or Env.is_production())
        return Response.json({"ok": True, "user": user}, status=200, headers={"set-cookie": cookie})

    @staticmethod
    def _typed(value: Any) -> str:
        """A sign-in field as text: "" for what nobody types (a list, null, a NUL)."""
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return ""
        return "" if "\x00" in str(value) else str(value)

    @staticmethod
    def _rehash_if_needed(table: str, row: dict[str, Any], password: str, stored_pw: str) -> None:
        """Stores a new hash when the stored one uses fewer iterations than today's default (best effort)."""
        if not Auth.needs_rehash(stored_pw):
            return
        id_col = Auth.id_column() if Auth.id_column() in row else "id"
        if row.get(id_col) is None:
            return
        for col in (Auth.password_column(), "password_hash", "password"):
            if row.get(col) == stored_pw:
                try:
                    Db.table(table).where(id_col, row[id_col]).update({col: Auth.hash_password(password)})
                except Exception:
                    log.warning("Lyn Admin could not rehash the password of %s=%r", id_col, row[id_col], exc_info=True)
                return

    def _api_logout(self, request: Request) -> Response:
        if request.method != "POST":
            return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "POST"})
        self.project.boot()
        self.revoke_session(request.cookies.get(self.COOKIE_NAME))
        Auth.logout()
        Auth.clear_cache()
        cookie = self.session_cookie("", secure=request.is_secure or Env.is_production(), clear=True)
        return Response.json({"ok": True}, status=200, headers={"set-cookie": cookie})

    def _api_dev_login(self, request: Request) -> Response:
        if request.method != "POST":
            return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "POST"})
        if not self._is_local_dev_quick_login_allowed(request):
            return Response.json(
                {"ok": False, "error": "Quick admin picker is only available on localhost in development"},
                status=403,
            )
        payload = request.json
        if not isinstance(payload, dict):
            return Response.json({"ok": False, "error": "Send a JSON object"}, status=400)
        target_id = str(payload["id"]) if payload.get("id") is not None else ""
        if not target_id:
            return Response.json({"ok": False, "error": "Specify an admin account id"}, status=422)

        self.project.boot()
        accounts = self._dev_admin_accounts(request)
        picked: dict[str, Any] | None = None
        for acc in accounts:
            if str(Auth.id_of(acc)) == target_id:
                picked = acc
                break
        if picked is None:
            return Response.json(
                {"ok": False, "error": "Admin account not found or does not have an admin role"},
                status=403,
            )

        source = self._db_credential(picked, dev=True)
        if source is None:  # deleted this moment: never a session without the quick sign-in's mark
            return Response.json({"ok": False, "error": "Admin account not found"}, status=403)
        Auth.login(picked)
        user = self._normalize_user(picked) or {"id": target_id, "role": "admin"}
        Auth.clear_cache()
        token = self.encode_session(user, source=source)
        cookie = self.session_cookie(token, secure=request.is_secure or Env.is_production())
        return Response.json({"ok": True, "user": user}, status=200, headers={"set-cookie": cookie})

    def _is_local_dev_quick_login_allowed(self, request: Request) -> bool:
        """Signing in without a password: only in the dev console that nothing else protects, for a browser on this
        machine that opened it as localhost. A tunnel to this machine is a loopback peer too, so a name that was
        merely allowed (LYN_ADMIN_HOSTS) doesn't do, and nothing may have forwarded the request."""
        return self._asks_for_this_computer(request) and self._is_developer(request)

    def _is_developer(self, request: Request) -> bool:
        if not self.allow_loopback_dev or Env.is_production():
            return False
        if self.guard is not None or self.ability is not None or self.authenticate is not None or self.has_env_credentials():
            return False
        return is_local_visitor(request)

    @staticmethod
    def _asks_for_this_computer(request: Request) -> bool:
        host = request.header("host")  # (every browser and tunnel sends one)
        return not host.strip() or is_local_host(host)

    def _dev_admin_accounts(self, request: Request) -> list[dict[str, Any]]:
        if not self._is_local_dev_quick_login_allowed(request):
            return []
        with _accounts():
            all_accs = Auth.impersonatable_accounts(500)
            if len(all_accs) == 500:  # (the first ones may all be customers)
                from .studio import with_id

                seen = {str(with_id(acc).get("id")) for acc in all_accs}
                more = Auth.impersonatable_accounts(50, sorted(_ADMIN_ROLES))
                all_accs += [acc for acc in more if str(with_id(acc).get("id")) not in seen]
        admins: list[dict[str, Any]] = []
        for acc in all_accs:
            if not isinstance(acc, dict):
                continue
            role = str(acc.get("role") or "").strip().lower()
            if role not in _ADMIN_ROLES:
                continue
            clean = dict(acc)
            clean.pop("password", None)
            clean.pop("password_hash", None)
            admins.append(clean)
        return admins[:50]

    # -------------------------------------------------------------------------
    # Security & Host Checks

    @staticmethod
    def _local_only_error(request: Request) -> Response | None:
        """The console of an app without a way to sign in is for the developer at this computer."""
        if is_local_visitor(request):
            return None
        error = "Lyn Admin is restricted to localhost in dev mode unless an ability, authenticator, or guard is configured"
        forwarded = remote_header(request.headers, through_server=request.through_server)
        if forwarded and is_loopback(request.remote_ip):
            error += f" (this request came through a proxy or tunnel, {forwarded})"
        return Response.json({"ok": False, "error": error}, status=403)

    def _require_admin_call(self, request: Request) -> Response | None:
        if request.header(self.HEADER) != "1":
            return Response.json({"ok": False, "error": f"Missing {self.HEADER} header"}, status=403)
        site = request.header("sec-fetch-site").strip().lower()
        if site and site not in ("same-origin", "none"):
            return Response.json({"ok": False, "error": "Cross-site requests to Lyn Admin are not allowed"}, status=403)
        origin = request.header("origin").strip()
        if origin and origin != "null":
            origin_host = self._host_of(origin)
            host = request.header("host").strip().lower()
            if origin_host is None or not host or origin_host != self._normalize_host(host, origin):
                return Response.json({"ok": False, "error": "Cross-origin requests to Lyn Admin are not allowed"}, status=403)
        return None

    def _host_error(self, request: Request) -> Response | None:
        allowed = self._allowed_host_names()
        guarded = self.guard is not None or self.ability is not None or self.authenticate is not None
        if not guarded and self.has_env_credentials():
            # A password in .env protects a deployed console under any name; it doesn't make the developer's own
            # server, with its passwordless Studio next door, one that answers to every name (DNS rebinding, tunnels)
            guarded = Env.is_production() or not self.project.config.hot_reload
        if guarded and not allowed:
            return None
        raw = request.header("host")
        if not raw.strip():
            return None
        name = host_name(raw)
        if name is not None and name in allowed:
            return None
        if name is not None and not guarded and (
            name == "localhost" or name.endswith(".localhost") or self._is_valid_ip(name)
        ):
            return None
        shown = name or raw.strip()
        return Response.json(
            {
                "ok": False,
                "error": f"Lyn Admin does not answer to Host '{shown}'. Add {self.HOSTS_ENV}={shown} or pass allowed_hosts to app.admin().",
            },
            status=403,
        )

    def _allowed_host_names(self) -> list[str]:
        raw_list = list(self.allowed_hosts)
        env_val = self._env_str(self.HOSTS_ENV)
        if env_val:
            raw_list.extend(env_val.split(","))
        names: list[str] = []
        for h in raw_list:
            nm = host_name(h)
            if nm and nm not in names:
                names.append(nm)
        return names

    @staticmethod
    def _with_security_headers(response: Response) -> Response:
        headers = dict(response.headers)
        headers.setdefault("cache-control", "no-store")
        headers.setdefault("x-content-type-options", "nosniff")
        headers.setdefault("x-frame-options", "DENY")
        headers.setdefault("content-security-policy", "frame-ancestors 'none'")
        headers.setdefault("cross-origin-resource-policy", "same-origin")
        # (what the page calls of the app is told by its address: made_by_console())
        headers.setdefault("referrer-policy", "same-origin")
        return Response(response.body_bytes, status=response.status, headers=headers)

    @staticmethod
    def _expects_json(request: Request) -> bool:
        acc = request.header("accept").lower()
        return "application/json" in acc or request.is_json

    @staticmethod
    def _env_str(key: str) -> str | None:
        v = Env.get(key) or os.environ.get(key)
        return v.strip() if isinstance(v, str) and v.strip() else None

    @staticmethod
    def _is_valid_ip(val: str) -> bool:
        try:
            ipaddress.ip_address(val)
            return True
        except ValueError:
            return False

    @staticmethod
    def _host_of(origin: str) -> str | None:
        try:
            parts = urlsplit(origin)
        except ValueError:
            return None
        if not parts.hostname:
            return None
        host = parts.hostname.lower()
        scheme = (parts.scheme or "http").lower()
        try:
            port = parts.port or (443 if scheme == "https" else 80)
        except ValueError:
            return None
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"

    @staticmethod
    def _normalize_host(host: str, origin: str) -> str:
        if re.search(r":\d+$", host) and not host.startswith("["):
            return host
        if host.startswith("[") and re.search(r"\]:\d+$", host):
            return host
        scheme = (urlsplit(origin).scheme or "http").lower()
        return f"{host}:{443 if scheme == 'https' else 80}"

    # -------------------------------------------------------------------------
    # Reflection Helpers

    def _callable_source(self, fn: Callable[..., Any]) -> str:
        try:
            src_file = inspect.getsourcefile(fn) or ""
            _, line = inspect.getsourcelines(fn)
        except (OSError, TypeError):
            src_file = ""
            line = 0
        if not src_file:
            return ""
        rel = self.project.rel_path(src_file)
        return f"{rel}:{line}" if line > 0 else rel

    @staticmethod
    def _is_request_param(param: inspect.Parameter, ann_str: str | None = None) -> bool:
        if param.name in ("request", "req"):
            return True
        ann = param.annotation
        if ann is Request:
            return True
        text = ann_str or (str(ann) if ann is not inspect.Parameter.empty else "")
        return bool(re.search(r"\bRequest\b", text))

    @staticmethod
    def _is_upload_param(param: inspect.Parameter, ann_str: str | None = None) -> bool:
        ann = param.annotation
        if ann is UploadedFile:
            return True
        text = ann_str or (str(ann) if ann is not inspect.Parameter.empty else "")
        if re.search(r"\bUploadedFile\b", text):
            return True
        return param.name in ("file", "upload") and not text

    @staticmethod
    def _param_type_info(param: inspect.Parameter, ann_str: str | None = None) -> tuple[str, bool]:
        ann = param.annotation
        raw = ann_str
        if raw is None:
            if ann is inspect.Parameter.empty:
                raw = ""
            elif isinstance(ann, type):
                raw = ann.__name__
            else:
                raw = str(ann)
        raw = raw.strip()
        nullable = "None" in raw or "Optional" in raw or param.default is None
        clean = re.sub(r"\|\s*None|None\s*\||Optional\[|\]", "", raw).strip()
        if clean in ("bool", "int", "float", "str", "list", "dict"):
            return clean, nullable
        if clean.startswith(("list[", "tuple[", "set[")):
            return "list", nullable
        if clean.startswith("dict["):
            return "dict", nullable
        if param.default is not inspect.Parameter.empty and param.default is not None:
            if isinstance(param.default, bool):
                return "bool", nullable
            if isinstance(param.default, int):
                return "int", nullable
            if isinstance(param.default, float):
                return "float", nullable
            if isinstance(param.default, (list, dict)):
                return "list" if isinstance(param.default, list) else "dict", nullable
            if isinstance(param.default, str):
                return "str", nullable
        return (clean or "Any"), nullable

    @staticmethod
    def _infer_input_type(name: str, py_type: str) -> str:
        if py_type == "bool":
            return "checkbox"
        if py_type in ("int", "float"):
            return "number"
        if py_type in ("list", "dict"):
            return "json"
        low = name.lower()
        if re.search(r"(password|passwd|secret|token)", low):
            return "password"
        if "email" in low:
            return "email"
        if re.search(r"(^date$|_date$|due_date|start_date|end_date)", low):
            return "date"
        if re.search(r"(^url$|_url$|website|endpoint|webhook)", low):
            return "url"
        if re.search(r"(body|content|description|notes|bio|message|reason|sql|json|payload|markdown|html)", low):
            return "textarea"
        return "text"

    @staticmethod
    def _humanize(text: str) -> str:
        clean = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(text))
        clean = re.sub(r"[_.-]+", " ", clean)
        clean = re.sub(r"\s+", " ", clean).strip()
        return " ".join(w.capitalize() for w in clean.split())

    @staticmethod
    def _slugify(text: str) -> str:
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", str(text)).strip("-").lower()
        return slug or "general"

    @staticmethod
    def _doc_summary(fn: Callable[..., Any]) -> str:
        doc = inspect.getdoc(fn) or ""
        for line in doc.splitlines():
            clean = line.strip()
            if clean:
                return clean
        return ""

    # -------------------------------------------------------------------------
    # HTML Views (Studio-Matched Theme, SVG-Only Icons, Fixed Bottom Docs Dock)

    # The pages are lyn/devui/admin*.html, the same files in every Lyn port (docs/studio-api.md); only the
    # placeholders are filled in, in one pass.

    def _page_vars(self) -> dict[str, str]:
        return {
            "__BASE_JSON__": json_for_script(self.prefix),
            "__ADMIN_TITLE__": _html.escape(self.title, quote=True),
            "__ADMIN_PREFIX__": _html.escape(self.prefix, quote=True),
        }

    def _render_html(self) -> str:
        return fill(read_ui_file("admin.html"), self._page_vars())

    def _render_login_html(self, request: Request | None = None) -> str:
        studio_val = self.studio_url() if callable(self.studio_url) else self.studio_url
        accounts = []
        for acc in self._dev_admin_accounts(request) if request is not None else []:
            accounts.append(
                {
                    "id": str(Auth.id_of(acc)),
                    "name": str(acc["name"]) if acc.get("name") is not None else None,
                    "email": str(acc["email"]) if acc.get("email") is not None else None,
                    "role": str(acc["role"]) if acc.get("role") is not None else None,
                }
            )
        login = {"studioUrl": shown_address(studio_val), "devAccounts": accounts}
        if request is not None and not self._asks_for_this_computer(request) and self._is_developer(request) and self._has_db_users_table():
            login["openAtLocalhost"] = True  # at a name such as myapp.test: the page says where the quick sign-in is
        return fill(read_ui_file("admin-login.html"), {**self._page_vars(), "__LOGIN_JSON__": json_for_script(login)})

    def _render_forbidden_html(self, reason: str) -> str:
        return fill(read_ui_file("admin-forbidden.html"), {**self._page_vars(), "__REASON__": _html.escape(reason, quote=True)})


__all__ = ["AdminPanel"]
