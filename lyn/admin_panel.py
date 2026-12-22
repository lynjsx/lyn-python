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
from typing import Any, Callable
from urllib.parse import urlsplit

from ._net import host_name, is_local_host, is_local_visitor, is_loopback, rate_limit_address, remote_header
from .admin import Admin
from .auth import Auth
from .cache import Cache
from .db import Db
from .env import Env
from .errors import AuthError, LynError, RateLimitError, RpcError, ValidationError
from .http.request import Request
from .http.response import Response
from .http.uploaded_file import UploadedFile
from .permissions import Permissions
from .runtime.server_registry import check_auth, check_permissions, declared_guards, finite_float, user_can

_ADMIN_ROLES = frozenset({"admin", "super", "superadmin", "super_admin", "owner"})
log = logging.getLogger("lyn")


class _LoginLimiter:
    """Sliding-window brute-force limiter for `/_lyn/admin/api/login`: 10 tries a minute from one address, and 30 in
    15 minutes on one account from all addresses together. At most MAX_KEYS of them are tracked: idle ones are
    dropped first, then the oldest."""

    MAX_KEYS = 10_000

    def __init__(self) -> None:
        self._buckets: dict[str, list[float]] = {}
        self._windows: dict[str, float] = {}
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

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._windows.clear()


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
            raise AuthError(f"Role #{role_id} not found", 403)
        self.require(role["permissions"])

    def require_group(self, group_id: int) -> None:
        if self.full:
            return
        group = Permissions.get_user_group(group_id)
        if group is None:
            raise AuthError(f"User group #{group_id} not found", 403)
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
        except LynError:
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
        if source.get("kind") != "db" or (source.get("dev") and not quick):
            return None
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

    def handle(self, request: Request, raw_peer: str | None = None) -> Response:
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
            refused = self._local_only_error(request, raw_peer)
            if refused is not None:
                return self._with_security_headers(refused)

        # Built-in login page and auth endpoints (accessible before admin session exists)
        if sub == "/login":
            if request.method not in ("GET", "HEAD"):
                return self._with_security_headers(
                    Response.json({"error": "Method Not Allowed"}, status=405, headers={"allow": "GET, HEAD"})
                )
            self.project.boot()
            html = "" if request.method == "HEAD" else self._render_login_html(request, raw_peer)
            return self._with_security_headers(Response.html(html, status=200))

        if sub in ("/api/login", "/api/logout", "/api/dev-login"):
            call_err = self._require_admin_call(request)
            if call_err is not None:
                return self._with_security_headers(call_err)
            if sub == "/api/login":
                return self._with_security_headers(self._api_login(request))
            if sub == "/api/dev-login":
                return self._with_security_headers(self._api_dev_login(request, raw_peer))
            return self._with_security_headers(self._api_logout(request))

        refused = self._access_error(request, is_api, raw_peer)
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
                    "slug": self._slugify(name),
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

        return {"groups": groups, "items": items, "handlers": handlers}

    def _inspect_function(
        self,
        *,
        fn_obj: Callable[..., Any],
        fn_def: Any,
        kind: str,
        file_path: str,
        endpoint: Any,
    ) -> dict[str, Any] | None:
        adm: Admin | None = getattr(fn_obj, "_lyn_admin", None)
        method = (endpoint.methods[0] if endpoint and endpoint.methods else "POST") if endpoint is not None else "POST"
        item_id = f"endpoint:{method}:{endpoint.pattern}" if endpoint is not None else f"{kind}:{fn_def.name}"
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
        norm_file = str(file_path).replace("\\", "/").lower()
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
        auto_load = (
            admin_meta.auto_load
            if admin_meta.auto_load is not None
            else (Admin.default_auto_load(admin_meta.type) and not has_required)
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
        path = endpoint.pattern if endpoint is not None else None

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
        except RpcError as exc:
            return Response.json({"ok": False, "error": str(exc)}, status=exc.status)
        except ValueError as exc:
            return Response.json({"ok": False, "error": str(exc)}, status=422)
        except Exception as exc:
            msg = str(exc) if (self.allow_loopback_dev or self.project.config.debug_enabled()) else "Internal Server Error"
            return Response.json({"ok": False, "error": msg}, status=500)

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
        db_available = Db.has_connection()
        if db_available and not Permissions.has_tables():
            try:
                Permissions.ensure_tables()
            except Exception:
                pass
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
                key=str(body.get("key") or ""),
                label=str(body.get("label") or ""),
                category=str(body.get("category") or ""),
                description=str(body.get("description") or ""),
            )
            return Response.json({"ok": True, "permission": saved})
        if request.method == "DELETE":
            body = request.json
            key = str(body.get("key") or "") if isinstance(body, dict) else str(request.query.get("key") or "")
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
            raw_id = body.get("id")
            rid = int(raw_id) if raw_id is not None and str(raw_id).isdigit() and int(raw_id) > 0 else None
            name = str(body.get("name") or "")
            slug = str(body["slug"]) if isinstance(body.get("slug"), str) else None
            description = str(body.get("description") or "")
            perms = [str(p) for p in body["permissions"]] if isinstance(body.get("permissions"), list) else []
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
                rid = int(raw_id or 0)
            except (TypeError, ValueError):
                rid = 0
            if rid <= 0:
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
            raw_id = body.get("id")
            gid = int(raw_id) if raw_id is not None and str(raw_id).isdigit() and int(raw_id) > 0 else None
            name = str(body.get("name") or "")
            slug = str(body["slug"]) if isinstance(body.get("slug"), str) else None
            description = str(body.get("description") or "")
            role_ids = [int(x) for x in body["roleIds"]] if isinstance(body.get("roleIds"), list) else []
            member_ids = [str(x) for x in body["memberIds"]] if isinstance(body.get("memberIds"), list) else []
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
                gid = int(raw_id or 0)
            except (TypeError, ValueError):
                gid = 0
            if gid <= 0:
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
        uid: int | str = int(user_id) if user_id.isdigit() else user_id
        info = Permissions.inspect_user(uid)
        check_key = str(request.query.get("check") or "").strip()
        if check_key:
            info["check"] = {
                "key": check_key,
                "allowed": Permissions.allowed(check_key, info["user"]),
            }
        # The row may hold anything (API tokens, TOTP secrets, reset codes): the inspector shows who it is, no more.
        shown = (Auth.id_column(), "id", "name", "fullName", "username", "email", "role")
        info["user"] = {k: v for k, v in info["user"].items() if k in shown}
        return Response.json({"ok": True, **info})

    def _rbac_users(self) -> list[dict[str, Any]]:
        table = Auth.table_name()
        id_col = Auth.id_column()
        pw_col = Auth.password_column()
        if not Db.has_connection() or not Db.has_table(table):
            return []
        try:
            rows = Db.table(table).order_by(id_col, "asc").limit(200).get()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            clean = dict(row)
            clean.pop(pw_col, None)
            clean.pop("password", None)
            clean.pop("password_hash", None)
            uid = clean.get(id_col, "")
            out.append(
                {
                    "id": str(uid),
                    "name": str(clean.get("name") or clean.get("email") or f"#{uid}"),
                    "email": str(clean.get("email") or ""),
                    "role": str(clean.get("role") or ""),
                }
            )
        return out

    def _api_schema(self, request: Request) -> Response:
        user = self._active_admin_user(request)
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

        perm_objects = Permissions.discover_in_project(self.project)
        roles_count = len(Permissions.list_roles()) if (Db.has_connection() and Permissions.has_tables()) else 0
        groups_count = len(Permissions.list_user_groups()) if (Db.has_connection() and Db.has_table(Permissions.TABLE_GROUPS)) else 0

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
                "framework": "lyn-python",
                "pythonVersion": platform.python_version(),
                "rpcPath": self.rpc_path,
                "studioUrl": studio_val,
                "mode": "guarded" if guarded else "dev-loopback",
                "loggedIn": user is not None,
                "loginAvailable": self._has_auth_backend(),
                "user": user,
                "rbacSummary": {
                    "permissions": len(perm_objects),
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

        user = self._active_admin_user(request)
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
                    "error": str(exc),
                    "errors": exc.errors,
                    "durationMs": ms,
                },
                status=422,
            )
        except RpcError as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            body: dict[str, Any] = {"ok": False, "status": exc.status, "error": str(exc), "durationMs": ms}
            if exc.data is not None:
                body["data"] = exc.data
            hdrs = {"retry-after": str(exc.retry_after)} if isinstance(exc, RateLimitError) else None
            return Response.json(body, status=exc.status, headers=hdrs)
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            msg = str(exc) if (self.allow_loopback_dev or self.project.config.debug_enabled()) else "Internal Server Error"
            return Response.json({"ok": False, "status": 500, "error": msg, "durationMs": ms}, status=500)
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

    def _access_error(self, request: Request, is_api: bool, raw_peer: str | None) -> Response | None:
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
        admin_session = self._admin_session_user(request)
        auth_user = self._active_non_admin_user(request)
        active_user = admin_session or auth_user

        if self.ability is not None:
            if active_user is None:
                if not is_api and not self._expects_json(request):
                    if self.built_in_login:
                        return Response.html(self._render_login_html(request, raw_peer), status=200)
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
                        return Response.html(self._render_login_html(request, raw_peer), status=200)
                    return Response.redirect(Auth.login_redirect(), status=302, allow_external=True)
                return Response.json({"ok": False, "error": "Unauthenticated"}, status=401)
            if self.authenticate is None and not self._is_console_admin(admin_session):
                if is_api:
                    return Response.json({"ok": False, "error": "Forbidden"}, status=403)
                return Response.html(self._render_forbidden_html("Signed-in account is not an administrator."), status=403)
            return None

        if self.allow_loopback_dev:
            return self._local_only_error(request, raw_peer)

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

    @staticmethod
    def _has_db_users_table() -> bool:
        try:
            return Db.has_connection() and Db.has_table(Auth.table_name())
        except Exception:
            return False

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
            u = Auth.user_from_request(request)
        if u is None:
            u = Auth.user()
        return self._normalize_user(u)

    def _active_admin_user(self, request: Request) -> dict[str, Any] | None:
        sess = self._admin_session_user(request)
        if sess is not None:
            return sess
        return self._active_non_admin_user(request)

    @staticmethod
    def _normalize_user(user: Any) -> dict[str, Any] | None:
        if isinstance(user, dict):
            return {
                "id": user.get("id", user.get(Auth.id_column())),
                "name": user.get("name") or user.get("fullName") or user.get("email"),
                "email": user.get("email"),
                "role": user.get("role"),
            }
        if user is not None:
            return {
                "id": getattr(user, "id", getattr(user, Auth.id_column(), None)),
                "name": getattr(user, "name", getattr(user, "email", None)),
                "email": getattr(user, "email", None),
                "role": getattr(user, "role", None),
            }
        return None

    def _api_login(self, request: Request) -> Response:
        if request.method != "POST":
            return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "POST"})

        payload = request.json
        identity = str(payload.get("email") or payload.get("username") or "").strip() if isinstance(payload, dict) else ""
        password = str(payload.get("password") or "") if isinstance(payload, dict) else ""

        bucket = f"lyn_admin_login:{rate_limit_address(request.client_ip)}"
        ok_rate, retry = self._login_limiter.attempt(bucket, 10, 60)
        # And per account: many addresses (a botnet) get no more guesses at one password than one does.
        account = "lyn_admin_account:" + hashlib.sha256(identity.lower().encode("utf-8", "replace")).hexdigest()
        if ok_rate and identity and password:
            ok_rate, retry = self._login_limiter.attempt(account, 30, 900)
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
            cols = {str(c.get("name") or "").lower() for c in Db.columns(table)}
            row: dict[str, Any] | None = None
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

        self._login_limiter.clear(bucket, 60)
        self._login_limiter.clear(account, 900)
        token = self.encode_session(user, source=source)
        cookie = self.session_cookie(token, secure=request.is_secure or Env.is_production())
        return Response.json({"ok": True, "user": user}, status=200, headers={"set-cookie": cookie})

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

    def _api_dev_login(self, request: Request, raw_peer: str | None) -> Response:
        if request.method != "POST":
            return Response.json({"ok": False, "error": "Method Not Allowed"}, status=405, headers={"allow": "POST"})
        if not self._is_local_dev_quick_login_allowed(request, raw_peer):
            return Response.json(
                {"ok": False, "error": "Quick admin picker is only available on localhost in development"},
                status=403,
            )
        payload = request.json
        target_id = str(payload.get("id")) if isinstance(payload, dict) and payload.get("id") is not None else ""
        if not target_id:
            return Response.json({"ok": False, "error": "Specify an admin account id"}, status=422)

        self.project.boot()
        accounts = self._dev_admin_accounts(request, raw_peer)
        picked: dict[str, Any] | None = None
        for acc in accounts:
            if str(acc.get("id", acc.get(Auth.id_column(), ""))) == target_id:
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

    def _is_local_dev_quick_login_allowed(self, request: Request, raw_peer: str | None = None) -> bool:
        """Signing in without a password: only in the dev console that nothing else protects, for a browser at this
        computer that opened it as localhost. A name that was merely allowed (LYN_ADMIN_HOSTS) doesn't do: it may be
        a tunnel's, or a website whose name resolves to 127.0.0.1."""
        return self._asks_for_this_computer(request) and self._is_unguarded_developer(request, raw_peer)

    @staticmethod
    def _asks_for_this_computer(request: Request) -> bool:
        host = request.header("host").strip()  # (every browser and tunnel sends one)
        return not host or is_local_host(host)

    def _is_unguarded_developer(self, request: Request, raw_peer: str | None) -> bool:
        if not self.allow_loopback_dev or Env.is_production():
            return False
        if self.guard is not None or self.ability is not None or self.authenticate is not None or self.has_env_credentials():
            return False
        return is_local_visitor(request, raw_peer)

    def _dev_admin_accounts(self, request: Request, raw_peer: str | None) -> list[dict[str, Any]]:
        if not self._is_local_dev_quick_login_allowed(request, raw_peer):
            return []
        try:
            all_accs = Auth.impersonatable_accounts(50)
        except Exception:
            return []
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
        return admins

    # -------------------------------------------------------------------------
    # Security & Host Checks

    @staticmethod
    def _local_only_error(request: Request, raw_peer: str | None) -> Response | None:
        """The console of an app without a way to sign in is for the developer at this computer."""
        if is_local_visitor(request, raw_peer):
            return None
        error = "Lyn Admin is restricted to localhost in dev mode unless an ability, authenticator, or guard is configured"
        forwarded = remote_header(request.headers, through_server=request.through_server)
        if forwarded and is_loopback(request.remote_ip if raw_peer is None else raw_peer):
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
            # A password in .env protects a deployed console under any name. It doesn't make the developer's own server
            # one that answers to every name (DNS rebinding, tunnels)
            guarded = Env.is_production() or not self.project.config.hot_reload
        if guarded and not allowed:
            return None
        raw = request.header("host").strip()
        if not raw:
            return None
        name = host_name(raw)
        if name is not None and name in allowed:
            return None
        if name is not None and not guarded and (
            name == "localhost" or name.endswith(".localhost") or self._is_valid_ip(name)
        ):
            return None
        shown = name or raw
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
        headers.setdefault("referrer-policy", "no-referrer")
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
        parts = urlsplit(origin)
        if not parts.hostname:
            return None
        host = parts.hostname.lower()
        scheme = (parts.scheme or "http").lower()
        port = parts.port or (443 if scheme == "https" else 80)
        return f"{host}:{port}"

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

    def _render_html(self) -> str:
        base_json = json.dumps(self.prefix).replace("<", "\\u003c")
        title_esc = _html.escape(self.title, quote=True)
        prefix_esc = _html.escape(self.prefix, quote=True)
        return (
            _ADMIN_CONSOLE_HTML.replace("__BASE_JSON__", base_json)
            .replace("__ADMIN_TITLE__", title_esc)
            .replace("__ADMIN_PREFIX__", prefix_esc)
        )

    def _render_login_html(self, request: Request | None = None, raw_peer: str | None = None) -> str:
        base_json = json.dumps(self.prefix).replace("<", "\\u003c")
        title_esc = _html.escape(self.title, quote=True)
        prefix_esc = _html.escape(self.prefix, quote=True)
        studio_val = self.studio_url() if callable(self.studio_url) else self.studio_url
        ext_svg = (
            '<svg class="ico" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>'
            '<polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>'
        )
        studio_link = (
            f'<a class="pill" href="{_html.escape(studio_val, quote=True)}"><span>Studio</span>{ext_svg}</a>'
            if isinstance(studio_val, str) and studio_val
            else ""
        )

        dev_accounts = self._dev_admin_accounts(request, raw_peer) if request is not None else []
        dev_picker_html = ""
        if dev_accounts:
            shield_svg = (
                '<svg class="ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
                '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>'
            )
            rows: list[str] = []
            for acc in dev_accounts:
                aid = _html.escape(str(acc.get("id", acc.get(Auth.id_column(), ""))), quote=True)
                aname = _html.escape(str(acc.get("name") or acc.get("email") or f"#{aid}"), quote=True)
                aemail = _html.escape(str(acc.get("email") or ""), quote=True)
                arole = _html.escape(str(acc.get("role") or "admin"), quote=True)
                mail_span = f'<span class="dev-acc-mail">{aemail}</span>' if aemail else ""
                rows.append(
                    f'<button type="button" class="dev-acc" data-dev-id="{aid}">'
                    f'<span class="dev-acc-info"><strong>{aname}</strong>{mail_span}</span>'
                    f'<span class="dev-acc-right"><span class="badge-admin">{arole}</span><span class="dev-go">Sign In</span></span>'
                    f"</button>"
                )
            dev_picker_html = (
                '<div class="dev-box">'
                f'<div class="dev-head">{shield_svg}<span>Localhost Dev — Quick Admin Sign-In</span></div>'
                f'<div class="dev-list">{"".join(rows)}</div>'
                "</div>"
            )
        elif request is not None and self._is_unguarded_developer(request, raw_peer) and self._has_db_users_table():
            if not self._asks_for_this_computer(request):  # at a name such as myapp.test
                dev_picker_html = '<div class="dev-box">To sign in without a password, open this page at <code>localhost</code>.</div>'

        return (
            _ADMIN_LOGIN_HTML.replace("__BASE_JSON__", base_json)
            .replace("__ADMIN_TITLE__", title_esc)
            .replace("__ADMIN_PREFIX__", prefix_esc)
            .replace("__STUDIO_LINK__", studio_link)
            .replace("__DEV_PICKER__", dev_picker_html)
        )

    def _render_forbidden_html(self, reason: str) -> str:
        base_json = json.dumps(self.prefix).replace("<", "\\u003c")
        title_esc = _html.escape(self.title, quote=True)
        reason_esc = _html.escape(reason, quote=True)
        return (
            _ADMIN_FORBIDDEN_HTML.replace("__BASE_JSON__", base_json)
            .replace("__ADMIN_TITLE__", title_esc)
            .replace("__REASON__", reason_esc)
        )


_ADMIN_CONSOLE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__ADMIN_TITLE__ — Application Admin Console</title>
<script>(()=>{try{const t=localStorage.getItem('lyn_studio_theme')||(matchMedia('(prefers-color-scheme:light)').matches?'light':'dark');document.documentElement.dataset.theme=t;}catch{}})();</script>
<style>
  :root{--bg:#262626;--panel:#303030;--panel2:#3a3a3a;--code-bg:#1c1c1c;--border:#444444;--border-hover:#5c6385;--th-bg:rgba(255,255,255,.04);--text:#e6e6e6;--muted:#a6a6a6;--group:#8c8c8c;--accent:#8892bf;--accent2:#4f5b93;--accent-text:#c8cff0;--accent-soft:rgba(136,146,191,.2);--accent-border:rgba(136,146,191,.45);--btn-text:#ffffff;--link:#99a7e0;--ok:#34d399;--ok-text:#6ee7b7;--warn:#f59e0b;--warn-text:#fcd34d;--err:#f43f5e;--err-text:#fda4af;--info-text:#93c5fd;--teal-text:#c8cff0;--h1-border:#4f5b93;--tb-bg:#4f5b93;--tb-border:#353d66;--tb-active:#353d66;--tb-text:#eef0fa;--tb-pill-bg:rgba(0,0,0,.22);--tb-pill-border:rgba(255,255,255,.22);--side-bg:#222222;--side-border:#383838;--side-text:#cccccc;--side-muted:#8f8f8f;--side-hover:#2e2e2e;--side-active:#3d4775;--side-active-text:#ffffff;--topbar-h:52px;color-scheme:dark}
  :root[data-theme="light"]{--bg:#f2f2f2;--panel:#ffffff;--panel2:#e6e8f2;--code-bg:#f7f7f7;--border:#cccccc;--border-hover:#8892bf;--th-bg:#eceef6;--text:#333333;--muted:#666666;--group:#999999;--accent:#4f5b93;--accent2:#8892bf;--accent-text:#364070;--accent-soft:rgba(79,91,147,.12);--accent-border:rgba(79,91,147,.35);--btn-text:#ffffff;--link:#336699;--ok:#059669;--ok-text:#047857;--warn:#d97706;--warn-text:#b45309;--err:#cc2244;--err-text:#b91c1c;--info-text:#336699;--teal-text:#4f5b93;--h1-border:#c4c9df;--tb-bg:#8892bf;--tb-border:#4f5b93;--tb-active:#4f5b93;--tb-text:#ffffff;--tb-pill-bg:rgba(53,61,102,.32);--tb-pill-border:rgba(255,255,255,.28);--side-bg:#333333;--side-border:#444444;--side-text:#d4d4d4;--side-muted:#999999;--side-hover:#404040;--side-active:#4f5b93;--side-active-text:#ffffff;color-scheme:light}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 "Fira Sans",ui-sans-serif,system-ui,-apple-system,sans-serif;min-height:100vh;display:flex;flex-direction:column;overflow-x:hidden}
  .ico{display:inline-block;vertical-align:middle;flex-shrink:0}
  .topbar{position:sticky;top:0;z-index:30;height:var(--topbar-h);background:var(--tb-bg);border-bottom:4px solid var(--tb-border);display:flex;align-items:stretch;justify-content:space-between;gap:8px;padding:0 14px;color:var(--tb-text);box-shadow:0 2px 6px rgba(0,0,0,.18)}
  .tb-left,.tb-center,.tb-right{display:flex;align-items:center;gap:6px;min-width:0}
  .tb-center{align-items:stretch;gap:0;overflow-x:auto;scrollbar-width:none;flex:1;justify-content:center}
  .tb-center::-webkit-scrollbar{display:none}
  .tb-right{flex-shrink:0}
  .tb-brand{display:flex;align-items:center;gap:7px;font-weight:700;font-size:15px;white-space:nowrap;padding-right:6px;color:#ffffff;letter-spacing:-.01em}
  .lyn-mark{display:inline-flex;align-items:center;justify-content:center;padding:2px 12px 4px;border-radius:999px;background:#4f5b93;border:2px solid rgba(255,255,255,.8);color:#ffffff;font:italic 800 20px/1.05 ui-sans-serif,system-ui,sans-serif;letter-spacing:-.02em;text-shadow:0 1px 2px rgba(0,0,0,.35)}
  .icon-btn{background:var(--tb-pill-bg);border:1px solid var(--tb-pill-border);color:#ffffff;width:28px;height:28px;padding:0;line-height:1;border-radius:3px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;flex-shrink:0}
  .icon-btn:hover{background:rgba(0,0,0,.34)}
  .top-nav{background:none;border:none;color:var(--tb-text);padding:0 12px;border-radius:0;cursor:pointer;font:500 13px/1 "Fira Sans",ui-sans-serif,system-ui;white-space:nowrap;display:inline-flex;align-items:center;gap:6px;opacity:.92;transition:background .12s,opacity .12s}
  .top-nav:hover{background:rgba(0,0,0,.14);opacity:1;color:#ffffff}
  .top-nav.active{background:var(--tb-active);color:#ffffff;opacity:1;box-shadow:inset 0 3px 5px rgba(0,0,0,.22)}
  .top-count{font:600 10px/1 ui-monospace,monospace;padding:2px 5px;border-radius:3px;background:rgba(0,0,0,.22);color:rgba(255,255,255,.88)}
  .pill{display:inline-flex;align-items:center;gap:5px;padding:4px 9px;border-radius:3px;font-size:12px;line-height:1;background:var(--panel2);border:1px solid var(--border);color:var(--text);white-space:nowrap;cursor:pointer;text-decoration:none}
  .pill:hover{border-color:var(--border-hover)}
  .topbar .pill{height:28px;padding:0 9px;line-height:1;background:var(--tb-pill-bg);border-color:var(--tb-pill-border);color:#ffffff;font-family:inherit}
  .topbar .pill:hover{background:rgba(0,0,0,.34);border-color:rgba(255,255,255,.45)}
  .shell{display:flex;flex:1;min-height:calc(100vh - var(--topbar-h));min-width:0}
  aside.sidebar{width:248px;background:var(--side-bg);color:var(--side-text);border-right:1px solid var(--side-border);padding:0;display:flex;flex-direction:column;flex-shrink:0;position:sticky;top:var(--topbar-h);height:calc(100vh - var(--topbar-h));overflow:hidden;transition:width .15s ease}
  body.sidebar-collapsed aside.sidebar{width:0;border-right:none}
  .side-main{flex:1 1 auto;min-height:0;overflow-y:auto;padding:14px 10px 10px;display:flex;flex-direction:column;gap:3px}
  .side-docs{flex:0 0 auto;max-height:46%;min-height:0;display:flex;flex-direction:column;border-top:1px solid var(--side-border);background:rgba(0,0,0,.14)}
  .side-docs-head{flex:0 0 auto;display:flex;align-items:center;justify-content:space-between;gap:6px;padding:9px 12px 7px;font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--side-muted);border-bottom:1px dotted rgba(255,255,255,.12);background:rgba(0,0,0,.18)}
  .side-docs-title{display:inline-flex;align-items:center;gap:6px}
  .side-docs-pill{background:rgba(255,255,255,.1);border:1px solid rgba(255,255,255,.18);color:var(--side-text);font:600 10px/1 "Fira Sans",ui-sans-serif,system-ui;padding:3px 7px;border-radius:3px;cursor:pointer;text-transform:none;letter-spacing:0}
  .side-docs-pill:hover,.side-docs-pill.active{background:var(--side-active);border-color:var(--side-active);color:#ffffff}
  .side-docs-list{flex:1 1 auto;min-height:0;overflow-y:auto;padding:6px 10px 10px;display:flex;flex-direction:column;gap:2px}
  .side-docs-list .nav{padding:6px 10px;font-size:12.5px}
  .side-group{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--side-muted);padding:12px 10px 4px;border-bottom:1px dotted rgba(255,255,255,.12);margin-bottom:4px}
  .side-group:first-child{padding-top:2px}
  .nav{background:none;border:none;color:var(--side-text);text-align:left;padding:7px 10px;border-radius:3px;cursor:pointer;font:500 13px/1.3 "Fira Sans",ui-sans-serif,system-ui;display:flex;justify-content:space-between;align-items:center;gap:8px;width:100%}
  .nav:hover{background:var(--side-hover);color:#ffffff}
  .nav.active{background:var(--side-active);color:var(--side-active-text)}
  .nav-label{display:inline-flex;align-items:center;gap:7px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
  .nav-count{font:600 10px/1 ui-monospace,monospace;padding:2px 6px;border-radius:3px;background:rgba(255,255,255,.1);color:var(--side-text);flex-shrink:0;text-transform:uppercase}
  .nav.active .nav-count{background:rgba(255,255,255,.22);color:#ffffff}
  main{flex:1;padding:20px 24px;overflow-x:hidden;min-width:0;max-width:100%}
  h1{margin:0 0 18px;padding-bottom:8px;border-bottom:1px solid var(--h1-border);font-size:20px;font-weight:600;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
  .h1-title{display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:14px;margin-bottom:18px}
  .group-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:14px;margin-bottom:20px}
  .stat{background:var(--panel);border:1px solid var(--border);border-top:3px solid var(--accent);border-radius:3px;padding:14px 16px}
  .stat .label{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}
  .stat .val{font-size:24px;font-weight:700;margin-top:4px;word-break:break-word}
  .card{background:var(--panel);border:1px solid var(--border);border-radius:3px;margin-bottom:18px;overflow:hidden}
  .card.danger-card{border-left:3px solid var(--err)}
  .card-head{display:flex;justify-content:space-between;align-items:center;padding:10px 16px;border-bottom:1px solid var(--border);background:var(--th-bg);font-weight:600;font-size:12px;color:var(--muted);letter-spacing:.03em;gap:10px;flex-wrap:wrap}
  .card-title{color:var(--text);font-size:14px;font-weight:600;text-transform:none;letter-spacing:0;display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap}
  .card-desc{padding:10px 16px 0;font-size:13px;color:var(--muted)}
  .tbl-wrap{overflow-x:auto}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{padding:9px 14px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top}
  th{color:var(--muted);font-weight:600;font-size:12px;background:var(--th-bg);white-space:nowrap}
  th.sortable{cursor:pointer;user-select:none}
  th.sortable:hover{color:var(--text)}
  tr:last-child td{border-bottom:none}
  code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
  pre{margin:0;padding:14px;background:var(--code-bg);overflow:auto;max-height:360px;border-radius:3px;border:1px solid var(--border);white-space:pre-wrap;word-break:break-word}
  .badge{display:inline-flex;align-items:center;gap:4px;padding:2px 7px;border-radius:3px;font-size:11px;font-weight:600;font-family:ui-monospace,monospace}
  .b-get{background:rgba(16,185,129,.15);color:var(--ok-text)}
  .b-post{background:rgba(59,130,246,.16);color:var(--info-text)}
  .b-err{background:rgba(244,63,94,.18);color:var(--err-text)}
  .b-warn{background:rgba(245,158,11,.18);color:var(--warn-text)}
  .b-attr{background:var(--accent-soft);color:var(--teal-text)}
  .btn{background:var(--accent);color:var(--btn-text);border:none;padding:7px 13px;border-radius:3px;font:600 12px/1 "Fira Sans",ui-sans-serif,system-ui;cursor:pointer;display:inline-flex;align-items:center;gap:6px}
  .btn:hover{filter:brightness(1.08)}
  .btn:disabled{opacity:.55;cursor:not-allowed}
  .btn.sec{background:var(--panel2);border:1px solid var(--border);color:var(--text)}
  .btn.danger{background:var(--err);color:#fff}
  .btn.sm{padding:5px 9px;font-size:11px}
  .row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  input:not([type="checkbox"]):not([type="file"]),textarea,select{background:var(--code-bg);border:1px solid var(--border);color:var(--text);border-radius:3px;padding:7px 10px;font:13px ui-monospace,monospace}
  input[type="file"]{font-size:12px;color:var(--text)}
  textarea{width:100%;min-height:74px;resize:vertical}
  .form-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-bottom:12px}
  .field{display:flex;flex-direction:column;gap:4px}
  .field.full{grid-column:1 / -1}
  .field label{font-size:12px;font-weight:600;color:var(--text);display:flex;align-items:center;gap:6px}
  .field label .req{color:var(--err-text)}
  .field .help{font-size:11px;color:var(--muted)}
  .field .ferr{font-size:11px;color:var(--err-text)}
  .field.inline-check{flex-direction:row;align-items:center;gap:8px;padding-top:18px}
  .filter-bar{display:flex;gap:8px;align-items:flex-end;flex-wrap:wrap;padding:12px 16px;border-bottom:1px solid var(--border);background:rgba(0,0,0,.06)}
  .filter-bar .field{min-width:150px;flex:1;max-width:260px}
  .pad{padding:16px}
  .muted{color:var(--muted)}
  .status-banner{padding:10px 14px;border-radius:3px;margin-bottom:12px;font-size:13px;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
  .status-banner.ok{background:rgba(16,185,129,.12);border:1px solid rgba(16,185,129,.35);color:var(--ok-text)}
  .status-banner.err{background:rgba(244,63,94,.14);border:1px solid rgba(244,63,94,.4);color:var(--err-text)}
  .confirm-bar{padding:10px 14px;border-radius:3px;margin-top:10px;background:rgba(245,158,11,.14);border:1px solid rgba(245,158,11,.4);color:var(--warn-text);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
  .csv-drop{border:2px dashed var(--border);border-radius:4px;padding:18px 16px;text-align:center;background:var(--code-bg);transition:border-color .15s,background .15s;margin-bottom:12px;cursor:pointer}
  .csv-drop:hover,.csv-drop.dragover{border-color:var(--accent);background:var(--accent-soft)}
  .csv-drop-title{display:inline-flex;align-items:center;gap:8px;font-weight:600;color:var(--text);font-size:13px}
  .csv-drop-sub{font-size:12px;color:var(--muted);margin-top:4px}
  .csv-preview{border:1px solid var(--border);border-radius:3px;margin-bottom:12px;overflow:hidden}
  .csv-preview-head{padding:7px 12px;background:var(--th-bg);border-bottom:1px solid var(--border);font-size:12px;color:var(--muted);display:flex;justify-content:space-between;align-items:center}
  .bar-chart{display:flex;flex-direction:column;gap:10px}
  .bar-row{display:grid;grid-template-columns:160px 1fr 76px;gap:10px;align-items:center;font-size:13px}
  .bar-track{height:14px;background:var(--code-bg);border:1px solid var(--border);border-radius:3px;overflow:hidden}
  .bar-fill{height:100%;background:var(--accent);transition:width .2s ease}
  .bar-val{text-align:right;font-family:ui-monospace,monospace;font-size:12px;color:var(--muted)}
  .icon-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(136px,1fr));gap:8px}
  .icon-tile{display:flex;align-items:center;gap:8px;padding:8px 10px;background:var(--code-bg);border:1px solid var(--border);border-radius:3px;font:12px ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--text);cursor:pointer;text-align:left;transition:border-color .15s,background .15s}
  .icon-tile:hover{border-color:var(--accent);background:var(--accent-soft)}
  .icon-tile.copied{border-color:var(--ok);color:var(--ok-text)}
  .code-wrap{position:relative;margin-top:8px}
  .copy-btn{position:absolute;top:8px;right:8px}
  .doc-flow{display:flex;align-items:stretch;gap:8px;flex-wrap:wrap;margin:10px 0 14px}
  .doc-step{flex:1;min-width:155px;background:var(--code-bg);border:1px solid var(--border);border-top:2px solid var(--accent);border-radius:3px;padding:10px 12px}
  .doc-step-title{font-weight:700;font-size:12px;color:var(--text);margin-bottom:4px;display:flex;align-items:center;gap:6px}
  .doc-step-body{font-size:12px;color:var(--muted);line-height:1.45}
  .doc-arrow{display:flex;align-items:center;color:var(--muted)}
  .doc-callout{padding:11px 14px;border-radius:3px;border:1px solid var(--border);border-left:3px solid var(--accent);background:var(--code-bg);font-size:13px;margin:12px 0;color:var(--text)}
  .doc-callout.warn{border-left-color:var(--warn);background:rgba(245,158,11,.08)}
  .doc-callout.ok{border-left-color:var(--ok);background:rgba(16,185,129,.08)}
  .doc-sub{margin:16px 0 6px;font-size:14px;font-weight:700;color:var(--text);display:flex;align-items:center;gap:7px}
  .doc-sub:first-child{margin-top:0}
  .doc-pager{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:16px;padding-top:14px;border-top:1px solid var(--border);flex-wrap:wrap}
  .doc-grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}
  .badge-list{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
  .role-pills{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
  .role-pill{display:inline-flex;align-items:center;gap:7px;padding:7px 12px;border-radius:3px;border:1px solid var(--border);background:var(--panel2);color:var(--text);cursor:pointer;font:600 12px/1 "Fira Sans",ui-sans-serif,system-ui}
  .role-pill:hover{border-color:var(--accent)}
  .role-pill.active{background:var(--accent);border-color:var(--accent);color:#ffffff}
  .perm-cat{border:1px solid var(--border);border-radius:3px;margin-bottom:12px;overflow:hidden}
  .perm-cat-head{display:flex;justify-content:space-between;align-items:center;padding:8px 12px;background:var(--th-bg);border-bottom:1px solid var(--border);font-size:12px;font-weight:700;color:var(--text);gap:8px;flex-wrap:wrap}
  .perm-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(255px,1fr));gap:8px;padding:10px 12px}
  .perm-check{display:flex;align-items:flex-start;gap:8px;padding:8px 10px;border:1px solid var(--border);border-radius:3px;background:var(--code-bg);cursor:pointer;transition:border-color .12s,background .12s}
  .perm-check:hover{border-color:var(--border-hover)}
  .perm-check.checked{border-color:var(--accent);background:var(--accent-soft)}
  .perm-check input{margin-top:2px;flex-shrink:0}
  .perm-meta{display:flex;flex-direction:column;gap:3px;min-width:0}
  .perm-key{font:600 12px/1.2 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--text);word-break:break-all}
  .perm-lbl{font-size:12px;color:var(--muted)}
  .perm-srcs{display:flex;flex-wrap:wrap;gap:4px;margin-top:2px}
  .tbl-tools{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;padding:10px 16px;border-bottom:1px solid var(--border)}
  .pager{display:flex;justify-content:space-between;align-items:center;padding:10px 16px;border-top:1px solid var(--border);font-size:12px;color:var(--muted);gap:10px;flex-wrap:wrap}
  a{color:var(--link);text-decoration:none}
  a:hover{text-decoration:underline}
  @media (max-width: 960px){.tb-center{display:none}.bar-row{grid-template-columns:110px 1fr 64px}}
</style>
</head>
<body>
<header class="topbar">
  <div class="tb-left">
    <button class="icon-btn" id="toggle-sidebar" title="Toggle sidebar" aria-label="Toggle sidebar">
      <svg class="ico" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg>
    </button>
    <div class="tb-brand"><span class="lyn-mark">lyn</span> <span id="tb-title">__ADMIN_TITLE__</span></div>
  </div>
  <nav class="tb-center" id="top-tabs" aria-label="Admin groups"></nav>
  <div class="tb-right">
    <button class="pill" id="tb-count" onclick="switchTab('overview', null)" title="Discovered admin items">—</button>
    <button class="pill" id="btn-docs" onclick="switchTab('docs', 'quickstart')" title="Admin Console Documentation">
      <svg class="ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/></svg>
      <span>Docs</span>
    </button>
    <span class="pill" id="tb-user" title="Active admin session">Local Dev</span>
    <button class="pill" id="btn-logout" style="display:none" title="Sign out of Admin Console">
      <svg class="ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>
      <span>Sign Out</span>
    </button>
    <a class="pill" id="btn-login-link" href="__ADMIN_PREFIX__/login" style="display:none" title="Sign in">
      <svg class="ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><polyline points="10 17 15 12 10 7"/><line x1="15" y1="12" x2="3" y2="12"/></svg>
      <span>Sign In</span>
    </a>
    <a class="pill" id="tb-studio" href="/_lyn/studio" style="display:none">
      <span>Studio</span>
      <svg class="ico" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
    </a>
    <button class="icon-btn" id="toggle-theme" title="Switch theme" aria-label="Switch theme"></button>
    <button class="icon-btn" id="btn-refresh" title="Refresh active view" aria-label="Refresh">
      <svg class="ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
    </button>
    <a class="pill" href="/">
      <span>App</span>
      <svg class="ico" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
    </a>
  </div>
</header>
<div class="shell">
  <aside class="sidebar" id="sidebar" aria-label="Admin menu"></aside>
  <main id="admin-main"><div class="card"><div class="pad muted">Loading admin console...</div></div></main>
</div>
<script>
const BASE = __BASE_JSON__;
const API = BASE + '/api/';
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const jsArg = s => esc(JSON.stringify(String(s ?? '')));
const humanize = s => String(s ?? '').replace(/([a-z])([A-Z])/g, '$1 $2').replace(/[_-]+/g, ' ').replace(/\b\w/g, c => c.toUpperCase());

const ICONS = {
  dashboard: '<rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/>',
  users: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
  tasks: '<path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/>',
  settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h.01a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
  table: '<rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="3" y1="15" x2="21" y2="15"/><line x1="9" y1="9" x2="9" y2="21"/>',
  stats: '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
  chart: '<line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/>',
  form: '<path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.12 2.12 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>',
  action: '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
  log: '<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/>',
  detail: '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
  import: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>',
  upload: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
  sun: '<circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/>',
  moon: '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
  refresh: '<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>',
  check: '<polyline points="20 6 9 17 4 12"/>',
  alert: '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
  'arrow-left': '<line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/>',
  'arrow-right': '<line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/>',
  'chevron-up': '<polyline points="18 15 12 9 6 15"/>',
  'chevron-down': '<polyline points="6 9 12 15 18 9"/>',
  shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
  database: '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>',
  mail: '<path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"/><polyline points="22,6 12,13 2,6"/>',
  key: '<path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"/>',
  layers: '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
  folder: '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>',
  terminal: '<polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/>',
  spreadsheet: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="16" y2="17"/>',
  book: '<path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/>',
  copy: '<rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  custom: '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>'
};

function svgIcon(name, size = 14) {
  const key = String(name || '').trim().toLowerCase();
  const paths = ICONS[key] || ICONS.layers;
  return `<svg class="ico" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;
}

function groupIcon(g, size = 14) {
  if (g.icon && ICONS[String(g.icon).toLowerCase()]) return svgIcon(g.icon, size);
  const low = String(g.name || '').toLowerCase();
  if (low.includes('dash') || low.includes('over')) return svgIcon('dashboard', size);
  if (low.includes('user') || low.includes('team') || low.includes('member')) return svgIcon('users', size);
  if (low.includes('task') || low.includes('audit') || low.includes('order')) return svgIcon('tasks', size);
  if (low.includes('op') || low.includes('maint') || low.includes('sys') || low.includes('set')) return svgIcon('settings', size);
  if (low.includes('mail') || low.includes('notif')) return svgIcon('mail', size);
  if (low.includes('db') || low.includes('data')) return svgIcon('database', size);
  return svgIcon('folder', size);
}

function itemIcon(it, size = 14) {
  if (it.icon && ICONS[String(it.icon).toLowerCase()]) return svgIcon(it.icon, size);
  return svgIcon(it.type || 'layers', size);
}

async function adminApi(path, opts = {}) {
  const res = await fetch(API + path, {
    ...opts,
    headers: { 'X-Lyn-Admin': '1', ...(opts.body ? {'Content-Type': 'application/json'} : {}), ...(opts.headers || {}) }
  });
  const text = await res.text();
  let data = null;
  try { data = JSON.parse(text); } catch { data = { error: text }; }
  return { status: res.status, ok: res.ok, data };
}

let schema = null;
let activeTab = 'overview';
let activeSub = null;
let overviewQuery = '';
let docsQuery = '';
const groupDocsOpen = {};
const itemState = {};
let rbacData = null;
let rbacLoading = false;
let rbacFlash = null;
let rbacSelectedRoleId = null;
let rbacDraftRoleId = null;
let rbacDraftPerms = new Set();
let rbacPermQuery = '';
let rbacConfirmDelete = null;
let rbacInspectUserId = '';
let rbacInspectCheck = '';
let rbacInspectResult = null;

function stOf(id) {
  if (!itemState[id]) {
    itemState[id] = {
      loading: false, status: null, ok: null, durationMs: null,
      result: undefined, error: null, fieldErrors: {}, rawOpen: false,
      sortCol: null, sortDir: 'asc', search: '', page: 1, perPage: 25,
      confirmPending: false,
      csvMode: 'file', csvFile: null, csvFileName: '', csvText: '', csvPreview: null
    };
  }
  return itemState[id];
}

function syncThemeBtn() {
  const isLight = document.documentElement.dataset.theme === 'light';
  const btn = document.getElementById('toggle-theme');
  if (!btn) return;
  btn.innerHTML = svgIcon(isLight ? 'moon' : 'sun', 14);
  btn.title = isLight ? 'Switch to dark theme' : 'Switch to light theme';
  btn.setAttribute('aria-label', btn.title);
}
document.getElementById('toggle-theme').onclick = () => {
  const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem('lyn_studio_theme', next); } catch {}
  syncThemeBtn();
};
syncThemeBtn();

document.getElementById('toggle-sidebar').onclick = () => {
  document.body.classList.toggle('sidebar-collapsed');
};
document.getElementById('btn-refresh').onclick = () => refreshActive();
document.getElementById('btn-logout').onclick = async () => {
  await adminApi('logout', { method: 'POST' });
  window.location.href = BASE;
};

function typeBadgeClass(t) {
  if (t === 'stats' || t === 'chart') return 'b-get';
  if (t === 'table' || t === 'log' || t === 'detail') return 'b-post';
  if (t === 'action' || t === 'import') return 'b-warn';
  if (t === 'form') return 'b-attr';
  return 'b-attr';
}

function shortType(t) {
  return ({table:'TBL',stats:'KPI',form:'FRM',action:'ACT',log:'LOG',detail:'DTL',chart:'CHT',import:'CSV',custom:'CST'})[t] || t.slice(0,3).toUpperCase();
}

function transportBadge(it) {
  if (it.kind === 'endpoint') {
    const cls = it.method === 'GET' ? 'b-get' : (it.method === 'DELETE' ? 'b-err' : 'b-post');
    return `<span class="badge ${cls}">${esc(it.method)}</span> <code>${esc(it.path)}</code>`;
  }
  if (it.kind === 'rpc') {
    return `<span class="badge b-attr">RPC</span> <code>${esc(it.fn)}()</code>`;
  }
  return `<span class="badge b-warn">ADMIN RPC</span> <code>${esc(it.fn)}()</code>`;
}

function renderTopTabs() {
  const nav = document.getElementById('top-tabs');
  const groups = schema.groups || [];
  let html = `<button class="top-nav ${activeTab === 'overview' ? 'active' : ''}" data-tab="overview" onclick="switchTab('overview', null)">${svgIcon('layers', 14)}<span>Overview</span></button>`;
  for (const g of groups) {
    html += `<button class="top-nav ${activeTab === g.slug ? 'active' : ''}" data-tab="${esc(g.slug)}" onclick="switchTab(${jsArg(g.slug)}, null)">${groupIcon(g, 14)}<span>${esc(g.name)}</span><span class="top-count">${g.count}</span></button>`;
  }
  const rbacSum = schema.rbacSummary || { roles: 0, permissions: 0, groups: 0 };
  html += `<button class="top-nav ${activeTab === 'rbac' ? 'active' : ''}" data-tab="rbac" onclick="switchTab('rbac', 'roles')">${svgIcon('shield', 14)}<span>Access Control</span><span class="top-count">${rbacSum.roles}</span></button>`;
  html += `<button class="top-nav ${activeTab === 'docs' ? 'active' : ''}" data-tab="docs" onclick="switchTab('docs', 'quickstart')">${svgIcon('book', 14)}<span>Docs</span></button>`;
  nav.innerHTML = html;

  document.getElementById('tb-title').textContent = schema.title || 'Lyn Admin';
  document.getElementById('tb-count').textContent = `${schema.counts.total} item${schema.counts.total === 1 ? '' : 's'} · ${schema.counts.groups} tab${schema.counts.groups === 1 ? '' : 's'}`;
  const docsBtn = document.getElementById('btn-docs');
  if (docsBtn) docsBtn.style.background = activeTab === 'docs' ? 'var(--tb-active)' : '';
  const u = schema.user;
  document.getElementById('tb-user').textContent = u ? ((u.name || u.email || ('#' + u.id)) + (u.role ? ` (${u.role})` : '')) : (schema.mode === 'dev-loopback' ? 'Local Dev' : 'Admin');
  document.getElementById('btn-logout').style.display = schema.loggedIn ? 'inline-flex' : 'none';
  document.getElementById('btn-login-link').style.display = (!schema.loggedIn && schema.loginAvailable) ? 'inline-flex' : 'none';
  const studioEl = document.getElementById('tb-studio');
  if (schema.studioUrl) {
    studioEl.href = schema.studioUrl;
    studioEl.style.display = 'inline-flex';
  } else {
    studioEl.style.display = 'none';
  }
}

function syncHash() {
  try {
    const h = activeSub ? `#${encodeURIComponent(activeTab)}/${encodeURIComponent(activeSub)}` : `#${encodeURIComponent(activeTab)}`;
    if (location.hash !== h) history.replaceState(null, '', h);
  } catch {}
}

function switchTab(tab, sub = null) {
  activeTab = tab;
  activeSub = sub;
  syncHash();
  renderTopTabs();
  renderCurrentView();
}
window.switchTab = switchTab;

function openItem(id) {
  const it = (schema.items || []).find(x => x.id === id);
  if (!it) return;
  switchTab(it.groupSlug, 'item:' + it.id);
}
window.openItem = openItem;

function renderCurrentView() {
  if (activeTab === 'overview') {
    renderOverview();
  } else if (activeTab === 'rbac') {
    renderRbac(activeSub || 'roles');
  } else if (activeTab === 'docs') {
    renderDocs(activeSub || 'quickstart');
  } else {
    renderGroup(activeTab);
  }
}

async function refreshActive() {
  if (activeTab === 'overview' || activeTab === 'docs') {
    await boot(false);
    return;
  }
  if (activeTab === 'rbac') {
    await loadRbac(true);
    return;
  }
  const items = visibleGroupItems(activeTab);
  for (const it of items) {
    if (it.autoLoad || stOf(it.id).result !== undefined) {
      executeItem(it.id, true);
    }
  }
}

function renderOverview() {
  const items = schema.items || [];
  const groups = schema.groups || [];
  const byType = schema.counts.byType || {};
  const typeKeys = Object.keys(byType).sort();
  const filterType = activeSub && activeSub.startsWith('type:') ? activeSub.slice(5) : null;

  let side = `
    <div class="side-group">Overview</div>
    <button class="nav ${!filterType ? 'active' : ''}" onclick="switchTab('overview', null)"><span class="nav-label">${svgIcon('layers', 14)}<span>All Groups &amp; Items</span></span><span class="nav-count">${items.length}</span></button>
  `;
  if (groups.length) {
    side += `<div class="side-group">Group Tabs</div>`;
    for (const g of groups) {
      side += `<button class="nav" onclick="switchTab(${jsArg(g.slug)}, null)"><span class="nav-label">${groupIcon(g, 14)}<span>${esc(g.name)}</span></span><span class="nav-count">${g.count}</span></button>`;
    }
  }
  if (typeKeys.length) {
    side += `<div class="side-group">Filter by Type</div>`;
    for (const t of typeKeys) {
      side += `<button class="nav ${filterType === t ? 'active' : ''}" onclick="switchTab('overview', ${jsArg('type:' + t)})"><span class="nav-label">${svgIcon(t, 14)}<span>${esc(humanize(t))}</span></span><span class="nav-count">${byType[t]}</span></button>`;
    }
  }
  renderSidebar(side, null, null);

  if (!items.length) {
    document.getElementById('admin-main').innerHTML = `
      <h1>
        <span class="h1-title">${svgIcon('layers', 18)}<span>${esc(schema.title)}</span> <span class="badge b-attr">0 discovered</span></span>
        <button class="btn sec" onclick="switchTab('docs', 'quickstart')">${svgIcon('book', 13)}<span>Open Admin Docs</span></button>
      </h1>
      <div class="card">
        <div class="card-head"><span>Quickstart — Annotate Endpoints &amp; RPCs with @admin</span></div>
        <div class="pad">
          <p class="muted" style="margin-top:0">No admin endpoints or RPCs were discovered yet. Add <code>@admin(...)</code> to any <code>@route</code> endpoint, RPC server function, or plain <code>.lynpy</code> function (or create routes under <code>/api/admin/*</code>):</p>
          ${docCodeBlock(`from lyn import Admin, UploadedFile, admin, route

@admin(group="Users", type=Admin.TABLE, title="All Users")
@route("/api/admin/users")
def list_admin_users(search: str = ""):
    return {"items": [...]}

@admin(group="Users", type=Admin.IMPORT, title="Import Users CSV", columns=["name", "email", "role"])
@route("/api/admin/users/import", method="POST")
def import_admin_users(file: UploadedFile, dry_run: bool = False):
    return {"dryRun": dry_run, "imported": 0}`)}
        </div>
      </div>`;
    return;
  }

  const q = overviewQuery.trim().toLowerCase();
  const filtered = items.filter(it => {
    if (filterType && it.type !== filterType) return false;
    if (!q) return true;
    return [it.title, it.description, it.group, it.type, it.fn, it.path || ''].join(' ').toLowerCase().includes(q);
  });

  const groupCards = !filterType && !q ? `<div class="group-grid">${groups.map(g => {
    const gItems = items.filter(x => x.groupSlug === g.slug);
    const preview = gItems.slice(0, 4).map(it => `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:4px 0;border-bottom:1px dotted var(--border)">
        <a href="javascript:void(0)" onclick="openItem(${jsArg(it.id)})" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(it.title)}</a>
        <span class="badge ${typeBadgeClass(it.type)}">${esc(it.type)}</span>
      </div>`).join('');
    return `<div class="card" style="margin-bottom:0;display:flex;flex-direction:column">
      <div class="card-head">
        <span class="card-title">${groupIcon(g, 15)}<span>${esc(g.name)}</span></span>
        <span class="badge b-attr">${g.count} item${g.count === 1 ? '' : 's'}</span>
      </div>
      <div class="pad" style="flex:1;display:flex;flex-direction:column;gap:8px">
        ${g.description ? `<div class="muted" style="font-size:12px">${esc(g.description)}</div>` : ''}
        <div>${preview}${gItems.length > 4 ? `<div class="muted" style="font-size:11px;padding-top:5px">+ ${gItems.length - 4} more</div>` : ''}</div>
        <div style="margin-top:auto;padding-top:8px">
          <button class="btn" onclick="switchTab(${jsArg(g.slug)}, null)"><span>Open ${esc(g.name)} Tab</span>${svgIcon('arrow-right', 13)}</button>
        </div>
      </div>
    </div>`;
  }).join('')}</div>` : '';

  const dirRows = filtered.map(it => `<tr>
    <td><strong><a href="javascript:void(0)" onclick="openItem(${jsArg(it.id)})" style="display:inline-flex;align-items:center;gap:6px">${itemIcon(it, 13)}<span>${esc(it.title)}</span></a></strong>${it.description ? `<div class="muted" style="font-size:12px">${esc(it.description)}</div>` : ''}</td>
    <td><button class="btn sec sm" onclick="switchTab(${jsArg(it.groupSlug)}, null)">${esc(it.group)}</button></td>
    <td><span class="badge ${typeBadgeClass(it.type)}">${esc(it.type)}</span></td>
    <td>${transportBadge(it)}</td>
    <td>${it.ability ? `<span class="badge b-warn">${esc(it.ability)}</span>` : '<span class="muted">—</span>'}</td>
    <td style="text-align:right"><button class="btn sm" onclick="openItem(${jsArg(it.id)})">Open</button></td>
  </tr>`).join('') || '<tr><td colspan="6" class="muted">No matching admin endpoints or RPCs.</td></tr>';

  document.getElementById('admin-main').innerHTML = `
    <h1>
      <span class="h1-title">${svgIcon(filterType || 'layers', 18)}<span>${filterType ? esc(humanize(filterType)) + ' Panels' : esc(schema.title) + ' Overview'}</span> <span class="badge b-attr">${esc(schema.framework)} · Python ${esc(schema.pythonVersion)}</span></span>
      <div class="row">
        <label for="ov-search" class="muted" style="font-size:12px">Search</label>
        <input id="ov-search" name="ov-search" value="${esc(overviewQuery)}" placeholder="Filter endpoints, RPCs, groups..." style="width:240px" oninput="overviewQuery=this.value;renderOverview()">
        <button class="btn sec" onclick="switchTab('docs', 'quickstart')">${svgIcon('book', 13)}<span>Admin Docs</span></button>
      </div>
    </h1>
    <div class="grid">
      <div class="stat"><div class="label">Admin Items</div><div class="val">${schema.counts.total}</div></div>
      <div class="stat"><div class="label">Group Tabs</div><div class="val">${schema.counts.groups}</div></div>
      <div class="stat"><div class="label">HTTP Endpoints</div><div class="val">${schema.counts.endpoints}</div></div>
      <div class="stat"><div class="label">RPC Functions</div><div class="val">${schema.counts.rpcs + schema.counts.adminRpcs}</div></div>
    </div>
    ${groupCards}
    <div class="card">
      <div class="card-head"><span>Discovered Endpoints &amp; RPCs</span><span>${filtered.length} shown</span></div>
      <div class="tbl-wrap">
        <table>
          <thead><tr><th>Title</th><th>Group</th><th>Type</th><th>Transport</th><th>Gate</th><th></th></tr></thead>
          <tbody>${dirRows}</tbody>
        </table>
      </div>
    </div>`;
  const searchEl = document.getElementById('ov-search');
  if (searchEl && overviewQuery) {
    searchEl.focus();
    searchEl.setSelectionRange(overviewQuery.length, overviewQuery.length);
  }
}
window.renderOverview = renderOverview;

function copyDocCode(btn) {
  const pre = btn.parentElement && btn.parentElement.querySelector('pre');
  if (!pre) return;
  const text = pre.textContent || '';
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => {
      btn.innerHTML = `${svgIcon('check', 12)}<span>Copied</span>`;
      setTimeout(() => { btn.innerHTML = `${svgIcon('copy', 12)}<span>Copy</span>`; }, 1400);
    }).catch(() => {});
  }
}
window.copyDocCode = copyDocCode;

function copyIconName(btn, key) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(key).catch(() => {});
  }
  btn.classList.add('copied');
  const label = btn.querySelector('span');
  if (label) {
    label.textContent = key + ' (copied)';
    setTimeout(() => {
      btn.classList.remove('copied');
      label.textContent = key;
    }, 1200);
  }
}
window.copyIconName = copyIconName;

function docCodeBlock(code) {
  return `<div class="code-wrap"><button type="button" class="btn sec sm copy-btn" onclick="copyDocCode(this)">${svgIcon('copy', 12)}<span>Copy</span></button><pre>${esc(code)}</pre></div>`;
}

function discoveryBadge(mode) {
  if (mode === 'attribute') return '<span class="badge b-get">@admin</span>';
  if (mode === 'registered') return '<span class="badge b-post">Admin.register()</span>';
  if (mode === 'convention') return '<span class="badge b-warn">convention</span>';
  return `<span class="badge b-attr">${esc(mode || 'auto')}</span>`;
}

const DOC_SECTIONS = [
  { id: 'quickstart', label: 'Quickstart & Architecture', icon: 'book', keywords: 'start overview architecture flow pipeline hash url setup hello lynpy' },
  { id: 'discovery', label: 'Discovery & Live Inspector', icon: 'layers', keywords: 'discover route rpc admin_rpc register convention infer regex hidden auto_discover include_all inspector' },
  { id: 'attributes', label: '@admin & Python API', icon: 'terminal', keywords: 'decorator group register app admin options parameters python api reference' },
  { id: 'groups', label: 'Groups, Tabs & SVG Icons', icon: 'folder', keywords: 'tabs group order group_order slug icon svg gallery focus raw json refresh' },
  { id: 'types', label: 'Panel Types & Return Shapes', icon: 'table', keywords: 'stats table chart log detail form action import custom json rows badge color status' },
  { id: 'fields', label: 'Forms, Fields & Validation', icon: 'form', keywords: 'form input param select checkbox number date email password textarea json validate 422 errors path query body' },
  { id: 'csv', label: 'CSV Import & Export', icon: 'upload', keywords: 'csv import export upload dropzone paste preview template dry_run UploadedFile multipart bom' },
  { id: 'rbac', label: 'Permissions & RBAC', icon: 'shield', keywords: 'permission object role group user group granular access control isAllowed is_allowed jsx div component matrix wildcard' },
  { id: 'security', label: 'Login, Auth & Troubleshooting', icon: 'key', keywords: 'login logout password auth ability guard production env localhost dev-login csrf headers rate limit troubleshoot faq' },
];

function renderSidebar(mainHtml, activeDocId = null, groupSlug = null, filterDocs = '') {
  const q = String(filterDocs || '').trim().toLowerCase();
  const visibleSections = q
    ? DOC_SECTIONS.filter(s => (s.label + ' ' + s.keywords + ' ' + s.id).toLowerCase().includes(q))
    : DOC_SECTIONS;

  const docsVisible = groupSlug ? !!groupDocsOpen[groupSlug] : false;
  const tabDocsPill = groupSlug
    ? `<button type="button" class="side-docs-pill ${docsVisible ? 'active' : ''}" onclick="toggleGroupDocs(${jsArg(groupSlug)})" title="Toggle contextual docs for this tab">${docsVisible ? 'Hide Tab' : 'Tab Docs'}</button>`
    : '';

  const docsList = visibleSections.length
    ? visibleSections.map(s => `<button class="nav ${activeDocId === s.id ? 'active' : ''}" onclick="switchTab('docs', ${jsArg(s.id)})"><span class="nav-label">${svgIcon(s.icon, 13)}<span>${esc(s.label)}</span></span></button>`).join('')
    : `<div class="muted" style="padding:6px 10px;font-size:12px">No matching docs.</div>`;

  document.getElementById('sidebar').innerHTML = `
    <div class="side-main">${mainHtml}</div>
    <div class="side-docs" aria-label="Documentation">
      <div class="side-docs-head">
        <span class="side-docs-title">${svgIcon('book', 13)}<span>Documentation</span></span>
        ${tabDocsPill}
      </div>
      <div class="side-docs-list">${docsList}</div>
    </div>`;
}

function renderDocs(sec = 'quickstart') {
  const valid = DOC_SECTIONS.some(s => s.id === sec) ? sec : 'quickstart';
  activeSub = valid;
  const q = docsQuery.trim().toLowerCase();
  const visibleSections = q
    ? DOC_SECTIONS.filter(s => (s.label + ' ' + s.keywords + ' ' + s.id).toLowerCase().includes(q))
    : DOC_SECTIONS;

  const items = schema.items || [];
  const groups = schema.groups || [];
  let side = `
    <div class="side-group">Overview</div>
    <button class="nav" onclick="switchTab('overview', null)"><span class="nav-label">${svgIcon('layers', 14)}<span>All Groups &amp; Items</span></span><span class="nav-count">${items.length}</span></button>
  `;
  if (groups.length) {
    side += `<div class="side-group">Group Tabs</div>`;
    for (const g of groups) {
      side += `<button class="nav" onclick="switchTab(${jsArg(g.slug)}, null)"><span class="nav-label">${groupIcon(g, 14)}<span>${esc(g.name)}</span></span><span class="nav-count">${g.count}</span></button>`;
    }
  }
  renderSidebar(side, valid, null, docsQuery);

  const idx = DOC_SECTIONS.findIndex(s => s.id === valid);
  const prevSec = idx > 0 ? DOC_SECTIONS[idx - 1] : null;
  const nextSec = idx >= 0 && idx < DOC_SECTIONS.length - 1 ? DOC_SECTIONS[idx + 1] : null;
  const allItems = schema.items || [];
  const iconKeys = ['dashboard','users','tasks','settings','table','stats','chart','form','action','log','detail','import','upload','download','shield','database','mail','key','layers','folder','terminal','spreadsheet','book'];

  let content = '';
  if (valid === 'quickstart') {
    content = `
      <div class="grid">
        <div class="stat"><div class="label">Discovered Items</div><div class="val">${schema.counts.total}</div></div>
        <div class="stat"><div class="label">HTTP Endpoints</div><div class="val">${schema.counts.endpoints}</div></div>
        <div class="stat"><div class="label">RPC + Admin RPC</div><div class="val">${schema.counts.rpcs + schema.counts.adminRpcs}</div></div>
        <div class="stat"><div class="label">Active Group Tabs</div><div class="val">${schema.counts.groups}</div></div>
        <div class="stat"><div class="label">Security Mode</div><div class="val" style="font-size:16px">${esc(schema.mode)}</div></div>
      </div>

      <div class="card">
        <div class="card-head"><span>How Lyn Admin Works End-to-End</span><span>Zero boilerplate UI</span></div>
        <div class="pad">
          <p class="muted" style="margin-top:0">Lyn Admin inspects your compiled <code>.lynpy</code> functions, <code>@route</code> endpoints, RPCs, and <code>Admin.register()</code> callables via Python <code>inspect.signature()</code>, builds a typed JSON schema at <code>GET ${esc(schema.prefix)}/api/schema</code>, organizes items into top-level group tabs, and renders native interactive controls for each declared type.</p>
          <div class="doc-flow">
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('terminal', 13)}<span>1. Declare</span></div>
              <div class="doc-step-body">Add <code>@admin(...)</code> to any <code>.lynpy</code> endpoint/RPC, follow <code>/api/admin/*</code> conventions, or call <code>Admin.register()</code>.</div>
            </div>
            <div class="doc-arrow">${svgIcon('arrow-right', 15)}</div>
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('layers', 13)}<span>2. Inspect &amp; Group</span></div>
              <div class="doc-step-body">Parameters, Python type hints, docstrings, <code>@auth</code>/<code>@permission</code> gates, and <code>Admin.group()</code> metadata are extracted automatically.</div>
            </div>
            <div class="doc-arrow">${svgIcon('arrow-right', 15)}</div>
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('table', 13)}<span>3. Render by Type</span></div>
              <div class="doc-step-body">Each tab renders live KPI cards, searchable tables, charts, forms, CSV importers, logs, detail views, and confirmed actions.</div>
            </div>
            <div class="doc-arrow">${svgIcon('arrow-right', 15)}</div>
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('shield', 13)}<span>4. Invoke Safely</span></div>
              <div class="doc-step-body">Every call enforces signed admin sessions, <code>X-Lyn-Admin</code> CSRF, per-item abilities, plus target <code>@auth</code>, <code>@permission</code> &amp; <code>@rate_limit</code>.</div>
            </div>
          </div>
          <div class="doc-callout ok">
            <strong>Available on every tab:</strong> Open any group tab and click <strong>Tab Docs</strong> in its header (or <strong>Documentation</strong> in the left sidebar) to inspect why each item in that tab appeared, copy its <code>Admin.group(...)</code> config, or jump straight to the matching guide.
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><span>60-Second Complete Starter Example</span><span>bootstrap.py + ui/api/admin_endpoints.lynpy</span></div>
        <div class="pad">
          <div class="doc-sub">${svgIcon('folder', 14)}<span>Step 1 — Configure group tabs &amp; security in bootstrap.py</span></div>
          ${docCodeBlock(`from lyn import Admin

# Optional: define tab order, SVG icons, and subtitles once
Admin.group("Dashboard", icon="dashboard", order=1, description="Live health, KPIs, and charts")
Admin.group("Users", icon="users", order=2, description="Accounts, roles, and bulk CSV import")
Admin.group("Operations", icon="settings", order=3, description="Diagnostics and maintenance jobs")

# In development, lynpy serve / app.hot() mounts /_lyn/admin automatically.
# In production, call app.admin(ability="admin", title="Acme Admin")`)}
          <div class="doc-sub">${svgIcon('terminal', 14)}<span>Step 2 — Decorate endpoints or admin-only functions in any .lynpy file</span></div>
          ${docCodeBlock(`from lyn import Admin, Db, UploadedFile, admin, auth, route, validate

@admin(group="Dashboard", type=Admin.STATS, title="Workspace KPIs", order=1)
@route("/api/admin/kpis")
def admin_kpis():
    return {
        "healthy": True,
        "users": Db.table("users").count(),
        "openOrders": Db.table("orders").where("status", "open").count(),
    }

@admin(
    group="Users",
    type=Admin.TABLE,
    title="All Users",
    order=1,
    columns=["id", "name", "email", "role"],
    fields={"role": {"type": "select", "options": ["admin", "lead", "member"]}},
)
@route("/api/admin/users")
def list_admin_users(role: str = "", search: str = ""):
    q = Db.table("users")
    if role:
        q = q.where("role", role)
    return {"items": q.get()}

# Admin-only RPC: no @route, no UI callers -> NEVER exposed on public /_lyn/rpc!
@admin(
    group="Users",
    type=Admin.FORM,
    title="Create User",
    order=2,
    submit_label="Create Account",
    fields={"role": {"type": "select", "options": ["member", "lead", "admin"]}},
)
@auth("admin")
def create_admin_user(name: str, email: str, role: str = "member"):
    clean = validate(
        {"name": name.strip(), "email": email.strip().lower()},
        {"name": "required|min:2", "email": "required|email"},
    )
    uid = Db.table("users").insert({**clean, "role": role})
    return {"id": uid, **clean, "role": role}`)}
          <div class="doc-sub">${svgIcon('layers', 14)}<span>Deep-Linkable Hash URLs</span></div>
          <p class="muted" style="margin:4px 0 0">Every screen updates the URL hash so views can be bookmarked or shared: <code>${esc(schema.prefix)}#overview</code>, <code>${esc(schema.prefix)}#&lt;group-slug&gt;</code>, <code>${esc(schema.prefix)}#&lt;group-slug&gt;/item:&lt;id&gt;</code>, <code>${esc(schema.prefix)}#rbac/roles</code>, and <code>${esc(schema.prefix)}#docs/&lt;section&gt;</code>.</p>
        </div>
      </div>`;
  } else if (valid === 'discovery') {
    const liveRows = allItems.map(it => `<tr>
      <td><strong><a href="javascript:void(0)" onclick="openItem(${jsArg(it.id)})" style="display:inline-flex;align-items:center;gap:6px">${itemIcon(it, 13)}<span>${esc(it.title)}</span></a></strong></td>
      <td>${discoveryBadge(it.discovery)}</td>
      <td><button class="btn sec sm" onclick="switchTab(${jsArg(it.groupSlug)}, null)">${esc(it.group)}</button></td>
      <td><span class="badge ${typeBadgeClass(it.type)}">${esc(it.type)}</span></td>
      <td>${it.autoLoad ? '<span class="badge b-get">Yes</span>' : '<span class="badge b-attr">Manual</span>'}</td>
      <td>${transportBadge(it)}</td>
      <td>${it.ability ? `<span class="badge b-warn">${esc(it.ability)}</span>` : '<span class="muted">—</span>'}</td>
      <td><code>${esc(it.source || '—')}</code></td>
    </tr>`).join('') || '<tr><td colspan="8" class="muted">No items currently discovered.</td></tr>';

    content = `
      <div class="card">
        <div class="card-head"><span>Live Discovery Inspector — Why Each Item Appears in This App</span><span>${allItems.length} discovered</span></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Item</th><th>Discovered Via</th><th>Group Tab</th><th>Type</th><th>Auto-Load</th><th>Transport</th><th>Gate</th><th>Source</th></tr></thead>
          <tbody>${liveRows}</tbody>
        </table></div>
      </div>

      <div class="card">
        <div class="card-head"><span>4 Ways Endpoints &amp; RPCs Enter ${esc(schema.prefix)}</span></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Source</th><th>Item ID Prefix</th><th>Invocation Transport</th><th>How to Declare</th><th>Publicly Exposed?</th></tr></thead>
          <tbody>
            <tr>
              <td><strong>1. HTTP Endpoints</strong></td>
              <td><code>endpoint:METHOD:/path</code></td>
              <td>Direct HTTP <code>GET</code> / <code>POST</code> / <code>PUT</code> / <code>PATCH</code> / <code>DELETE</code> (or <code>multipart/form-data</code> for uploads)</td>
              <td>Add <code>@admin(...)</code> alongside <code>@route("/api/...")</code> on any function in a <code>.lynpy</code> file.</td>
              <td>At its <code>@route</code> URL</td>
            </tr>
            <tr>
              <td><strong>2. Public RPC Functions</strong></td>
              <td><code>rpc:fn_name</code></td>
              <td><code>POST ${esc(schema.rpcPath || '/_lyn/rpc')}</code></td>
              <td>Add <code>@admin(...)</code> to any server function called by a browser event handler.</td>
              <td>Via <code>${esc(schema.rpcPath || '/_lyn/rpc')}</code></td>
            </tr>
            <tr>
              <td><strong>3. Admin-Only .lynpy Functions</strong></td>
              <td><code>admin_rpc:fn_name</code></td>
              <td><code>POST ${esc(schema.prefix)}/api/invoke</code></td>
              <td>Add <code>@admin(...)</code> to a plain <code>.lynpy</code> function with <em>no</em> <code>@route</code> and <em>no</em> UI callers.</td>
              <td><span class="badge b-get">Admin Only</span> (never on <code>/_lyn/rpc</code>)</td>
            </tr>
            <tr>
              <td><strong>4. Programmatic Callables</strong></td>
              <td><code>registered:id</code></td>
              <td><code>POST ${esc(schema.prefix)}/api/invoke</code></td>
              <td>Call <code>Admin.register("id", handler, ...)</code> in <code>bootstrap.py</code> or any Python module.</td>
              <td><span class="badge b-get">Admin Only</span></td>
            </tr>
          </tbody>
        </table></div>
      </div>

      <div class="card">
        <div class="card-head"><span>Automatic Convention Discovery &amp; Smart Inference</span><span>auto_discover=True</span></div>
        <div class="pad">
          <div class="doc-sub">${svgIcon('layers', 14)}<span>Zero-Config Convention Matching</span></div>
          <p class="muted" style="margin:0 0 8px">Even without an explicit <code>@admin</code> decorator, any <code>@route</code> endpoint or public RPC is auto-discovered when <strong>any</strong> of these match:</p>
          <ul style="margin:0 0 14px;padding-left:20px;line-height:1.8">
            <li>Route path equals or starts with <code>/admin</code> or <code>/api/admin</code>, or contains <code>/admin/</code></li>
            <li>Function name starts with <code>admin_</code>, or its file lives inside an <code>/admin/</code> folder</li>
            <li>Function carries <code>@auth("...admin...")</code> (any ability name containing <code>admin</code>)</li>
          </ul>
          <div class="doc-callout">
            <strong>Plain helper safety:</strong> Plain <code>.lynpy</code> helper functions with neither <code>@route</code> nor JSX callers are <strong>never</strong> guessed by convention — they only appear when explicitly decorated with <code>@admin(...)</code>.
          </div>

          <div class="doc-sub">${svgIcon('terminal', 14)}<span>How Unspecified Metadata Is Inferred</span></div>
          <div class="tbl-wrap" style="border:1px solid var(--border);border-radius:3px;margin:8px 0 14px"><table>
            <thead><tr><th>Property</th><th>Inference Rule When Omitted</th></tr></thead>
            <tbody>
              <tr><td><code>group</code></td><td>First non-placeholder URL segment after skipping leading <code>api</code> / <code>admin</code> (e.g. <code>/api/admin/reports/summary</code> -> <strong>Reports</strong>); for RPCs, the parent directory name (skipping <code>ui</code>, <code>api</code>, <code>actions</code>, <code>admin</code>); fallback <strong>General</strong>.</td></tr>
              <tr><td><code>type</code></td><td>
                1) <code>UploadedFile</code> + <code>import|csv|bulk</code> (or <code>import_*</code>) -> <code>import</code><br>
                2) Name matches <code>stats|metrics|kpi|summary|overview|counts</code> -> <code>stats</code><br>
                3) Name matches <code>audit|log|logs|activity|activities|events|feed|history</code> -> <code>log</code><br>
                4) Name matches <code>chart|breakdown|series|trend|distribution</code> -> <code>chart</code><br>
                5) Name matches <code>health|status|info|config|detail|inspect|get_|show_</code> -> <code>detail</code><br>
                6) HTTP <code>GET</code> or <code>list_|all_|search_|find_|browse_|fetch_</code> -> <code>table</code><br>
                7) HTTP <code>DELETE</code> or <code>delete_|remove_|purge_|prune_|clear_|reset_|flush_|run_|trigger_|dispatch_|revoke_|suspend_|ban_</code> -> <code>action</code><br>
                8) Otherwise: <code>form</code> if it accepts parameters, else <code>action</code>.
              </td></tr>
              <tr><td><code>danger</code> &amp; <code>confirm</code></td><td>Auto-enabled for HTTP <code>DELETE</code> or names matching <code>delete|remove|purge|prune|flush|revoke|reset|drop|destroy|ban|suspend</code>, with default prompt <code>"Are you sure you want to run &lt;Title&gt;?"</code>.</td></tr>
              <tr><td><code>title</code></td><td>Humanized function name (e.g. <code>list_admin_users</code> -> <strong>List Admin Users</strong>).</td></tr>
              <tr><td><code>description</code></td><td>First summary line extracted from the function's Python docstring.</td></tr>
              <tr><td><code>auto_load</code></td><td><code>True</code> by default for <code>table</code>, <code>stats</code>, <code>log</code>, <code>detail</code>, and <code>chart</code> <strong>only when no required parameter lacks a default</strong>; <code>False</code> for <code>form</code>, <code>action</code>, <code>import</code>, <code>custom</code>.</td></tr>
              <tr><td><code>ability</code></td><td>Falls back to <code>@auth("ability")</code> or enforced <code>@permission("key")</code> automatically if <code>@admin(ability=...)</code> is omitted.</td></tr>
            </tbody>
          </table></div>

          <div class="doc-sub">${svgIcon('shield', 14)}<span>Controlling Discovery Scope</span></div>
          ${docCodeBlock(`from lyn import admin, route

# 1. Exclude a specific /api/admin/* route from /_lyn/admin
@admin(hidden=True)
@route("/api/admin/internal-webhook", method="POST")
def internal_webhook():
    return {"ok": True}

# 2. Require explicit @admin decorators only (disable convention guessing)
app.admin(ability="admin", auto_discover=False)

# 3. Surface EVERY endpoint and RPC in the entire application
app.admin(ability="admin", include_all=True)`)}
        </div>
      </div>`;
  } else if (valid === 'attributes') {
    content = `
      <div class="card">
        <div class="card-head"><span>@admin(...) Decorator Reference</span><span>lyn.admin (all 15 keyword parameters)</span></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Parameter</th><th>Type</th><th>Default</th><th>Behavior</th></tr></thead>
          <tbody>
            <tr><td><code>group</code></td><td><code>str</code></td><td><code>"General"</code></td><td>Top-level tab name. Every distinct group becomes a tab in the topbar.</td></tr>
            <tr><td><code>type</code></td><td><code>str</code></td><td><code>Admin.ACTION</code></td><td>Renderer: <code>table</code>, <code>stats</code>, <code>chart</code>, <code>log</code>, <code>detail</code>, <code>form</code>, <code>import</code>, <code>action</code>, or <code>custom</code>.</td></tr>
            <tr><td><code>title</code></td><td><code>str | None</code></td><td><code>None</code></td><td>Card &amp; sidebar display title. Defaults to humanized function name.</td></tr>
            <tr><td><code>description</code></td><td><code>str</code></td><td><code>""</code></td><td>Subtitle under the card header. Falls back to the first line of the function docstring.</td></tr>
            <tr><td><code>icon</code></td><td><code>str</code></td><td><code>""</code></td><td>Built-in SVG icon key (e.g. <code>"upload"</code>, <code>"users"</code>, <code>"shield"</code>). Defaults to the panel type's icon.</td></tr>
            <tr><td><code>order</code></td><td><code>int</code></td><td><code>100</code></td><td>Sort priority within its group tab (lower numbers appear first; ties sort by title).</td></tr>
            <tr><td><code>group_order</code></td><td><code>int | None</code></td><td><code>None</code></td><td>Optional tab-level sort priority when not explicitly configured via <code>Admin.group()</code>.</td></tr>
            <tr><td><code>ability</code></td><td><code>str | None</code></td><td><code>None</code></td><td>Per-item <code>Auth.can(ability)</code> / Permission Object gate. Hides item from schema &amp; blocks direct invoke with HTTP 403.</td></tr>
            <tr><td><code>fields</code></td><td><code>dict</code></td><td><code>{}</code></td><td>Per-parameter UI overrides keyed by Python parameter name (<code>type</code>, <code>label</code>, <code>options</code>, <code>placeholder</code>, <code>help</code>, <code>default</code>, <code>required</code>, <code>min</code>, <code>max</code>, <code>step</code>, <code>rows</code>).</td></tr>
            <tr><td><code>columns</code></td><td><code>list[str]</code></td><td><code>[]</code></td><td>Preferred column order for <code>Admin.TABLE</code>, and CSV header columns for <code>Admin.IMPORT</code>'s <strong>Download Template CSV</strong> button.</td></tr>
            <tr><td><code>confirm</code></td><td><code>str | None</code></td><td><code>None</code></td><td>Displays an inline amber confirmation bar with this message before invoking.</td></tr>
            <tr><td><code>danger</code></td><td><code>bool</code></td><td><code>False</code></td><td>Styles the submit button red (<code>.btn.danger</code>) for destructive operations.</td></tr>
            <tr><td><code>auto_load</code></td><td><code>bool | None</code></td><td><code>None</code></td><td><code>None</code> auto-loads read-only types without required args. Set <code>True</code> or <code>False</code> to override explicitly.</td></tr>
            <tr><td><code>submit_label</code></td><td><code>str | None</code></td><td><code>None</code></td><td>Custom button label (defaults: <code>Load</code>, <code>Fetch</code>, <code>Submit</code>, <code>Run Action</code>, <code>Import CSV</code>, <code>Execute</code>).</td></tr>
            <tr><td><code>hidden</code></td><td><code>bool</code></td><td><code>False</code></td><td>Excludes the endpoint/RPC from <code>/_lyn/admin</code> even when convention discovery or <code>include_all</code> matches.</td></tr>
          </tbody>
        </table></div>
      </div>

      <div class="card">
        <div class="card-head"><span>Programmatic APIs — Admin.group() &amp; Admin.register()</span><span>For bootstrap.py &amp; plain Python modules</span></div>
        <div class="pad">
          <p class="muted" style="margin-top:0">Use <code>Admin.group()</code> to configure tab metadata in one place, and <code>Admin.register()</code> to expose lambdas, functions, or service callables living outside <code>.lynpy</code> files:</p>
          ${docCodeBlock(`from lyn import Admin, Cache

# Configure tab order, SVG icon, and subtitle
Admin.group(
    "Operations",
    icon="settings",
    order=40,
    description="Cache flushing, queue maintenance, and diagnostics",
)

# Register any Python callable directly
def flush_app_cache(tag: str = "all", dry_run: bool = False):
    if not dry_run:
        Cache.clear()
    return {"tag": tag, "dryRun": dry_run, "flushed": not dry_run}

Admin.register(
    "flush_app_cache",
    flush_app_cache,
    group="Operations",
    type=Admin.ACTION,
    title="Flush Application Cache",
    description="Clear cached entries by tag",
    icon="terminal",
    order=10,
    ability="admin",
    fields={
        "tag": {"type": "select", "options": ["all", "routes", "views", "queries"]},
        "dry_run": {"type": "checkbox", "label": "Preview without clearing"},
    },
    confirm="Flush selected cache entries now?",
    danger=True,
    submit_label="Flush Cache",
)`)}
        </div>
      </div>

      <div class="card">
        <div class="card-head"><span>Mounting &amp; Configuring app.admin(...)</span><span>All 10 parameters</span></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Parameter</th><th>Type</th><th>Default</th><th>Description</th></tr></thead>
          <tbody>
            <tr><td><code>guard</code></td><td><code>Callable[[Request], bool] | None</code></td><td><code>None</code></td><td>Custom request predicate. Must return strictly <code>True</code>; otherwise returns 403.</td></tr>
            <tr><td><code>ability</code></td><td><code>str | None</code></td><td><code>None</code></td><td>Requires <code>Auth.can(ability)</code>. Unauthenticated users see the login screen (or redirect if <code>built_in_login=False</code>).</td></tr>
            <tr><td><code>authenticate</code></td><td><code>Callable | None</code></td><td><code>None</code></td><td>Custom login verifier <code>(identity, password[, req])</code> returning a user dict, <code>True</code>, or <code>None</code>/<code>False</code>.</td></tr>
            <tr><td><code>title</code></td><td><code>str</code></td><td><code>"Lyn Admin"</code></td><td>Console title displayed in the topbar, page <code>&lt;title&gt;</code>, and login card.</td></tr>
            <tr><td><code>built_in_login</code></td><td><code>bool</code></td><td><code>True</code></td><td>Render the built-in Studio-styled login page vs. HTTP 302 redirecting guests to <code>Auth.login_redirect()</code>.</td></tr>
            <tr><td><code>require_login</code></td><td><code>bool | None</code></td><td><code>None</code></td><td>Force login even in dev loopback mode (<code>True</code>) or let loopback dev browse directly (<code>False</code>). Default <code>None</code> auto-enables login when an auth backend is configured.</td></tr>
            <tr><td><code>auto_discover</code></td><td><code>bool</code></td><td><code>True</code></td><td>Enable zero-config discovery for <code>/api/admin*</code>, <code>admin_*</code>, <code>/admin/</code>, and <code>@auth("...admin...")</code>.</td></tr>
            <tr><td><code>include_all</code></td><td><code>bool</code></td><td><code>False</code></td><td>Discover every endpoint and public RPC in the project (except those with <code>hidden=True</code>).</td></tr>
            <tr><td><code>allowed_hosts</code></td><td><code>list[str]</code></td><td><code>[]</code></td><td>Explicit Host header allow-list (merged with comma-separated <code>LYN_ADMIN_HOSTS</code> env var).</td></tr>
            <tr><td><code>prefix</code></td><td><code>str</code></td><td><code>"/_lyn/admin"</code></td><td>Custom mount URL prefix (e.g. <code>"/internal/admin"</code>).</td></tr>
          </tbody>
        </table></div>
      </div>`;
  } else if (valid === 'groups') {
    content = `
      <div class="card">
        <div class="card-head"><span>Grouping Items into Tabs &amp; Sort Precedence</span></div>
        <div class="pad">
          <p class="muted" style="margin-top:0">Every distinct <code>group=</code> value becomes a top-level tab in the topbar and a clickable card on the Overview screen. Group names are matched case-insensitively when merging <code>Admin.group(...)</code> metadata with item decorators.</p>
          <div class="doc-sub">${svgIcon('layers', 14)}<span>Sorting Rules</span></div>
          <ul style="margin:4px 0 14px;padding-left:20px;line-height:1.8">
            <li><strong>Tab order:</strong> <code>Admin.group(..., order=N)</code> wins first; otherwise the lowest <code>group_order</code> among items in that group; otherwise the lowest item <code>order</code>; ties break alphabetically by group name.</li>
            <li><strong>Item order inside a tab:</strong> Ascending <code>order</code> (default <code>100</code>), then alphabetical by <code>title</code>.</li>
            <li><strong>Auto-icon fallback:</strong> When <code>icon</code> is omitted, group tabs infer an SVG icon from their name: <code>dash</code>/<code>over</code> -> <code>dashboard</code>, <code>user</code>/<code>team</code>/<code>member</code> -> <code>users</code>, <code>task</code>/<code>audit</code>/<code>order</code> -> <code>tasks</code>, <code>op</code>/<code>maint</code>/<code>sys</code>/<code>set</code> -> <code>settings</code>, <code>mail</code>/<code>notif</code> -> <code>mail</code>, <code>db</code>/<code>data</code> -> <code>database</code>, else <code>folder</code>.</li>
          </ul>
          ${docCodeBlock(`from lyn import Admin

# Define tabs cleanly once in bootstrap.py
Admin.group("Dashboard", icon="dashboard", order=1, description="Real-time KPIs and breakdowns")
Admin.group("Users & Team", icon="users", order=2, description="Manage accounts, roles, and CSV import")
Admin.group("Tasks & Audit", icon="tasks", order=3, description="Directory search and audit stream")
Admin.group("Operations", icon="settings", order=4, description="Diagnostics and maintenance commands")`)}
        </div>
      </div>

      <div class="card">
        <div class="card-head"><span>Interactive Built-in SVG Icon Gallery</span><span>${iconKeys.length} icons · click any icon to copy key</span></div>
        <div class="pad">
          <p class="muted" style="margin-top:0">Lyn Admin uses crisp inline SVG icons only (zero emojis). Click any tile below to copy its icon name for <code>Admin.group(..., icon="...")</code> or <code>@admin(icon="...")</code>:</p>
          <div class="icon-grid">${iconKeys.map(k => `<button type="button" class="icon-tile" onclick="copyIconName(this, ${jsArg(k)})" title="Click to copy '${esc(k)}'">${svgIcon(k, 16)}<span>${esc(k)}</span></button>`).join('')}</div>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><span>Tab Ergonomics &amp; Automatic Sibling Refresh</span></div>
        <div class="pad">
          <ul style="margin:0;padding-left:20px;line-height:1.85">
            <li><strong>Automatic sibling refresh:</strong> Whenever a <code>form</code>, <code>action</code>, or <code>import</code> succeeds inside a group tab, every auto-loaded read panel (<code>table</code>, <code>stats</code>, <code>chart</code>, <code>log</code>, <code>detail</code>) in that same group automatically re-fetches so your UI stays immediately in sync.</li>
            <li><strong>Focus mode:</strong> Click <strong>Focus</strong> on any card (or select an item in the left sidebar) to isolate that single endpoint/RPC with a bookmarkable URL hash (<code>#group/item:...</code>).</li>
            <li><strong>Raw JSON inspection:</strong> Every executed panel includes a <strong>Raw JSON</strong> / <strong>View Rendered</strong> toggle plus HTTP status code and latency timing (<code>HTTP 200 · 14.2 ms</code>).</li>
            <li><strong>Contextual Tab Docs:</strong> Click <strong>Tab Docs</strong> in any group tab header to inspect the exact items, configuration, and copyable boilerplate for that tab.</li>
          </ul>
        </div>
      </div>`;
  } else if (valid === 'types') {
    content = `
      <div class="card">
        <div class="card-head"><span>All 9 Admin Panel Types</span><span>lyn.Admin constants</span></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Constant</th><th>Value</th><th>Default Auto-Load</th><th>Rendered UI</th><th>Expected Return Shape</th></tr></thead>
          <tbody>
            <tr><td><code>Admin.STATS</code></td><td><code>"stats"</code></td><td><span class="badge b-get">Yes</span></td><td>KPI stat grid + boolean colors + nested sub-tables</td><td>Flat scalar dict + optional nested lists of row dicts</td></tr>
            <tr><td><code>Admin.TABLE</code></td><td><code>"table"</code></td><td><span class="badge b-get">Yes</span></td><td>Searchable, sortable, paginated (25/pg) table + Export/Import CSV</td><td>List of row dicts, or wrapper dict with <code>items</code>/<code>data</code>/<code>rows</code>/etc.</td></tr>
            <tr><td><code>Admin.CHART</code></td><td><code>"chart"</code></td><td><span class="badge b-get">Yes</span></td><td>Proportional horizontal bars with share % &amp; optional custom colors</td><td>List of <code>{"label", "value", "color"?}</code> or flat <code>{"key": number}</code> dict</td></tr>
            <tr><td><code>Admin.LOG</code></td><td><code>"log"</code></td><td><span class="badge b-get">Yes</span></td><td>Chronological audit stream with live log filter &amp; status badges</td><td>List of event/log dicts (same unwrapping as <code>TABLE</code>)</td></tr>
            <tr><td><code>Admin.DETAIL</code></td><td><code>"detail"</code></td><td><span class="badge b-get">Yes</span></td><td>Two-column key/value property inspector + nested JSON blocks</td><td>JSON dict object</td></tr>
            <tr><td><code>Admin.FORM</code></td><td><code>"form"</code></td><td><span class="badge b-warn">No</span></td><td>Auto-generated typed form + HTTP 422 inline field errors</td><td>Any JSON dict/list (refreshes sibling auto-load panels)</td></tr>
            <tr><td><code>Admin.IMPORT</code></td><td><code>"import"</code></td><td><span class="badge b-warn">No</span></td><td>.csv dropzone, Paste CSV, live preview, Download Template, Dry Run</td><td>Summary dict (rendered as KPI stats + nested error/created tables)</td></tr>
            <tr><td><code>Admin.ACTION</code></td><td><code>"action"</code></td><td><span class="badge b-warn">No</span></td><td>Operational trigger + optional <code>danger</code> button &amp; inline <code>confirm</code></td><td>Any JSON summary (refreshes sibling auto-load panels)</td></tr>
            <tr><td><code>Admin.CUSTOM</code></td><td><code>"custom"</code></td><td><span class="badge b-warn">No</span></td><td>Smart fallback (table if rows, detail if dict, else JSON)</td><td>Any JSON value</td></tr>
          </tbody>
        </table></div>
      </div>

      <div class="doc-grid2">
        <div class="card" style="margin-bottom:0">
          <div class="card-head"><span>Admin.STATS Return Shape</span><span class="badge b-get">stats</span></div>
          <div class="pad">
            <p class="muted" style="margin-top:0">Top-level scalar properties render as KPI <code>.stat</code> cards (booleans color green <strong>Yes</strong> / red <strong>No</strong>). Any top-level list of dicts automatically renders below as a labeled breakdown table:</p>
            ${docCodeBlock(`return {
    "ok": True,
    "totalUsers": 48,
    "completionPct": 84,
    # Optional nested list -> automatic sub-table!
    "columns": [
        {"name": "In Progress", "count": 4, "exceeded": True},
        {"name": "Done",        "count": 19, "exceeded": False},
    ],
}`)}
          </div>
        </div>
        <div class="card" style="margin-bottom:0">
          <div class="card-head"><span>Admin.TABLE &amp; Admin.LOG Return Shape</span><span class="badge b-post">table / log</span></div>
          <div class="pad">
            <p class="muted" style="margin-top:0">Return either a plain list of row dicts OR a dict wrapping rows under any of these auto-detected keys: <code>items</code>, <code>data</code>, <code>rows</code>, <code>records</code>, <code>entries</code>, <code>logs</code>, <code>events</code>, <code>users</code>, <code>tasks</code>, <code>results</code> (or the first list value):</p>
            ${docCodeBlock(`return {
    "total": 2,
    "items": [
        {"id": 1, "name": "Maya Lin", "role": "admin", "status": "active"},
        {"id": 2, "name": "Lucas Roy", "role": "member", "status": "pending"},
    ],
}`)}
          </div>
        </div>
        <div class="card" style="margin-bottom:0">
          <div class="card-head"><span>Admin.CHART Return Shape</span><span class="badge b-get">chart</span></div>
          <div class="pad">
            <p class="muted" style="margin-top:0">Auto-detects label key (<code>label</code>, <code>name</code>, <code>title</code>, <code>category</code>, <code>status</code>, <code>column</code>, <code>role</code>, <code>key</code>), value key (<code>value</code>, <code>count</code>, <code>total</code>, <code>amount</code>, <code>points</code>, <code>score</code>, <code>pct</code>), and optional CSS <code>color</code>:</p>
            ${docCodeBlock(`return [
    {"label": "To Do",       "value": 12, "color": "#0ea5e9"},
    {"label": "In Progress", "value": 8,  "color": "#f59e0b"},
    {"label": "Done",        "value": 28, "color": "#10b981"},
]`)}
          </div>
        </div>
        <div class="card" style="margin-bottom:0">
          <div class="card-head"><span>Admin.DETAIL &amp; Admin.ACTION</span><span class="badge b-warn">detail / action</span></div>
          <div class="pad">
            <p class="muted" style="margin-top:0"><code>DETAIL</code> renders a two-column key/value table with nested dicts formatted as scrollable JSON. <code>ACTION</code> supports <code>danger=True</code> and an inline amber <code>confirm=</code> prompt before firing:</p>
            ${docCodeBlock(`@admin(
    group="Operations",
    type=Admin.ACTION,
    title="Prune Live Events",
    confirm="Delete expired live() cursor records now?",
    danger=True,
    submit_label="Prune Events",
)
def admin_prune_live_events(older_than_seconds: int = 3600):
    return {"ok": True, "pruned": 42}`)}
          </div>
        </div>
      </div>

      <div class="card" style="margin-top:14px">
        <div class="card-head"><span>Live Semantic Badge Auto-Coloring</span><span>In Tables, Logs, Stats &amp; Detail cells</span></div>
        <div class="pad">
          <p class="muted" style="margin-top:0">Cell values matching common status or severity keywords are automatically highlighted with semantic badges (booleans render green <code>true</code> / red <code>false</code>):</p>
          <div class="doc-sub" style="font-size:12px">Positive / Healthy (green)</div>
          <div class="badge-list">${['active','completed','ok','done','open','enabled','pass','admin','approved','true'].map(w => `<span class="badge b-get">${w}</span>`).join('')}</div>
          <div class="doc-sub" style="font-size:12px">In-Flight / Caution (amber)</div>
          <div class="badge-list">${['pending','warning','warn','medium','lead','delayed','in progress','draft'].map(w => `<span class="badge b-warn">${w}</span>`).join('')}</div>
          <div class="doc-sub" style="font-size:12px">Error / Destructive / High Priority (red)</div>
          <div class="badge-list">${['failed','error','deleted','blocked','suspended','rejected','critical','high','false'].map(w => `<span class="badge b-err">${w}</span>`).join('')}</div>
        </div>
      </div>`;
  } else if (valid === 'fields') {
    content = `
      <div class="card">
        <div class="card-head"><span>How Python Parameters Bind Across Transports</span></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Parameter Role</th><th>Transport Source</th><th>Example</th></tr></thead>
          <tbody>
            <tr><td>Route placeholder <code>{user_id}</code></td><td>URL Path substitution</td><td><code>@route("/api/admin/users/{user_id}/role", method="PATCH")</code> -> URL-encoded into path</td></tr>
            <tr><td><code>GET</code> / <code>DELETE</code> endpoint params</td><td>URL Query string</td><td><code>?role=admin&amp;search=maya</code> (empty optional fields omitted)</td></tr>
            <tr><td><code>POST</code> / <code>PUT</code> / <code>PATCH</code> params</td><td>JSON request body</td><td><code>{"name":"Ada","email":"ada@example.com"}</code></td></tr>
            <tr><td><code>file: UploadedFile</code> + sibling args</td><td><code>multipart/form-data</code></td><td>File bound to <code>UploadedFile</code>; sibling <code>int</code>/<code>float</code>/<code>bool</code> params auto-coerced</td></tr>
            <tr><td>Public RPC &amp; Admin-Only RPC params</td><td>Named <code>args</code> object</td><td>Sent as JSON <code>{fn/id, args: {...}}</code> to <code>/_lyn/rpc</code> or <code>${esc(schema.prefix)}/api/invoke</code></td></tr>
            <tr><td><code>req: Request</code></td><td><em>Server-injected (hidden)</em></td><td>Automatically supplied by Lyn — never rendered as a form input</td></tr>
          </tbody>
        </table></div>
      </div>

      <div class="card">
        <div class="card-head"><span>Automatic Python-Type &amp; Parameter-Name Input Inference</span></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Python Type or Parameter Name Pattern</th><th>Inferred Control</th><th>Notes</th></tr></thead>
          <tbody>
            <tr><td><code>flag: bool</code></td><td><code>checkbox</code></td><td>Always submitted as boolean (coerced on multipart forms too)</td></tr>
            <tr><td><code>n: int</code> / <code>x: float</code></td><td><code>number</code></td><td>Auto-sets <code>step="1"</code> for <code>int</code>, <code>step="any"</code> for <code>float</code></td></tr>
            <tr><td><code>payload: list</code> / <code>dict</code></td><td><code>json</code> (<code>&lt;textarea&gt;</code>)</td><td>Validated and parsed with <code>JSON.parse()</code> before sending</td></tr>
            <tr><td><code>file: UploadedFile</code></td><td><code>file</code> / CSV Dropzone</td><td>Uses interactive CSV Dropzone on <code>Admin.IMPORT</code>, standard file input elsewhere</td></tr>
            <tr><td>Name contains <code>password</code>, <code>passwd</code>, <code>secret</code>, <code>token</code></td><td><code>password</code></td><td>Masked input</td></tr>
            <tr><td>Name contains <code>email</code></td><td><code>email</code></td><td>Email input</td></tr>
            <tr><td>Name matches <code>date</code>, <code>*_date</code>, <code>due_date</code>, <code>start_date</code>, <code>end_date</code></td><td><code>date</code></td><td>Native date picker</td></tr>
            <tr><td>Name matches <code>url</code>, <code>*_url</code>, <code>website</code>, <code>endpoint</code>, <code>webhook</code></td><td><code>url</code></td><td>URL input</td></tr>
            <tr><td>Name contains <code>body</code>, <code>content</code>, <code>description</code>, <code>notes</code>, <code>bio</code>, <code>message</code>, <code>reason</code>, <code>sql</code>, <code>json</code>, <code>payload</code>, <code>markdown</code>, <code>html</code></td><td><code>textarea</code></td><td>Full-width multi-line text area</td></tr>
            <tr><td>Anything else</td><td><code>text</code></td><td>Standard single-line text input</td></tr>
          </tbody>
        </table></div>
      </div>

      <div class="card">
        <div class="card-head"><span>Field Override Schema (fields={...}) &amp; HTTP 422 Validation</span></div>
        <div class="pad">
          <div class="tbl-wrap" style="border:1px solid var(--border);border-radius:3px;margin-bottom:14px"><table>
            <thead><tr><th>Key</th><th>Type</th><th>Effect</th></tr></thead>
            <tbody>
              <tr><td><code>type</code></td><td><code>str</code></td><td>Force input type: <code>text</code>, <code>email</code>, <code>password</code>, <code>number</code>, <code>date</code>, <code>url</code>, <code>textarea</code>, <code>select</code>, <code>checkbox</code>, <code>json</code>, <code>file</code>.</td></tr>
              <tr><td><code>label</code></td><td><code>str</code></td><td>Custom field label (defaults to humanized parameter name).</td></tr>
              <tr><td><code>options</code></td><td><code>list | dict</code></td><td>Turns the field into a <code>&lt;select&gt;</code> automatically. Accepts 3 formats: <code>["admin", "member"]</code>, <code>{"admin": "Administrator"}</code>, or <code>[{"value": "1", "label": "One"}]</code>.</td></tr>
              <tr><td><code>placeholder</code> / <code>help</code></td><td><code>str</code></td><td>Input placeholder text and muted caption rendered below the control.</td></tr>
              <tr><td><code>default</code> / <code>required</code></td><td><code>Any</code> / <code>bool</code></td><td>Override the Python default value or required asterisk flag.</td></tr>
              <tr><td><code>min</code> / <code>max</code> / <code>step</code> / <code>rows</code></td><td><code>int|float|str</code></td><td>HTML numeric bounds/step or <code>&lt;textarea rows&gt;</code> height.</td></tr>
            </tbody>
          </table></div>
          <div class="doc-sub">${svgIcon('check', 14)}<span>Inline HTTP 422 Field Validation</span></div>
          <p class="muted" style="margin:0 0 8px">Admin forms render with <code>novalidate</code> so server-side <code>validate(...)</code> errors (HTTP <code>422</code> with <code>{errors: {field: [...]}}</code>) highlight the exact invalid fields inline without wiping user input:</p>
          ${docCodeBlock(`@admin(
    group="Users",
    type=Admin.FORM,
    title="Update Member Role",
    fields={
        "user_id": {"label": "User ID", "min": 1, "help": "Pick an ID from the table above"},
        "role": {"options": {"admin": "Administrator", "lead": "Team Lead", "member": "Member"}},
    },
)
@auth("admin")
@route("/api/admin/users/{user_id}/role", method="PATCH")
def update_user_role(user_id: int, role: str):
    clean = validate(
        {"user_id": user_id, "role": role},
        {"user_id": "required|int|min:1", "role": "required|in:admin,lead,member"},
    )
    # Update user and return JSON; sibling tables auto-refresh!
    return {"updated": clean}`)}
        </div>
      </div>`;
  } else if (valid === 'csv') {
    content = `
      <div class="card">
        <div class="card-head"><span>Built-in CSV Import &amp; Export Workflow</span><span class="badge b-warn">Admin.IMPORT</span></div>
        <div class="pad">
          <p class="muted" style="margin-top:0">Declare an endpoint with <code>type=Admin.IMPORT</code> and a <code>file: UploadedFile</code> parameter to unlock the complete CSV import studio inside any group tab:</p>
          <div class="doc-flow">
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('download', 13)}<span>Download Template</span></div>
              <div class="doc-step-body">Declaring <code>columns=["name", "email", ...]</code> automatically enables a <strong>Download Template CSV</strong> button with pre-filled headers.</div>
            </div>
            <div class="doc-arrow">${svgIcon('arrow-right', 15)}</div>
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('upload', 13)}<span>Upload or Paste CSV</span></div>
              <div class="doc-step-body">Users can drag-and-drop a <code>.csv</code> file, browse disk, or switch to <strong>Paste CSV</strong> (converted to a <code>multipart/form-data</code> file upload automatically).</div>
            </div>
            <div class="doc-arrow">${svgIcon('arrow-right', 15)}</div>
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('spreadsheet', 13)}<span>Live Preview</span></div>
              <div class="doc-step-body">An RFC-4180 client-side parser previews sample rows + row/column counts before anything touches the database.</div>
            </div>
            <div class="doc-arrow">${svgIcon('arrow-right', 15)}</div>
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('check', 13)}<span>Dry Run &amp; Sync</span></div>
              <div class="doc-step-body">Supports <code>dry_run: bool</code> validation passes, renders summary KPI cards + error tables, and auto-refreshes sibling tables.</div>
            </div>
          </div>
          <div class="doc-callout ok">
            <strong>Automatic Table Pairing:</strong> Whenever an <code>Admin.TABLE</code> and an <code>Admin.IMPORT</code> share the same <code>group</code>, the table toolbar automatically shows an <strong>Import CSV</strong> jump button right beside <strong>Export CSV</strong>.
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><span>Production-Ready CSV Import Endpoint Recipe</span><span>POST /api/admin/users/import</span></div>
        <div class="pad">
          ${docCodeBlock(`import csv
import io
from lyn import Admin, Auth, Db, UploadedFile, ValidationError, admin, auth, route

@admin(
    group="Users & Team",
    type=Admin.IMPORT,
    title="Import Members CSV",
    description="Bulk import accounts from a .csv file or pasted rows (supports Dry Run)",
    icon="upload",
    order=4,
    columns=["name", "email", "role"],
    submit_label="Import CSV",
    fields={
        "dry_run": {"type": "checkbox", "label": "Dry run (validate without saving)", "default": False},
    },
)
@auth("admin")
@route("/api/admin/users/import", method="POST")
def import_admin_users(file: UploadedFile, dry_run: bool = False):
    file.validate(max_bytes=2_097_152, extensions=["csv", "txt"])
    raw = file.text().lstrip("\\ufeff")
    reader = csv.DictReader(io.StringIO(raw))
    if not reader.fieldnames:
        raise ValidationError({"file": ["CSV must include a header row and at least one data row."]})

    imported, skipped = 0, 0
    created, errors = [], []
    for idx, row in enumerate(reader, start=2):
        name = (row.get("name") or "").strip()
        email = (row.get("email") or "").strip().lower()
        role = (row.get("role") or "member").strip().lower()
        if not name or "@" not in email:
            skipped += 1
            errors.append({"row": idx, "email": email, "reason": "Invalid name or email"})
            continue
        if Db.table("users").where("email", email).first() is not None:
            skipped += 1
            errors.append({"row": idx, "email": email, "reason": "Email already exists"})
            continue
        uid = None if dry_run else Db.table("users").insert({
            "name": name, "email": email, "role": role,
            "password": Auth.hash_password("changeme123"),
        })
        imported += 1
        created.append({"row": idx, "id": uid, "name": name, "email": email, "role": role})

    # Scalars render as KPI cards; created/errors render as nested tables!
    return {
        "dryRun": dry_run,
        "totalRows": imported + skipped,
        "imported": imported,
        "skipped": skipped,
        "created": created,
        "errors": errors,
    }`)}
        </div>
      </div>`;
  } else if (valid === 'rbac') {
    content = `
      <div class="card">
        <div class="card-head"><span>Granular Access Control — Permission Objects, Roles &amp; User Groups</span><button class="btn sec sm" onclick="switchTab('rbac', 'roles')">${svgIcon('shield', 12)}<span>Open Access Control Tab</span></button></div>
        <div class="pad">
          <p class="muted" style="margin-top:0">Lyn supports fine-grained, zero-boilerplate RBAC where developers declare named <strong>Permission Objects</strong> directly in <code>.lynpy</code> components and JSX, while administrators create <strong>Roles</strong>, check granular permissions on each role, and assign Roles to <strong>User Groups</strong> in the <strong>Access Control</strong> tab.</p>
          <div class="doc-flow">
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('key', 13)}<span>1. Permission Objects</span></div>
              <div class="doc-step-body">Auto-discovered from <code>&lt;div permission="key"&gt;</code>, <code>@permission("key")</code>, <code>isAllowed("key")</code> / <code>is_allowed("key")</code>, or <code>Permissions.define()</code>.</div>
            </div>
            <div class="doc-arrow">${svgIcon('arrow-right', 15)}</div>
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('shield', 13)}<span>2. Admin Roles</span></div>
              <div class="doc-step-body">Admins create Roles (e.g. <em>Sprint Lead</em>, <em>Billing Ops</em>) and check individual Permission Objects or wildcards (<code>tasks.*</code>, <code>*</code>).</div>
            </div>
            <div class="doc-arrow">${svgIcon('arrow-right', 15)}</div>
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('users', 13)}<span>3. User Groups</span></div>
              <div class="doc-step-body">Admins create User Groups (e.g. <em>Engineering</em>), assign one or more Roles to the group, and add Users to the group.</div>
            </div>
            <div class="doc-arrow">${svgIcon('arrow-right', 15)}</div>
            <div class="doc-step">
              <div class="doc-step-title">${svgIcon('check', 13)}<span>4. SSR + Browser Eval</span></div>
              <div class="doc-step-body">Enforced server-side during SSR/endpoints AND hydrated via <code>&lt;meta name="lyn-permissions"&gt;</code> for reactive browser updates.</div>
            </div>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><span>4 Ways Developers Define &amp; Enforce Permission Objects</span><span>Auto-discovered into Access Control</span></div>
        <div class="pad">
          <div class="doc-sub">${svgIcon('terminal', 14)}<span>1. JSX Element Tag &amp; Component Tag: &lt;div permission="key"&gt;</span></div>
          <p class="muted" style="margin:0 0 8px">Attach <code>permission="permission_key"</code> to any HTML element or component tag. Unauthorized elements are omitted cleanly from both SSR HTML and reactive browser renders (no <code>permission</code> attribute leaks to the DOM):</p>
          ${docCodeBlock(`# Guard any HTML tag or nested block
<div permission="tasks.delete" class="danger-zone">
    <button onClick={lambda: delete_task(task["id"])}>Delete Task</button>
</div>

# Guard a component tag directly
<SprintAnalyticsCard permission="analytics.view" project_id={project_id} />

# Supports OR permissions ("a|b") and dynamic expressions
<div permission="tasks.edit|tasks.manage">...</div>`)}

          <div class="doc-sub">${svgIcon('layers', 14)}<span>2. Component / Endpoint Decorator: @permission("key")</span></div>
          <p class="muted" style="margin:0 0 8px">Attach <code>@permission(...)</code> to a component (skips render or returns <code>fallback=</code> when denied), page component, <code>@route</code> endpoint, or RPC server function (returns HTTP 401/403):</p>
          ${docCodeBlock(`@permission(
    "analytics.view",
    label="View Sprint Analytics",
    group="Analytics",
    description="Access burndown & velocity charts",
    fallback="<p class='muted'>Analytics locked</p>",
)
def SprintAnalyticsCard(project_id: int):
    return <section class="card">...</section>`)}

          <div class="doc-sub">${svgIcon('form', 14)}<span>3. Top Component Body &amp; 4. JSX Flow: is_allowed() / isAllowed()</span></div>
          <p class="muted" style="margin:0 0 8px">Call <code>is_allowed("key")</code> or <code>isAllowed("key")</code> anywhere in the top Python body of a component, inside JSX <code>{...}</code> expressions (both SSR and reactive JS!), or inside server functions:</p>
          ${docCodeBlock(`def TaskHeader(task):
    # 3. Top component body
    can_manage = isAllowed("board.manage_columns")
    can_export = is_allowed("tasks.export")

    return (
        <header>
            <h2>{task["title"]}</h2>
            {/* 4. Inline JSX flow (works in SSR and reactive client re-renders) */}
            {<button onClick={open_create}>New Task</button> if isAllowed("tasks.create") else None}
            {<a href="/api/export">Export CSV</a> if is_allowed("tasks.export") else <span class="muted">Read-only</span>}
            {<button onClick={open_columns}>Configure Columns</button> if can_manage else None}
        </header>
    )`)}

          <div class="doc-callout ok">
            <strong>Wildcards &amp; Programmatic API:</strong> Granting <code>*</code> allows every permission; granting <code>tasks.*</code> allows every key under <code>tasks.</code>. You can also register permissions or seed roles programmatically in <code>bootstrap.py</code> via <code>Permissions.define()</code>, <code>Permissions.create_role()</code>, and <code>Permissions.create_user_group()</code>.
          </div>
        </div>
      </div>`;
  } else {
    content = `
      <div class="card">
        <div class="card-head"><span>Built-in Admin Routes &amp; Security Endpoints</span></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Endpoint</th><th>Purpose</th><th>Protection</th></tr></thead>
          <tbody>
            <tr><td><code>GET ${esc(schema.prefix)}</code></td><td>Admin Console SPA (or Login page when unauthenticated)</td><td>Host allow-list + Auth/Guard + <code>no-store</code> + <code>X-Frame-Options: DENY</code></td></tr>
            <tr><td><code>GET ${esc(schema.prefix)}/login</code></td><td>Standalone Studio-styled Sign-In screen (+ Localhost Admin Picker in dev)</td><td>Host allow-list + Loopback check</td></tr>
            <tr><td><code>POST ${esc(schema.prefix)}/api/login</code></td><td>Email/username + password authentication</td><td><code>X-Lyn-Admin: 1</code> + Same-Origin + Rate Limit (<code>10 / 60s</code> per IP) + Signed HttpOnly cookie</td></tr>
            <tr><td><code>POST ${esc(schema.prefix)}/api/dev-login</code></td><td>One-click localhost sign-in for <code>admin</code>-role accounts</td><td><strong>Strictly disabled in production</strong> + only at this computer, opened as <code>localhost</code> + admin-role verification</td></tr>
            <tr><td><code>POST ${esc(schema.prefix)}/api/logout</code></td><td>Clears Admin &amp; <code>Auth</code> session</td><td><code>X-Lyn-Admin: 1</code> + Same-Origin</td></tr>
            <tr><td><code>GET ${esc(schema.prefix)}/api/schema</code></td><td>Returns groups, items, params, and session metadata</td><td><code>X-Lyn-Admin: 1</code> + Same-Origin + Auth/Guard + Per-item ability filter</td></tr>
            <tr><td><code>POST ${esc(schema.prefix)}/api/invoke</code></td><td>Invokes admin-only <code>.lynpy</code> functions &amp; <code>Admin.register()</code> callables</td><td><code>X-Lyn-Admin: 1</code> + Same-Origin + Auth/Guard + Per-item ability + target <code>@auth</code>/<code>@permission</code>/<code>@rate_limit</code></td></tr>
          </tbody>
        </table></div>
      </div>

      <div class="card">
        <div class="card-head"><span>Credential Priority, Localhost Picker &amp; Production Recipes</span><span>Fail-closed in production</span></div>
        <div class="pad">
          <div class="doc-sub">${svgIcon('key', 14)}<span>Login Verification Order</span></div>
          <ol style="margin:4px 0 14px;padding-left:20px;line-height:1.8">
            <li><strong>Custom <code>authenticate=</code> callback</strong> passed to <code>app.admin(authenticate=lambda email, pw, req: ...)</code></li>
            <li><strong>Environment credentials</strong>: <code>LYN_ADMIN_PASSWORD_HASH</code> (preferred PBKDF2 hash from <code>Auth.hash_password()</code>) or <code>LYN_ADMIN_PASSWORD</code> + optional <code>LYN_ADMIN_EMAIL</code> / <code>LYN_ADMIN_USER</code> (defaults to <code>admin</code>)</li>
            <li><strong>Database <code>users</code> table via <code>Auth</code></strong>: queries <code>Auth.table_name()</code> and verifies against <code>Auth.password_column()</code> with constant-time dummy-hash protection</li>
          </ol>

          <div class="doc-callout warn">
            <strong>Localhost Dev Quick Admin Sign-In:</strong> When you open the console at this computer as <code>localhost</code>, <code>*.localhost</code>, <code>127.0.0.1</code> or <code>[::1]</code>, <code>APP_ENV</code> / <code>LYN_ENV</code> is not <code>production</code>, and no <code>LYN_ADMIN_PASSWORD</code>, <code>ability</code>, <code>guard</code> or <code>authenticate</code> is set, the login screen lists database accounts whose <code>role</code> is in <code>("admin", "super", "superadmin", "super_admin", "owner")</code> for one-click sign-in. Non-admin roles are excluded and rejected with 403, and the endpoint is completely disabled in production.
          </div>

          <div class="doc-sub">${svgIcon('shield', 14)}<span>Production Configuration (4 Supported Patterns)</span></div>
          <p class="muted" style="margin:0 0 8px">When <code>LYN_ENV=production</code> or <code>APP_ENV=production</code>, calling <code>app.admin()</code> without <code>ability</code>, <code>guard</code>, <code>authenticate</code>, or <code>LYN_ADMIN_PASSWORD*</code> raises <code>LynError</code> (fail-closed):</p>
          ${docCodeBlock(`# Option 1: Gate with Auth ability + built-in login screen (recommended)
app.admin(
    ability="admin",
    title="Acme Admin",
    allowed_hosts=["admin.acme.com"],  # or set LYN_ADMIN_HOSTS=admin.acme.com in .env
)

# Option 2: Redirect guests to your app's own /login route instead of built-in login
app.admin(ability="admin", built_in_login=False)

# Option 3: Custom credential verifier + custom URL prefix
app.admin(
    authenticate=lambda email, pw: verify_admin(email, pw),
    prefix="/internal/admin",
)

# Option 4: Environment-only admin login (no DB users table needed)
# In .env:
#   LYN_ADMIN_EMAIL=ops@acme.com
#   LYN_ADMIN_PASSWORD_HASH="pbkdf2$600000$..."  # Auth.hash_password("secret")
app.admin(title="Ops Console")`)}
        </div>
      </div>

      <div class="card">
        <div class="card-head"><span>Troubleshooting &amp; Common Gotchas</span><span>Quick Diagnostics</span></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Symptom</th><th>Cause</th><th>Fix</th></tr></thead>
          <tbody>
            <tr><td><strong>Endpoint did not appear in Admin</strong></td><td>Path isn't under <code>/api/admin*</code>, name doesn't start with <code>admin_</code>, or it has no <code>@admin</code> decorator (plain <code>.lynpy</code> helpers without <code>@route</code> require explicit <code>@admin</code>).</td><td>Add <code>@admin(group="...", type=Admin.TABLE)</code> on the function, or check <code>auto_discover</code> / <code>hidden=True</code>.</td></tr>
            <tr><td><strong>Table or Stats card did not auto-load</strong></td><td>One or more Python parameters are required with no default value, so Lyn waits for user input first.</td><td>Provide a default (e.g. <code>project: str = "SFL"</code>) or set <code>auto_load=True</code> on <code>@admin</code>.</td></tr>
            <tr><td><strong>Item visible in dev but missing in production</strong></td><td>Current signed-in user does not satisfy the item's <code>ability</code> or <code>@auth</code>/<code>@permission</code> gate.</td><td>Ensure the user passes <code>Auth.can(ability)</code>; per-item gates hide restricted items from <code>/api/schema</code> and block <code>/api/invoke</code> with 403.</td></tr>
            <tr><td><strong>CSV Import button missing on Table toolbar</strong></td><td>No <code>Admin.IMPORT</code> item exists in the same <code>group</code> as the <code>Admin.TABLE</code>.</td><td>Add a <code>POST</code> endpoint with <code>type=Admin.IMPORT</code> in the exact same <code>group=</code> name.</td></tr>
            <tr><td><strong><code>app.admin()</code> raises <code>LynError</code> in prod</strong></td><td>Fail-closed guard prevents unauthenticated admin consoles when <code>LYN_ENV=production</code> / <code>APP_ENV=production</code>.</td><td>Pass <code>ability=</code>, <code>authenticate=</code>, or <code>guard=</code>, or set <code>LYN_ADMIN_PASSWORD_HASH</code> in <code>.env</code>.</td></tr>
            <tr><td><strong>403 "Host" error on staging/custom domain</strong></td><td>Host header isn't in <code>allowed_hosts</code> or <code>LYN_ADMIN_HOSTS</code>.</td><td>Pass <code>allowed_hosts=["staging.example.com"]</code> or set <code>LYN_ADMIN_HOSTS</code> in <code>.env</code>.</td></tr>
          </tbody>
        </table></div>
      </div>`;
  }

  const pager = `<div class="doc-pager">
    <div>${prevSec ? `<button class="btn sec" onclick="switchTab('docs', ${jsArg(prevSec.id)})">${svgIcon('arrow-left', 13)}<span>Previous: ${esc(prevSec.label)}</span></button>` : ''}</div>
    <div>${nextSec ? `<button class="btn" onclick="switchTab('docs', ${jsArg(nextSec.id)})"><span>Next: ${esc(nextSec.label)}</span>${svgIcon('arrow-right', 13)}</button>` : ''}</div>
  </div>`;

  const matchBar = q
    ? `<div class="doc-callout" style="margin-top:0;display:flex;align-items:center;gap:8px;flex-wrap:wrap"><strong>Matching guides (${visibleSections.length}):</strong>${visibleSections.length ? visibleSections.map(s => `<button class="btn ${valid === s.id ? '' : 'sec'} sm" onclick="switchTab('docs', ${jsArg(s.id)})">${svgIcon(s.icon, 12)}<span>${esc(s.label)}</span></button>`).join('') : '<span class="muted">No sections matched "' + esc(docsQuery) + '".</span>'}</div>`
    : '';

  document.getElementById('admin-main').innerHTML = `
    <h1>
      <span class="h1-title">${svgIcon('book', 18)}<span>Lyn Admin Documentation</span> <span class="badge b-attr">${esc(schema.prefix)} · ${DOC_SECTIONS.length} guides</span></span>
      <div class="row">
        <label for="docs-search" class="muted" style="font-size:12px">Find topic</label>
        <input id="docs-search" name="docs-search" value="${esc(docsQuery)}" placeholder="Search docs (csv, rbac, icons...)" style="width:220px" oninput="docsQuery=this.value;renderDocs(${jsArg(valid)})">
        <button class="btn sec" onclick="switchTab('overview', null)">${svgIcon('arrow-left', 13)}<span>Overview</span></button>
      </div>
    </h1>
    ${matchBar}
    ${content}
    ${pager}`;

  const dsEl = document.getElementById('docs-search');
  if (dsEl && docsQuery) {
    dsEl.focus();
    dsEl.setSelectionRange(docsQuery.length, docsQuery.length);
  }
}
window.renderDocs = renderDocs;

function toggleGroupDocs(slug) {
  groupDocsOpen[slug] = !groupDocsOpen[slug];
  renderGroup(slug);
}
window.toggleGroupDocs = toggleGroupDocs;

function renderGroupDocsCard(group, items) {
  const uniqueTypes = [...new Set(items.map(it => it.type))];
  const typeDocTarget = t => (t === 'import' ? 'csv' : (t === 'form' ? 'fields' : 'types'));
  const rows = items.map(it => `<tr>
    <td><strong><a href="javascript:void(0)" onclick="openItem(${jsArg(it.id)})">${esc(it.title)}</a></strong></td>
    <td>${discoveryBadge(it.discovery)}</td>
    <td><span class="badge ${typeBadgeClass(it.type)}">${esc(it.type)}</span></td>
    <td>${it.autoLoad ? '<span class="badge b-get">Auto</span>' : '<span class="badge b-attr">On submit</span>'}</td>
    <td>${transportBadge(it)}</td>
    <td><code>${esc(it.source || '—')}</code></td>
  </tr>`).join('');

  const groupIconVal = group.icon || 'folder';
  const groupSnippet = `# bootstrap.py — Tab configuration for ${JSON.stringify(group.name)}\nAdmin.group(${JSON.stringify(group.name)}, icon=${JSON.stringify(groupIconVal)}, order=${Number(group.order ?? 100)}, description=${JSON.stringify(group.description || '')})\n\n# Add another endpoint or admin-only RPC to this tab:\n@admin(group=${JSON.stringify(group.name)}, type=Admin.TABLE, title="New Panel", order=${(items.length + 1) * 10})\n@route("/api/admin/${group.slug}/example")\ndef example_${group.slug.replace(/[^a-z0-9]+/g, '_')}():\n    return {"items": []}`;

  return `<div class="card" id="group-docs-${esc(group.slug)}" style="border-top:3px solid var(--accent)">
    <div class="card-head">
      <span class="card-title">${svgIcon('book', 14)}<span>Tab Docs — How "${esc(group.name)}" Appears in ${esc(schema.prefix)}</span></span>
      <div class="row" style="gap:6px">
        <button class="btn sec sm" onclick="switchTab('docs', 'discovery')">${svgIcon('layers', 12)}<span>Discovery Guide</span></button>
        <button class="btn sec sm" onclick="switchTab('docs', 'quickstart')">${svgIcon('book', 12)}<span>Full Admin Docs</span></button>
        <button class="btn sec sm" onclick="toggleGroupDocs(${jsArg(group.slug)})">Hide</button>
      </div>
    </div>
    <div class="pad">
      <p class="muted" style="margin-top:0">This tab collects all <strong>${items.length}</strong> discovered item${items.length === 1 ? '' : 's'} assigned to <code>group=${esc(JSON.stringify(group.name))}</code> (tab order <code>${esc(group.order)}</code>, icon <code>${esc(groupIconVal)}</code>). Mutations (<code>form</code>, <code>action</code>, <code>import</code>) in this tab automatically refresh sibling auto-loaded panels on success.</p>
      <div class="row" style="gap:6px;margin-bottom:12px">
        <span class="muted" style="font-size:12px">Panel types in this tab:</span>
        ${uniqueTypes.map(t => `<button class="btn sec sm" onclick="switchTab('docs', ${jsArg(typeDocTarget(t))})">${svgIcon(t, 12)}<span>${esc(t.toUpperCase())} docs</span></button>`).join('')}
      </div>
      <div class="tbl-wrap" style="border:1px solid var(--border);border-radius:3px;margin-bottom:12px"><table>
        <thead><tr><th>Panel</th><th>Discovered Via</th><th>Type</th><th>Load</th><th>Transport</th><th>Source</th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>
      ${docCodeBlock(groupSnippet)}
    </div>
  </div>`;
}

function visibleGroupItems(slug) {
  const all = (schema.items || []).filter(x => x.groupSlug === slug);
  if (activeSub && activeSub.startsWith('item:')) {
    const id = activeSub.slice(5);
    const match = all.find(x => x.id === id);
    return match ? [match] : all;
  }
  return all;
}

function renderGroup(slug) {
  const group = (schema.groups || []).find(g => g.slug === slug);
  if (!group) {
    switchTab('overview', null);
    return;
  }
  const allItems = (schema.items || []).filter(x => x.groupSlug === slug);
  const focusedId = activeSub && activeSub.startsWith('item:') ? activeSub.slice(5) : null;
  const docsVisible = !!groupDocsOpen[slug];

  let side = `
    <div class="side-group">${esc(group.name)}</div>
    <button class="nav ${!focusedId ? 'active' : ''}" onclick="switchTab(${jsArg(slug)}, null)">
      <span class="nav-label">${groupIcon(group, 14)}<span>All in ${esc(group.name)}</span></span>
      <span class="nav-count">${allItems.length}</span>
    </button>
    <div class="side-group">Endpoints &amp; RPCs</div>
  `;
  for (const it of allItems) {
    side += `<button class="nav ${focusedId === it.id ? 'active' : ''}" onclick="switchTab(${jsArg(slug)}, ${jsArg('item:' + it.id)})" title="${esc(it.title)}">
      <span class="nav-label">${itemIcon(it, 13)}<span>${esc(it.title)}</span></span>
      <span class="nav-count">${esc(shortType(it.type))}</span>
    </button>`;
  }
  renderSidebar(side, null, slug);

  const shown = focusedId ? allItems.filter(x => x.id === focusedId) : allItems;
  const headerRight = `
    <button class="btn sec" id="btn-tab-docs" onclick="toggleGroupDocs(${jsArg(slug)})">${svgIcon('book', 13)}<span>${docsVisible ? 'Hide Tab Docs' : 'Tab Docs'}</span></button>
    ${focusedId
      ? `<button class="btn sec" onclick="switchTab(${jsArg(slug)}, null)">${svgIcon('arrow-left', 13)}<span>All in ${esc(group.name)}</span></button>`
      : `<button class="btn sec" onclick="refreshActive()">${svgIcon('refresh', 13)}<span>Refresh Group</span></button>`}`;

  document.getElementById('admin-main').innerHTML = `
    <h1>
      <span class="h1-title">${groupIcon(group, 18)}<span>${esc(group.name)}${focusedId && shown[0] ? ' / ' + esc(shown[0].title) : ''}</span></span>
      <div class="row">${headerRight}</div>
    </h1>
    ${!focusedId && group.description ? `<p class="muted" style="margin:-10px 0 16px">${esc(group.description)}</p>` : ''}
    ${docsVisible ? renderGroupDocsCard(group, shown) : ''}
    <div id="group-cards">${shown.map(it => `<div id="card-wrap-${cssId(it.id)}"></div>`).join('')}</div>`;

  for (const it of shown) {
    renderItemCard(it);
    const st = stOf(it.id);
    if (it.autoLoad && st.result === undefined && !st.loading && st.error === null) {
      executeItem(it.id, false);
    }
  }
}

// --- ACCESS CONTROL (RBAC: PERMISSION OBJECTS, ROLES, USER GROUPS, INSPECTOR) ---
function setRbacFlash(ok, text) {
  rbacFlash = { ok, text };
}

async function loadRbac(force = false) {
  if (rbacData && !force) return;
  rbacLoading = true;
  renderRbacView();
  const res = await adminApi('rbac');
  rbacLoading = false;
  if (!res.ok || !res.data || res.data.ok === false) {
    rbacData = { dbAvailable: false, permissions: [], roles: [], groups: [], users: [], error: (res.data && res.data.error) || ('HTTP ' + res.status) };
  } else {
    rbacData = res.data;
    if (schema) {
      schema.rbacSummary = {
        permissions: (rbacData.permissions || []).length,
        roles: (rbacData.roles || []).length,
        groups: (rbacData.groups || []).length,
      };
      renderTopTabs();
    }
    if (!rbacSelectedRoleId && (rbacData.roles || []).length) {
      rbacSelectedRoleId = rbacData.roles[0].id;
    } else if (rbacSelectedRoleId && !(rbacData.roles || []).some(r => r.id === rbacSelectedRoleId)) {
      rbacSelectedRoleId = (rbacData.roles || []).length ? rbacData.roles[0].id : null;
    }
    rbacDraftRoleId = null;
    if (!rbacInspectUserId && (rbacData.users || []).length) {
      rbacInspectUserId = String(rbacData.users[0].id);
    }
  }
  renderRbacView();
}

function renderRbac(sub = 'roles') {
  const validSub = ['roles', 'groups', 'permissions', 'inspect'].includes(sub) ? sub : 'roles';
  activeSub = validSub;
  if (!rbacData && !rbacLoading) {
    loadRbac(true);
    return;
  }
  renderRbacView();
}
window.renderRbac = renderRbac;

function rbacSourceLabel(src) {
  if (src.tag) return src.tag;
  if (src.kind === 'jsx_tag') return '<tag permission>';
  if (src.kind === 'jsx_component') return '<Component permission>';
  if (src.kind === 'jsx_flow') return 'JSX flow';
  if (src.kind === 'component_body') return 'component body';
  if (src.kind === 'component_attr') return '@permission';
  return src.kind || 'defined';
}

function rbacPermMatches(grants, needed) {
  const n = String(needed || '').trim().toLowerCase();
  for (const raw of (grants || [])) {
    const g = String(raw || '').trim().toLowerCase();
    if (!g) continue;
    if (g === '*' || g === n) return true;
    if (g.endsWith('.*') && n.startsWith(g.slice(0, -1))) return true;
    if (g.endsWith(':*') && n.startsWith(g.slice(0, -1))) return true;
  }
  return false;
}

function renderRbacView() {
  const sub = ['roles', 'groups', 'permissions', 'inspect'].includes(activeSub) ? activeSub : 'roles';
  const data = rbacData || { dbAvailable: true, permissions: [], roles: [], groups: [], users: [] };
  const perms = data.permissions || [];
  const roles = data.roles || [];
  const groups = data.groups || [];
  const users = data.users || [];

  const side = `
    <div class="side-group">Access Control</div>
    <button class="nav ${sub === 'roles' ? 'active' : ''}" onclick="switchTab('rbac', 'roles')">
      <span class="nav-label">${svgIcon('shield', 14)}<span>Roles &amp; Permissions</span></span>
      <span class="nav-count">${roles.length}</span>
    </button>
    <button class="nav ${sub === 'groups' ? 'active' : ''}" onclick="switchTab('rbac', 'groups')">
      <span class="nav-label">${svgIcon('users', 14)}<span>User Groups</span></span>
      <span class="nav-count">${groups.length}</span>
    </button>
    <button class="nav ${sub === 'permissions' ? 'active' : ''}" onclick="switchTab('rbac', 'permissions')">
      <span class="nav-label">${svgIcon('key', 14)}<span>Permission Objects</span></span>
      <span class="nav-count">${perms.length}</span>
    </button>
    <button class="nav ${sub === 'inspect' ? 'active' : ''}" onclick="switchTab('rbac', 'inspect')">
      <span class="nav-label">${svgIcon('detail', 14)}<span>Access Inspector</span></span>
    </button>
  `;
  renderSidebar(side, null, null);

  if (rbacLoading && !rbacData) {
    document.getElementById('admin-main').innerHTML = `
      <h1><span class="h1-title">${svgIcon('shield', 18)}<span>Access Control</span></span></h1>
      <div class="card"><div class="pad muted">Loading Permission Objects, Roles, and User Groups...</div></div>`;
    return;
  }

  const flashHtml = rbacFlash
    ? `<div class="status-banner ${rbacFlash.ok ? 'ok' : 'err'}"><span style="display:inline-flex;align-items:center;gap:6px">${svgIcon(rbacFlash.ok ? 'check' : 'alert', 14)}<span>${esc(rbacFlash.text)}</span></span><button class="btn sec sm" onclick="rbacFlash=null;renderRbacView()">Dismiss</button></div>`
    : '';
  const dbWarn = !data.dbAvailable
    ? `<div class="doc-callout warn"><strong>Database not connected:</strong> Discovered Permission Objects from <code>.lynpy</code> files are shown read-only. Connect a database via <code>Db.connect()</code> to create Roles and User Groups.</div>`
    : '';

  const statsHtml = `
    <div class="grid">
      <div class="stat"><div class="label">Permission Objects</div><div class="val">${perms.length}</div></div>
      <div class="stat"><div class="label">Roles</div><div class="val">${roles.length}</div></div>
      <div class="stat"><div class="label">User Groups</div><div class="val">${groups.length}</div></div>
      <div class="stat"><div class="label">Users</div><div class="val">${users.length}</div></div>
    </div>`;

  let body = '';
  if (sub === 'roles') {
    const activeRole = roles.find(r => r.id === rbacSelectedRoleId) || roles[0] || null;
    if (activeRole && !rbacLoading) rbacSelectedRoleId = activeRole.id;

    const pq = rbacPermQuery.trim().toLowerCase();
    const filteredPerms = pq
      ? perms.filter(p => [p.key, p.label, p.category, p.description].join(' ').toLowerCase().includes(pq))
      : perms;
    const byCat = {};
    for (const p of filteredPerms) {
      const cat = p.category || 'General';
      if (!byCat[cat]) byCat[cat] = [];
      byCat[cat].push(p);
    }
    const catNames = Object.keys(byCat).sort();

    let editorHtml = '';
    if (activeRole) {
      if (rbacDraftRoleId !== activeRole.id) {
        rbacDraftRoleId = activeRole.id;
        rbacDraftPerms = new Set(activeRole.permissions || []);
      }
      const grantedSet = rbacDraftPerms;
      const hasWildcard = grantedSet.has('*');
      const isConfirming = rbacConfirmDelete === 'role:' + activeRole.id;

      const matrixHtml = catNames.length
        ? catNames.map(cat => {
            const cPerms = byCat[cat];
            return `<div class="perm-cat">
              <div class="perm-cat-head">
                <span>${esc(cat)} <span class="muted">(${cPerms.length})</span></span>
                <div class="row" style="gap:6px">
                  <button type="button" class="btn sec sm" onclick="rbacToggleCategory(${jsArg(cat)}, true)">Select All</button>
                  <button type="button" class="btn sec sm" onclick="rbacToggleCategory(${jsArg(cat)}, false)">Clear</button>
                </div>
              </div>
              <div class="perm-grid">${cPerms.map(p => {
                const checked = grantedSet.has(p.key);
                const srcTags = (p.sources || []).slice(0, 2).map(s => `<span class="badge b-attr">${esc(rbacSourceLabel(s))}</span>`).join('');
                return `<label class="perm-check ${checked ? 'checked' : ''}" data-perm-cat="${esc(cat)}">
                  <input type="checkbox" name="role_perm" value="${esc(p.key)}" ${checked ? 'checked' : ''} onchange="rbacTogglePerm(${jsArg(p.key)}, this.checked, this)">
                  <span class="perm-meta">
                    <span class="perm-key">${esc(p.key)}</span>
                    <span class="perm-lbl">${esc(p.label)}</span>
                    ${srcTags ? `<span class="perm-srcs">${srcTags}</span>` : ''}
                  </span>
                </label>`;
              }).join('')}</div>
            </div>`;
          }).join('')
        : `<div class="muted" style="padding:12px 0">No permission objects match. Add <code>&lt;div permission="key"&gt;</code> or <code>is_allowed("key")</code> in a <code>.lynpy</code> component, or define a custom permission object in the Permission Objects tab.</div>`;

      editorHtml = `<div class="card">
        <div class="card-head">
          <span class="card-title">${svgIcon('shield', 14)}<span>Edit Role: ${esc(activeRole.name)}</span> <span class="badge b-attr">${esc(activeRole.slug)}</span></span>
          <span class="muted">${activeRole.permissionCount} permission${activeRole.permissionCount === 1 ? '' : 's'} · ${activeRole.groupCount} user group${activeRole.groupCount === 1 ? '' : 's'}</span>
        </div>
        <div class="pad">
          <form id="rbac-edit-role-form" onsubmit="event.preventDefault();rbacSaveRole(${activeRole.id})">
            <div class="form-grid">
              <div class="field">
                <label for="edit-role-name">Role Name <span class="req">*</span></label>
                <input id="edit-role-name" name="name" value="${esc(activeRole.name)}" required>
              </div>
              <div class="field">
                <label for="edit-role-slug">Slug</label>
                <input id="edit-role-slug" name="slug" value="${esc(activeRole.slug)}">
              </div>
              <div class="field full">
                <label for="edit-role-desc">Description</label>
                <input id="edit-role-desc" name="description" value="${esc(activeRole.description || '')}" placeholder="Describe what this role can do...">
              </div>
            </div>

            <div class="row" style="justify-content:space-between;margin:14px 0 10px">
              <strong style="font-size:13px">Granular Permission Objects</strong>
              <input id="rbac-perm-search" value="${esc(rbacPermQuery)}" placeholder="Filter permission keys..." style="width:220px" oninput="rbacPermQuery=this.value;renderRbacView()">
            </div>

            <label class="perm-check ${hasWildcard ? 'checked' : ''}" style="margin-bottom:12px">
              <input type="checkbox" name="role_perm" value="*" ${hasWildcard ? 'checked' : ''} onchange="rbacTogglePerm('*', this.checked, this)">
              <span class="perm-meta">
                <span class="perm-key">* (Full Wildcard Access)</span>
                <span class="perm-lbl">Grants every current and future Permission Object automatically (recommended for super-admin roles).</span>
              </span>
            </label>

            ${matrixHtml}

            <div class="row" style="justify-content:space-between;margin-top:14px">
              <div class="row">
                <button type="submit" class="btn" ${!data.dbAvailable ? 'disabled' : ''}>${svgIcon('check', 13)}<span>Save Role &amp; Permissions</span></button>
                <button type="button" class="btn sec" onclick="switchTab('rbac', 'groups')">${svgIcon('users', 13)}<span>Assign to User Groups</span></button>
              </div>
              <button type="button" class="btn danger sm" ${!data.dbAvailable ? 'disabled' : ''} onclick="rbacConfirmDelete=${jsArg('role:' + activeRole.id)};renderRbacView()">Delete Role</button>
            </div>
            ${isConfirming ? `<div class="confirm-bar">
              <span style="display:inline-flex;align-items:center;gap:6px">${svgIcon('alert', 14)}<span>Delete role "${esc(activeRole.name)}" and remove it from all user groups?</span></span>
              <div class="row">
                <button type="button" class="btn danger sm" onclick="rbacDeleteRole(${activeRole.id})">Confirm Delete</button>
                <button type="button" class="btn sec sm" onclick="rbacConfirmDelete=null;renderRbacView()">Cancel</button>
              </div>
            </div>` : ''}
          </form>
        </div>
      </div>`;
    }

    body = `
      <div class="card">
        <div class="card-head"><span>Create Role</span><span>Admin-defined granular role</span></div>
        <div class="pad">
          <form id="rbac-create-role-form" onsubmit="event.preventDefault();rbacCreateRole()">
            <div class="form-grid">
              <div class="field">
                <label for="new-role-name">Role Name <span class="req">*</span></label>
                <input id="new-role-name" name="name" placeholder="e.g. Sprint Auditor" required>
              </div>
              <div class="field">
                <label for="new-role-slug">Slug (optional)</label>
                <input id="new-role-slug" name="slug" placeholder="e.g. sprint_auditor">
              </div>
              <div class="field">
                <label for="new-role-desc">Description</label>
                <input id="new-role-desc" name="description" placeholder="Read-only analytics & audit export">
              </div>
              <div class="field inline-check">
                <input type="checkbox" id="new-role-wildcard" name="wildcard">
                <label for="new-role-wildcard">Grant Full Access (*)</label>
              </div>
            </div>
            <button type="submit" class="btn" ${!data.dbAvailable ? 'disabled' : ''}>${svgIcon('shield', 13)}<span>Create Role</span></button>
          </form>
        </div>
      </div>

      ${roles.length ? `<div class="role-pills">${roles.map(r => `<button type="button" class="role-pill ${activeRole && activeRole.id === r.id ? 'active' : ''}" onclick="rbacSelectedRoleId=${r.id};rbacConfirmDelete=null;renderRbacView()">${svgIcon('shield', 12)}<span>${esc(r.name)}</span><span class="top-count">${r.permissions.includes('*') ? '*' : r.permissionCount}</span></button>`).join('')}</div>` : '<div class="card"><div class="pad muted">No roles created yet. Create your first role above to configure granular permissions.</div></div>'}
      ${editorHtml}`;
  } else if (sub === 'groups') {
    const groupCards = groups.map(g => {
      const assignedRoles = new Set(g.roleIds || []);
      const memberSet = new Set((g.memberIds || []).map(String));
      const isConfirming = rbacConfirmDelete === 'group:' + g.id;
      const effBadges = (g.effectivePermissions || []).length
        ? (g.effectivePermissions || []).map(k => `<span class="badge b-get">${esc(k)}</span>`).join('')
        : '<span class="muted" style="font-size:12px">No permissions yet — assign at least one role below.</span>';

      return `<div class="card">
        <div class="card-head">
          <span class="card-title">${svgIcon('users', 14)}<span>${esc(g.name)}</span> <span class="badge b-attr">${esc(g.slug)}</span></span>
          <span class="muted">${(g.roles || []).length} role${(g.roles || []).length === 1 ? '' : 's'} · ${g.memberCount} member${g.memberCount === 1 ? '' : 's'}</span>
        </div>
        <div class="pad">
          <form id="rbac-group-form-${g.id}" onsubmit="event.preventDefault();rbacSaveGroup(${g.id})">
            <div class="form-grid">
              <div class="field">
                <label for="grp-name-${g.id}">Group Name <span class="req">*</span></label>
                <input id="grp-name-${g.id}" name="name" value="${esc(g.name)}" required>
              </div>
              <div class="field">
                <label for="grp-desc-${g.id}">Description</label>
                <input id="grp-desc-${g.id}" name="description" value="${esc(g.description || '')}" placeholder="Team or department scope">
              </div>
            </div>

            <div class="doc-sub" style="font-size:12px">${svgIcon('shield', 13)}<span>Assigned Roles (Granular Access Control)</span></div>
            <div class="perm-grid" style="padding:8px 0 12px">${roles.length ? roles.map(r => {
              const checked = assignedRoles.has(r.id);
              return `<label class="perm-check ${checked ? 'checked' : ''}">
                <input type="checkbox" name="group_role" value="${r.id}" ${checked ? 'checked' : ''} onchange="this.closest('.perm-check').classList.toggle('checked', this.checked)">
                <span class="perm-meta">
                  <span class="perm-key">${esc(r.name)} <span class="muted">(${esc(r.slug)})</span></span>
                  <span class="perm-lbl">${r.permissions.includes('*') ? 'Full Access (*)' : r.permissionCount + ' permission object' + (r.permissionCount === 1 ? '' : 's')}</span>
                </span>
              </label>`;
            }).join('') : '<div class="muted">Create roles in Roles &amp; Permissions first.</div>'}</div>

            <div class="doc-sub" style="font-size:12px">${svgIcon('users', 13)}<span>Group Members</span></div>
            <div class="perm-grid" style="padding:8px 0 12px">${users.length ? users.map(u => {
              const checked = memberSet.has(String(u.id));
              return `<label class="perm-check ${checked ? 'checked' : ''}">
                <input type="checkbox" name="group_member" value="${esc(u.id)}" ${checked ? 'checked' : ''} onchange="this.closest('.perm-check').classList.toggle('checked', this.checked)">
                <span class="perm-meta">
                  <span class="perm-key">${esc(u.name)}</span>
                  <span class="perm-lbl">${esc(u.email || ('#' + u.id))}${u.role ? ' · ' + esc(u.role) : ''}</span>
                </span>
              </label>`;
            }).join('') : '<div class="muted">No user accounts found in database.</div>'}</div>

            <div style="margin-bottom:12px">
              <div class="muted" style="font-size:11px;text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px">Effective Group Permissions</div>
              <div class="badge-list">${effBadges}</div>
            </div>

            <div class="row" style="justify-content:space-between">
              <button type="submit" class="btn" ${!data.dbAvailable ? 'disabled' : ''}>${svgIcon('check', 13)}<span>Save User Group</span></button>
              <button type="button" class="btn danger sm" ${!data.dbAvailable ? 'disabled' : ''} onclick="rbacConfirmDelete=${jsArg('group:' + g.id)};renderRbacView()">Delete Group</button>
            </div>
            ${isConfirming ? `<div class="confirm-bar">
              <span style="display:inline-flex;align-items:center;gap:6px">${svgIcon('alert', 14)}<span>Delete user group "${esc(g.name)}"?</span></span>
              <div class="row">
                <button type="button" class="btn danger sm" onclick="rbacDeleteGroup(${g.id})">Confirm Delete</button>
                <button type="button" class="btn sec sm" onclick="rbacConfirmDelete=null;renderRbacView()">Cancel</button>
              </div>
            </div>` : ''}
          </form>
        </div>
      </div>`;
    }).join('') || '<div class="card"><div class="pad muted">No user groups created yet. Create a user group above and assign roles to it.</div></div>';

    body = `
      <div class="card">
        <div class="card-head"><span>Create User Group</span><span>Assign granular roles to groups of users</span></div>
        <div class="pad">
          <form id="rbac-create-group-form" onsubmit="event.preventDefault();rbacCreateGroup()">
            <div class="form-grid">
              <div class="field">
                <label for="new-grp-name">User Group Name <span class="req">*</span></label>
                <input id="new-grp-name" name="name" placeholder="e.g. Engineering Leads" required>
              </div>
              <div class="field">
                <label for="new-grp-slug">Slug (optional)</label>
                <input id="new-grp-slug" name="slug" placeholder="e.g. engineering_leads">
              </div>
              <div class="field full">
                <label for="new-grp-desc">Description</label>
                <input id="new-grp-desc" name="description" placeholder="Users with sprint management and release permissions">
              </div>
            </div>
            ${roles.length ? `<div style="margin-bottom:10px">
              <div class="muted" style="font-size:12px;margin-bottom:6px">Initial Roles</div>
              <div class="row" style="gap:10px">${roles.map(r => `<label style="display:inline-flex;align-items:center;gap:5px;font-size:12px;cursor:pointer"><input type="checkbox" name="init_role" value="${r.id}"><span>${esc(r.name)}</span></label>`).join('')}</div>
            </div>` : ''}
            <button type="submit" class="btn" ${!data.dbAvailable ? 'disabled' : ''}>${svgIcon('users', 13)}<span>Create User Group</span></button>
          </form>
        </div>
      </div>
      ${groupCards}`;
  } else if (sub === 'permissions') {
    const pq = rbacPermQuery.trim().toLowerCase();
    const filteredPerms = pq
      ? perms.filter(p => [p.key, p.label, p.category, p.description].join(' ').toLowerCase().includes(pq))
      : perms;

    const rows = filteredPerms.map(p => {
      const assignedRoles = roles.filter(r => rbacPermMatches(r.permissions, p.key));
      const srcHtml = (p.sources || []).map(s => {
        const loc = s.file ? `${s.file}${s.line ? ':' + s.line : ''}` : '';
        return `<div style="margin-bottom:3px"><span class="badge b-attr">${esc(rbacSourceLabel(s))}</span>${s.component ? ` <code>${esc(s.component)}</code>` : ''}${loc ? ` <span class="muted" style="font-size:11px">${esc(loc)}</span>` : ''}</div>`;
      }).join('') || '<span class="muted">—</span>';
      const roleBadges = assignedRoles.length
        ? assignedRoles.map(r => `<span class="badge b-get">${esc(r.name)}</span>`).join(' ')
        : '<span class="muted">Unassigned</span>';
      return `<tr>
        <td><code>${esc(p.key)}</code></td>
        <td><span class="badge b-post">${esc(p.category)}</span></td>
        <td><strong>${esc(p.label)}</strong>${p.description ? `<div class="muted" style="font-size:12px">${esc(p.description)}</div>` : ''}</td>
        <td>${srcHtml}</td>
        <td>${roleBadges}</td>
        <td style="text-align:right">${p.isCustom ? `<button class="btn danger sm" onclick="rbacDeletePermission(${jsArg(p.key)})">Remove</button>` : '<span class="muted" style="font-size:11px">Code</span>'}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="6" class="muted">No permission objects discovered yet.</td></tr>';

    body = `
      <div class="card">
        <div class="card-head">
          <span>Discovered &amp; Custom Permission Objects</span>
          <div class="row" style="gap:8px">
            <input id="rbac-perm-search" value="${esc(rbacPermQuery)}" placeholder="Filter keys, labels..." style="width:200px" oninput="rbacPermQuery=this.value;renderRbacView()">
            <span>${filteredPerms.length} shown</span>
          </div>
        </div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>Permission Key</th><th>Category</th><th>Label</th><th>Defined In (Components / JSX / Flow)</th><th>Granted By Roles</th><th></th></tr></thead>
          <tbody>${rows}</tbody>
        </table></div>
      </div>

      <div class="card">
        <div class="card-head"><span>Define Custom Permission Object</span><span>Optional manual permission key</span></div>
        <div class="pad">
          <form id="rbac-create-perm-form" onsubmit="event.preventDefault();rbacCreatePermission()">
            <div class="form-grid">
              <div class="field">
                <label for="new-perm-key">Permission Key <span class="req">*</span></label>
                <input id="new-perm-key" name="key" placeholder="e.g. billing.export_invoices" required>
              </div>
              <div class="field">
                <label for="new-perm-label">Label</label>
                <input id="new-perm-label" name="label" placeholder="Export Billing Invoices">
              </div>
              <div class="field">
                <label for="new-perm-cat">Category</label>
                <input id="new-perm-cat" name="category" placeholder="Billing">
              </div>
              <div class="field">
                <label for="new-perm-desc">Description</label>
                <input id="new-perm-desc" name="description" placeholder="Allow downloading invoice CSV reports">
              </div>
            </div>
            <button type="submit" class="btn" ${!data.dbAvailable ? 'disabled' : ''}>${svgIcon('key', 13)}<span>Save Permission Object</span></button>
          </form>
        </div>
      </div>`;
  } else {
    const selUid = rbacInspectUserId || (users[0] ? String(users[0].id) : '');
    const userOptions = users.map(u => `<option value="${esc(u.id)}" ${String(u.id) === String(selUid) ? 'selected' : ''}>${esc(u.name)} (${esc(u.email || '#' + u.id)}${u.role ? ' · ' + esc(u.role) : ''})</option>`).join('');
    let resultHtml = '<div class="muted">Select a user and click Inspect to view their User Groups, Roles, and Effective Permission Objects.</div>';
    if (rbacInspectResult && rbacInspectResult.ok) {
      const ins = rbacInspectResult;
      const checkBanner = ins.check
        ? `<div class="status-banner ${ins.check.allowed ? 'ok' : 'err'}"><span style="display:inline-flex;align-items:center;gap:6px">${svgIcon(ins.check.allowed ? 'check' : 'alert', 14)}<span><code>is_allowed(${esc(JSON.stringify(ins.check.key))})</code> -> <strong>${ins.check.allowed ? 'ALLOWED' : 'DENIED'}</strong></span></span></div>`
        : '';
      const groupPills = (ins.groups || []).length
        ? ins.groups.map(g => `<span class="badge b-post">${esc(g.name)}</span>`).join(' ')
        : '<span class="muted">Not assigned to any user group</span>';
      const roleRows = (ins.roles || []).map(r => `<tr>
        <td><strong>${esc(r.name)}</strong> <code>${esc(r.slug)}</code></td>
        <td>${(r.sources || []).map(s => `<span class="badge b-attr">${esc(s)}</span>`).join(' ')}</td>
        <td>${(r.permissions || []).map(k => `<span class="badge b-get">${esc(k)}</span>`).join(' ') || '<span class="muted">None</span>'}</td>
      </tr>`).join('') || '<tr><td colspan="3" class="muted">No effective roles assigned.</td></tr>';
      const permRows = perms.map(p => {
        const ok = rbacPermMatches(ins.permissions, p.key);
        return `<tr>
          <td><code>${esc(p.key)}</code></td>
          <td>${esc(p.label)}</td>
          <td><span class="badge ${ok ? 'b-get' : 'b-err'}">${ok ? 'ALLOWED' : 'DENIED'}</span></td>
        </tr>`;
      }).join('');
      resultHtml = `
        ${checkBanner}
        <div style="margin-bottom:14px">
          <div class="muted" style="font-size:11px;text-transform:uppercase;letter-spacing:.05em;margin-bottom:5px">Member of User Groups</div>
          <div class="badge-list">${groupPills}</div>
        </div>
        <div class="card" style="margin-bottom:14px">
          <div class="card-head"><span>Effective Roles</span><span>${(ins.roles || []).length}</span></div>
          <div class="tbl-wrap"><table>
            <thead><tr><th>Role</th><th>Granted Via</th><th>Permissions</th></tr></thead>
            <tbody>${roleRows}</tbody>
          </table></div>
        </div>
        <div class="card" style="margin-bottom:0">
          <div class="card-head"><span>Permission Objects Evaluation</span><span>${(ins.permissions || []).length} granted keys</span></div>
          <div class="tbl-wrap"><table>
            <thead><tr><th>Permission Key</th><th>Label</th><th>Status</th></tr></thead>
            <tbody>${permRows || '<tr><td colspan="3" class="muted">No permission objects defined.</td></tr>'}</tbody>
          </table></div>
        </div>`;
    }

    body = `
      <div class="card">
        <div class="card-head"><span>Effective Access Inspector</span><span>Live is_allowed() evaluation</span></div>
        <div class="pad">
          <form onsubmit="event.preventDefault();rbacInspect()" style="margin-bottom:16px">
            <div class="form-grid">
              <div class="field">
                <label for="inspect-user">User Account</label>
                <select id="inspect-user" onchange="rbacInspectUserId=this.value;rbacInspect()">${userOptions || '<option value="">No users</option>'}</select>
              </div>
              <div class="field">
                <label for="inspect-check">Test Permission Key (optional)</label>
                <input id="inspect-check" value="${esc(rbacInspectCheck)}" placeholder="e.g. tasks.delete or tasks.edit|tasks.manage" oninput="rbacInspectCheck=this.value">
              </div>
            </div>
            <button type="submit" class="btn">${svgIcon('detail', 13)}<span>Inspect Effective Permissions</span></button>
          </form>
          ${resultHtml}
        </div>
      </div>`;
  }

  document.getElementById('admin-main').innerHTML = `
    <h1>
      <span class="h1-title">${svgIcon('shield', 18)}<span>Access Control — Roles, User Groups &amp; Permission Objects</span></span>
      <div class="row">
        <button class="btn sec" onclick="switchTab('docs', 'rbac')">${svgIcon('book', 13)}<span>RBAC Docs</span></button>
        <button class="btn sec" onclick="loadRbac(true)">${svgIcon('refresh', 13)}<span>Refresh</span></button>
      </div>
    </h1>
    ${flashHtml}
    ${dbWarn}
    ${statsHtml}
    ${body}`;

  const psEl = document.getElementById('rbac-perm-search');
  if (psEl && rbacPermQuery) {
    psEl.focus();
    psEl.setSelectionRange(rbacPermQuery.length, rbacPermQuery.length);
  }
}

function rbacTogglePerm(key, checked, inputEl) {
  if (checked) rbacDraftPerms.add(key);
  else rbacDraftPerms.delete(key);
  if (inputEl && inputEl.closest('.perm-check')) {
    inputEl.closest('.perm-check').classList.toggle('checked', !!checked);
  }
}
window.rbacTogglePerm = rbacTogglePerm;

function rbacToggleCategory(cat, checked) {
  document.querySelectorAll('#rbac-edit-role-form label[data-perm-cat]').forEach(lbl => {
    if (lbl.dataset.permCat === cat) {
      const cb = lbl.querySelector('input[type="checkbox"]');
      if (cb) {
        cb.checked = !!checked;
        if (checked) rbacDraftPerms.add(cb.value);
        else rbacDraftPerms.delete(cb.value);
        lbl.classList.toggle('checked', !!checked);
      }
    }
  });
}
window.rbacToggleCategory = rbacToggleCategory;

async function rbacCreateRole() {
  const form = document.getElementById('rbac-create-role-form');
  if (!form) return;
  const name = form.querySelector('[name="name"]').value.trim();
  const slug = form.querySelector('[name="slug"]').value.trim();
  const description = form.querySelector('[name="description"]').value.trim();
  const wildcard = form.querySelector('[name="wildcard"]').checked;
  const res = await adminApi('rbac/roles', {
    method: 'POST',
    body: JSON.stringify({ name, slug, description, permissions: wildcard ? ['*'] : [] }),
  });
  if (!res.ok || !res.data || res.data.ok === false) {
    setRbacFlash(false, (res.data && res.data.error) || 'Failed to create role');
    renderRbacView();
    return;
  }
  const newId = res.data.role.id;
  rbacSelectedRoleId = newId;
  rbacDraftRoleId = null;
  setRbacFlash(true, `Created role "${res.data.role.name}" — configure its granular permissions below.`);
  await loadRbac(true);
  rbacSelectedRoleId = newId;
  rbacDraftRoleId = null;
  renderRbacView();
}
window.rbacCreateRole = rbacCreateRole;

async function rbacSaveRole(roleId) {
  const form = document.getElementById('rbac-edit-role-form');
  if (!form) return;
  const name = form.querySelector('[name="name"]').value.trim();
  const slug = form.querySelector('[name="slug"]').value.trim();
  const description = form.querySelector('[name="description"]').value.trim();
  const permissions = Array.from(rbacDraftPerms);
  const res = await adminApi('rbac/roles', {
    method: 'POST',
    body: JSON.stringify({ id: roleId, name, slug, description, permissions }),
  });
  if (!res.ok || !res.data || res.data.ok === false) {
    setRbacFlash(false, (res.data && res.data.error) || 'Failed to save role');
    renderRbacView();
    return;
  }
  setRbacFlash(true, `Saved role "${res.data.role.name}" with ${res.data.role.permissionCount} granular permission(s).`);
  await loadRbac(true);
}
window.rbacSaveRole = rbacSaveRole;

async function rbacDeleteRole(roleId) {
  rbacConfirmDelete = null;
  const res = await adminApi('rbac/roles', { method: 'DELETE', body: JSON.stringify({ id: roleId }) });
  if (!res.ok || !res.data || res.data.ok === false) {
    setRbacFlash(false, (res.data && res.data.error) || 'Failed to delete role');
    renderRbacView();
    return;
  }
  setRbacFlash(true, 'Role deleted.');
  await loadRbac(true);
}
window.rbacDeleteRole = rbacDeleteRole;

async function rbacCreateGroup() {
  const form = document.getElementById('rbac-create-group-form');
  if (!form) return;
  const name = form.querySelector('[name="name"]').value.trim();
  const slug = form.querySelector('[name="slug"]').value.trim();
  const description = form.querySelector('[name="description"]').value.trim();
  const roleIds = Array.from(form.querySelectorAll('input[name="init_role"]:checked')).map(cb => Number(cb.value));
  const res = await adminApi('rbac/groups', {
    method: 'POST',
    body: JSON.stringify({ name, slug, description, roleIds, memberIds: [] }),
  });
  if (!res.ok || !res.data || res.data.ok === false) {
    setRbacFlash(false, (res.data && res.data.error) || 'Failed to create user group');
    renderRbacView();
    return;
  }
  setRbacFlash(true, `Created user group "${res.data.group.name}".`);
  await loadRbac(true);
}
window.rbacCreateGroup = rbacCreateGroup;

async function rbacSaveGroup(groupId) {
  const form = document.getElementById('rbac-group-form-' + groupId);
  if (!form) return;
  const name = form.querySelector('[name="name"]').value.trim();
  const description = form.querySelector('[name="description"]').value.trim();
  const roleIds = Array.from(form.querySelectorAll('input[name="group_role"]:checked')).map(cb => Number(cb.value));
  const memberIds = Array.from(form.querySelectorAll('input[name="group_member"]:checked')).map(cb => cb.value);
  const res = await adminApi('rbac/groups', {
    method: 'POST',
    body: JSON.stringify({ id: groupId, name, description, roleIds, memberIds }),
  });
  if (!res.ok || !res.data || res.data.ok === false) {
    setRbacFlash(false, (res.data && res.data.error) || 'Failed to save user group');
    renderRbacView();
    return;
  }
  setRbacFlash(true, `Saved user group "${res.data.group.name}" (${roleIds.length} role(s), ${memberIds.length} member(s)).`);
  await loadRbac(true);
}
window.rbacSaveGroup = rbacSaveGroup;

async function rbacDeleteGroup(groupId) {
  rbacConfirmDelete = null;
  const res = await adminApi('rbac/groups', { method: 'DELETE', body: JSON.stringify({ id: groupId }) });
  if (!res.ok || !res.data || res.data.ok === false) {
    setRbacFlash(false, (res.data && res.data.error) || 'Failed to delete user group');
    renderRbacView();
    return;
  }
  setRbacFlash(true, 'User group deleted.');
  await loadRbac(true);
}
window.rbacDeleteGroup = rbacDeleteGroup;

async function rbacCreatePermission() {
  const form = document.getElementById('rbac-create-perm-form');
  if (!form) return;
  const key = form.querySelector('[name="key"]').value.trim();
  const label = form.querySelector('[name="label"]').value.trim();
  const category = form.querySelector('[name="category"]').value.trim();
  const description = form.querySelector('[name="description"]').value.trim();
  const res = await adminApi('rbac/permissions', {
    method: 'POST',
    body: JSON.stringify({ key, label, category, description }),
  });
  if (!res.ok || !res.data || res.data.ok === false) {
    setRbacFlash(false, (res.data && res.data.error) || 'Failed to save permission object');
    renderRbacView();
    return;
  }
  setRbacFlash(true, `Saved permission object "${res.data.permission.key}".`);
  await loadRbac(true);
}
window.rbacCreatePermission = rbacCreatePermission;

async function rbacDeletePermission(key) {
  const res = await adminApi('rbac/permissions', { method: 'DELETE', body: JSON.stringify({ key }) });
  if (!res.ok || !res.data || res.data.ok === false) {
    setRbacFlash(false, (res.data && res.data.error) || 'Failed to remove permission object');
    renderRbacView();
    return;
  }
  setRbacFlash(true, `Removed custom permission "${key}".`);
  await loadRbac(true);
}
window.rbacDeletePermission = rbacDeletePermission;

async function rbacInspect() {
  const sel = document.getElementById('inspect-user');
  const chk = document.getElementById('inspect-check');
  const uid = sel ? sel.value : rbacInspectUserId;
  const check = chk ? chk.value.trim() : rbacInspectCheck;
  if (!uid) return;
  rbacInspectUserId = uid;
  rbacInspectCheck = check;
  const qs = 'userId=' + encodeURIComponent(uid) + (check ? '&check=' + encodeURIComponent(check) : '');
  const res = await adminApi('rbac/inspect?' + qs);
  rbacInspectResult = res.data || { ok: false };
  renderRbacView();
}
window.rbacInspect = rbacInspect;

function cssId(id) {
  return String(id).replace(/[^a-zA-Z0-9_-]/g, '_');
}

// --- RFC-4180 CSV PARSER (for live CSV import preview & RPC fallback) ---
function parseCsv(text) {
  const rows = [];
  let row = [], cell = '', inQuotes = false;
  const src = String(text || '').replace(/^\uFEFF/, '');
  for (let i = 0; i < src.length; i++) {
    const ch = src[i];
    if (inQuotes) {
      if (ch === '"' && src[i + 1] === '"') { cell += '"'; i++; }
      else if (ch === '"') { inQuotes = false; }
      else { cell += ch; }
    } else {
      if (ch === '"') { inQuotes = true; }
      else if (ch === ',') { row.push(cell); cell = ''; }
      else if (ch === '\r' && src[i + 1] === '\n') { row.push(cell); rows.push(row); row = []; cell = ''; i++; }
      else if (ch === '\n' || ch === '\r') { row.push(cell); rows.push(row); row = []; cell = ''; }
      else { cell += ch; }
    }
  }
  if (cell !== '' || row.length > 0) {
    row.push(cell);
    if (row.some(c => c.trim() !== '')) rows.push(row);
  }
  if (rows.length === 0) return { headers: [], objects: [], totalRows: 0 };
  const headers = rows[0].map(h => h.trim());
  const objects = rows.slice(1).filter(r => r.some(c => c.trim() !== '')).map(r => {
    const obj = {};
    headers.forEach((h, idx) => { obj[h || ('col_' + idx)] = (r[idx] ?? '').trim(); });
    return obj;
  });
  return { headers, objects, totalRows: objects.length };
}

function renderInputControl(it, p, val, fieldErr) {
  const fid = `f_${cssId(it.id)}_${p.name}`;
  const req = p.required ? '<span class="req">*</span>' : '';
  const help = p.help ? `<div class="help">${esc(p.help)}</div>` : '';
  const errHtml = fieldErr ? `<div class="ferr">${esc(fieldErr)}</div>` : '';

  if (p.input === 'checkbox') {
    const checked = val === true || val === 'true' || val === '1' || val === 1 ? 'checked' : '';
    return `<div class="field inline-check">
      <input type="checkbox" id="${fid}" name="${esc(p.name)}" ${checked}>
      <label for="${fid}">${esc(p.label)}${req}</label>
      ${help}${errHtml}
    </div>`;
  }

  if (p.input === 'select') {
    const opts = (p.options || []).map(o => `<option value="${esc(o.value)}" ${String(val ?? '') === String(o.value) ? 'selected' : ''}>${esc(o.label)}</option>`).join('');
    return `<div class="field">
      <label for="${fid}">${esc(p.label)}${req}</label>
      <select id="${fid}" name="${esc(p.name)}">${!p.required ? '<option value="">— Any —</option>' : ''}${opts}</select>
      ${help}${errHtml}
    </div>`;
  }

  if (p.input === 'textarea' || p.input === 'json') {
    const textVal = typeof val === 'object' && val !== null ? JSON.stringify(val, null, 2) : String(val ?? '');
    const ph = p.placeholder || (p.input === 'json' ? '[]' : '');
    return `<div class="field full">
      <label for="${fid}">${esc(p.label)}${req} ${p.input === 'json' ? '<span class="badge b-attr">JSON</span>' : ''}</label>
      <textarea id="${fid}" name="${esc(p.name)}" rows="${p.rows || 3}" placeholder="${esc(ph)}">${esc(textVal)}</textarea>
      ${help}${errHtml}
    </div>`;
  }

  if (p.input === 'file') {
    return `<div class="field">
      <label for="${fid}">${esc(p.label)}${req}</label>
      <input type="file" id="${fid}" name="${esc(p.name)}">
      ${help}${errHtml}
    </div>`;
  }

  const extra = [
    p.min !== null && p.min !== undefined ? `min="${esc(p.min)}"` : '',
    p.max !== null && p.max !== undefined ? `max="${esc(p.max)}"` : '',
    p.step !== null && p.step !== undefined ? `step="${esc(p.step)}"` : '',
    p.placeholder ? `placeholder="${esc(p.placeholder)}"` : '',
    p.required ? 'required' : '',
  ].filter(Boolean).join(' ');

  return `<div class="field">
    <label for="${fid}">${esc(p.label)}${req}</label>
    <input type="${esc(p.input)}" id="${fid}" name="${esc(p.name)}" value="${esc(val ?? '')}" ${extra}>
    ${help}${errHtml}
  </div>`;
}

function readFormValues(it) {
  const vals = {};
  const files = {};
  const st = stOf(it.id);

  for (const p of (it.params || [])) {
    const pType = p.pyType || p.phpType || '';
    if (it.type === 'import' && p.input === 'file') {
      if (st.csvMode === 'paste') {
        if (!st.csvText.trim()) throw new Error('Paste CSV content before importing.');
        files[p.name] = new File([st.csvText], 'import.csv', { type: 'text/csv' });
      } else if (st.csvFile) {
        files[p.name] = st.csvFile;
      } else {
        const el = document.getElementById(`csvf_${cssId(it.id)}`);
        if (el && el.files && el.files[0]) files[p.name] = el.files[0];
        else if (p.required) throw new Error('Select a .csv file or switch to Paste CSV.');
      }
      continue;
    }
    if (it.type === 'import' && !it.hasUpload && (pType === 'list' || pType === 'array' || p.name === 'rows' || p.name === 'csv')) {
      const text = st.csvText || '';
      if (!text.trim()) throw new Error('Select a .csv file or paste CSV content first.');
      vals[p.name] = (pType === 'list' || pType === 'array' || p.name === 'rows') ? parseCsv(text).objects : text;
      continue;
    }

    const el = document.getElementById(`f_${cssId(it.id)}_${p.name}`);
    if (!el) {
      if (p.default !== null && p.default !== undefined) vals[p.name] = p.default;
      continue;
    }
    if (p.input === 'file') {
      if (el.files && el.files[0]) files[p.name] = el.files[0];
      continue;
    }
    if (p.input === 'checkbox') {
      vals[p.name] = !!el.checked;
      continue;
    }
    const raw = el.value;
    if (raw === '' && !p.required) {
      if (p.nullable) vals[p.name] = null;
      else if (p.default !== null && p.default !== undefined) vals[p.name] = p.default;
      continue;
    }
    if (pType === 'int') {
      vals[p.name] = raw === '' ? 0 : parseInt(raw, 10);
    } else if (pType === 'float') {
      vals[p.name] = raw === '' ? 0 : parseFloat(raw);
    } else if (p.input === 'json' || pType === 'list' || pType === 'dict') {
      vals[p.name] = raw.trim() === '' ? [] : JSON.parse(raw);
    } else {
      vals[p.name] = raw;
    }
  }
  return { vals, files };
}

function renderImportControls(it, st, curVals) {
  const cid = cssId(it.id);
  const extraParams = (it.params || []).filter(p => {
    const pType = p.pyType || p.phpType || '';
    return !(p.input === 'file' || (!it.hasUpload && (pType === 'list' || pType === 'array' || p.name === 'rows' || p.name === 'csv')));
  });
  const templateBtn = (it.columns && it.columns.length)
    ? `<button type="button" class="btn sec sm" onclick="downloadCsvTemplate(${jsArg(it.id)})">${svgIcon('download', 12)}<span>Download Template CSV</span></button>`
    : '';
  const prev = st.csvPreview;
  let previewHtml = '';
  if (prev && prev.headers.length > 0) {
    const sample = prev.objects.slice(0, 5);
    previewHtml = `<div class="csv-preview">
      <div class="csv-preview-head">
        <span>Preview${st.csvFileName ? ': ' + esc(st.csvFileName) : ''}</span>
        <span class="badge b-get">${prev.totalRows} row${prev.totalRows === 1 ? '' : 's'} · ${prev.headers.length} col${prev.headers.length === 1 ? '' : 's'}</span>
      </div>
      <div class="tbl-wrap"><table>
        <thead><tr>${prev.headers.map(h => `<th>${esc(h)}</th>`).join('')}</tr></thead>
        <tbody>${sample.map(r => `<tr>${prev.headers.map(h => `<td>${esc(r[h] ?? '')}</td>`).join('')}</tr>`).join('') || `<tr><td colspan="${prev.headers.length}" class="muted">Header row only (0 data rows).</td></tr>`}</tbody>
      </table></div>
      ${prev.totalRows > 5 ? `<div style="padding:6px 12px;font-size:11px" class="muted">Showing first 5 of ${prev.totalRows} rows.</div>` : ''}
    </div>`;
  }

  const modeTabs = `<div class="row" style="justify-content:space-between;margin-bottom:10px">
    <div class="row" style="gap:6px">
      <button type="button" class="btn sm ${st.csvMode === 'file' ? '' : 'sec'}" onclick="setCsvMode(${jsArg(it.id)}, 'file')">${svgIcon('upload', 12)}<span>Upload .csv File</span></button>
      <button type="button" class="btn sm ${st.csvMode === 'paste' ? '' : 'sec'}" onclick="setCsvMode(${jsArg(it.id)}, 'paste')">${svgIcon('spreadsheet', 12)}<span>Paste CSV</span></button>
    </div>
    ${templateBtn}
  </div>`;

  const inputArea = st.csvMode === 'paste'
    ? `<div class="field full" style="margin-bottom:12px">
        <label for="csvt_${cid}">CSV Content${it.columns && it.columns.length ? ` <span class="muted" style="font-weight:400">(Columns: <code>${esc(it.columns.join(','))}</code>)</span>` : ''}</label>
        <textarea id="csvt_${cid}" name="csv_text" rows="5" placeholder="${esc((it.columns && it.columns.length ? it.columns.join(',') + '\n' : 'name,email\n'))}" oninput="onCsvPaste(${jsArg(it.id)}, this.value)">${esc(st.csvText || '')}</textarea>
      </div>`
    : `<div class="csv-drop" id="csvd_${cid}" onclick="document.getElementById(${jsArg('csvf_' + cid)}).click()" ondragover="event.preventDefault();this.classList.add('dragover')" ondragleave="this.classList.remove('dragover')" ondrop="onCsvDrop(event, ${jsArg(it.id)})">
        <input type="file" id="csvf_${cid}" name="csv_file" accept=".csv,text/csv,text/plain" style="display:none" onchange="onCsvFilePick(${jsArg(it.id)}, this.files)">
        <div class="csv-drop-title">${svgIcon('upload', 16)}<span>${st.csvFileName ? esc(st.csvFileName) : 'Drop a .csv file here or click to browse'}</span></div>
        <div class="csv-drop-sub">${it.columns && it.columns.length ? 'Expected columns: ' + esc(it.columns.join(', ')) : 'UTF-8 CSV with header row'}</div>
      </div>`;

  const btnCls = it.danger ? 'btn danger' : 'btn';
  return `<form novalidate class="pad" style="border-bottom:${st.result !== undefined || st.error ? '1px solid var(--border)' : 'none'}" onsubmit="event.preventDefault(); requestExecute(${jsArg(it.id)})">
    ${modeTabs}
    ${inputArea}
    ${previewHtml}
    ${extraParams.length > 0 ? `<div class="form-grid">${extraParams.map(p => renderInputControl(it, p, curVals[p.name], st.fieldErrors[p.name])).join('')}</div>` : ''}
    <div class="row">
      <button type="submit" class="${btnCls}" ${st.loading ? 'disabled' : ''}>${svgIcon('upload', 13)}<span>${st.loading ? 'Importing...' : esc(it.submitLabel)}</span></button>
      ${it.source ? `<span class="muted" style="font-size:11px">Source: <code>${esc(it.source)}</code></span>` : ''}
    </div>
    ${st.confirmPending ? `<div class="confirm-bar">
      <span style="display:inline-flex;align-items:center;gap:6px">${svgIcon('alert', 14)}<span>${esc(it.confirm || 'Confirm executing ' + it.title + '?')}</span></span>
      <div class="row">
        <button type="button" class="btn danger sm" onclick="confirmExecute(${jsArg(it.id)})">Confirm &amp; Run</button>
        <button type="button" class="btn sec sm" onclick="cancelConfirm(${jsArg(it.id)})">Cancel</button>
      </div>
    </div>` : ''}
  </form>`;
}

function setCsvMode(id, mode) {
  const it = (schema.items || []).find(x => x.id === id);
  stOf(id).csvMode = mode;
  if (it) renderItemCard(it);
}
window.setCsvMode = setCsvMode;

function loadCsvFile(id, file) {
  if (!file) return;
  const it = (schema.items || []).find(x => x.id === id);
  const st = stOf(id);
  st.csvFile = file;
  st.csvFileName = file.name;
  const reader = new FileReader();
  reader.onload = () => {
    st.csvText = String(reader.result || '');
    st.csvPreview = parseCsv(st.csvText);
    if (it) renderItemCard(it);
  };
  reader.readAsText(file);
}

function onCsvFilePick(id, files) {
  if (files && files[0]) loadCsvFile(id, files[0]);
}
window.onCsvFilePick = onCsvFilePick;

function onCsvDrop(event, id) {
  event.preventDefault();
  event.currentTarget.classList.remove('dragover');
  if (event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0]) {
    loadCsvFile(id, event.dataTransfer.files[0]);
  }
}
window.onCsvDrop = onCsvDrop;

function onCsvPaste(id, text) {
  const it = (schema.items || []).find(x => x.id === id);
  const st = stOf(id);
  st.csvText = text;
  st.csvFile = null;
  st.csvFileName = '';
  st.csvPreview = text.trim() ? parseCsv(text) : null;
  if (it) {
    renderItemCard(it);
    const el = document.getElementById(`csvt_${cssId(id)}`);
    if (el) { el.focus(); el.setSelectionRange(text.length, text.length); }
  }
}
window.onCsvPaste = onCsvPaste;

function downloadCsvTemplate(id) {
  const it = (schema.items || []).find(x => x.id === id);
  if (!it || !it.columns || !it.columns.length) return;
  const content = it.columns.join(',') + '\n';
  const blob = new Blob([content], { type: 'text/csv;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = it.title.toLowerCase().replace(/[^a-z0-9]+/g, '-') + '-template.csv';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
window.downloadCsvTemplate = downloadCsvTemplate;

function renderItemCard(it) {
  const wrap = document.getElementById(`card-wrap-${cssId(it.id)}`);
  if (!wrap) return;
  const st = stOf(it.id);
  const focused = activeSub === 'item:' + it.id;
  const isReadType = ['table', 'stats', 'log', 'detail', 'chart'].includes(it.type);

  const curVals = {};
  for (const p of (it.params || [])) {
    const el = document.getElementById(`f_${cssId(it.id)}_${p.name}`);
    if (el) {
      curVals[p.name] = p.input === 'checkbox' ? el.checked : el.value;
    } else {
      curVals[p.name] = p.default;
    }
  }

  const latency = st.durationMs !== null ? `<span class="badge ${st.ok ? 'b-get' : 'b-err'}">HTTP ${st.status} · ${st.durationMs} ms</span>` : '';
  const focusBtn = !focused
    ? `<button class="btn sec sm" onclick="switchTab(${jsArg(it.groupSlug)}, ${jsArg('item:' + it.id)})">Focus</button>`
    : '';
  const rawBtn = st.result !== undefined
    ? `<button class="btn sec sm" onclick="toggleRaw(${jsArg(it.id)})">${st.rawOpen ? 'View Rendered' : 'Raw JSON'}</button>`
    : '';
  const reloadBtn = isReadType
    ? `<button class="btn sec sm" onclick="executeItem(${jsArg(it.id)}, true)" ${st.loading ? 'disabled' : ''}>${svgIcon('refresh', 12)}<span>${st.loading ? 'Loading...' : 'Refresh'}</span></button>`
    : '';

  let controlsHtml = '';
  if (it.type === 'import') {
    controlsHtml = renderImportControls(it, st, curVals);
  } else if (isReadType && (it.params || []).length > 0) {
    controlsHtml = `<form novalidate class="filter-bar" onsubmit="event.preventDefault(); executeItem(${jsArg(it.id)}, true)">
      ${it.params.map(p => renderInputControl(it, p, curVals[p.name], st.fieldErrors[p.name])).join('')}
      <button type="submit" class="btn" ${st.loading ? 'disabled' : ''}>${st.loading ? 'Running...' : esc(it.submitLabel)}</button>
    </form>`;
  } else if (!isReadType) {
    const btnCls = it.danger ? 'btn danger' : 'btn';
    controlsHtml = `<form novalidate class="pad" style="border-bottom:${st.result !== undefined || st.error ? '1px solid var(--border)' : 'none'}" onsubmit="event.preventDefault(); requestExecute(${jsArg(it.id)})">
      ${(it.params || []).length > 0 ? `<div class="form-grid">${it.params.map(p => renderInputControl(it, p, curVals[p.name], st.fieldErrors[p.name])).join('')}</div>` : ''}
      <div class="row">
        <button type="submit" class="${btnCls}" ${st.loading ? 'disabled' : ''}>${st.loading ? 'Running...' : esc(it.submitLabel)}</button>
        ${it.source ? `<span class="muted" style="font-size:11px">Source: <code>${esc(it.source)}</code></span>` : ''}
      </div>
      ${st.confirmPending ? `<div class="confirm-bar">
        <span style="display:inline-flex;align-items:center;gap:6px">${svgIcon('alert', 14)}<span>${esc(it.confirm || 'Confirm executing ' + it.title + '?')}</span></span>
        <div class="row">
          <button type="button" class="btn danger sm" onclick="confirmExecute(${jsArg(it.id)})">Confirm &amp; Run</button>
          <button type="button" class="btn sec sm" onclick="cancelConfirm(${jsArg(it.id)})">Cancel</button>
        </div>
      </div>` : ''}
    </form>`;
  }

  let bodyHtml = '';
  if (st.loading && st.result === undefined) {
    bodyHtml = `<div class="pad muted">Loading ${esc(it.title)}...</div>`;
  } else if (st.error) {
    bodyHtml = `<div class="pad"><div class="status-banner err"><span style="display:inline-flex;align-items:center;gap:6px">${svgIcon('alert', 14)}<span>${esc(st.error)}</span></span>${st.status ? `<code>HTTP ${st.status}</code>` : ''}</div></div>`;
  } else if (st.result !== undefined) {
    if (st.rawOpen) {
      bodyHtml = `<div class="pad"><pre>${esc(JSON.stringify(st.result, null, 2))}</pre></div>`;
    } else {
      bodyHtml = renderTypedResult(it, st);
    }
  } else if (isReadType && !it.autoLoad) {
    bodyHtml = `<div class="pad muted">Fill the parameters above and click <strong>${esc(it.submitLabel)}</strong>.</div>`;
  }

  wrap.innerHTML = `<div class="card ${it.danger ? 'danger-card' : ''}">
    <div class="card-head">
      <div class="card-title">
        ${itemIcon(it, 15)}
        <span>${esc(it.title)}</span>
        <span class="badge ${typeBadgeClass(it.type)}">${esc(it.type)}</span>
        ${transportBadge(it)}
        ${it.ability ? `<span class="badge b-warn">auth: ${esc(it.ability)}</span>` : ''}
      </div>
      <div class="row">${latency}${rawBtn}${reloadBtn}${focusBtn}</div>
    </div>
    ${it.description ? `<div class="card-desc">${esc(it.description)}</div>` : ''}
    ${controlsHtml}
    ${bodyHtml}
  </div>`;
}

function requestExecute(id) {
  const it = (schema.items || []).find(x => x.id === id);
  if (!it) return;
  const st = stOf(id);
  if (it.confirm && !st.confirmPending) {
    st.confirmPending = true;
    renderItemCard(it);
    return;
  }
  st.confirmPending = false;
  executeItem(id, true);
}
window.requestExecute = requestExecute;

function confirmExecute(id) {
  const st = stOf(id);
  st.confirmPending = false;
  executeItem(id, true);
}
window.confirmExecute = confirmExecute;

function cancelConfirm(id) {
  const it = (schema.items || []).find(x => x.id === id);
  stOf(id).confirmPending = false;
  if (it) renderItemCard(it);
}
window.cancelConfirm = cancelConfirm;

function toggleRaw(id) {
  const it = (schema.items || []).find(x => x.id === id);
  if (!it) return;
  stOf(id).rawOpen = !stOf(id).rawOpen;
  renderItemCard(it);
}
window.toggleRaw = toggleRaw;

async function executeItem(id, userTriggered) {
  const it = (schema.items || []).find(x => x.id === id);
  if (!it) return;
  const st = stOf(id);

  let vals = {}, files = {};
  try {
    ({ vals, files } = readFormValues(it));
  } catch (e) {
    st.error = 'Invalid input: ' + e.message;
    st.ok = false;
    renderItemCard(it);
    return;
  }

  st.loading = true;
  st.error = null;
  st.fieldErrors = {};
  renderItemCard(it);

  const t0 = performance.now();
  try {
    let status = 200, ok = true, payload = null;
    if (it.kind === 'endpoint') {
      let url = it.path;
      const usedPath = new Set();
      for (const ph of (it.placeholders || [])) {
        usedPath.add(ph);
        url = url.replace('{' + ph + '}', encodeURIComponent(vals[ph] ?? '')).replace(':' + ph, encodeURIComponent(vals[ph] ?? ''));
      }
      const rest = {};
      for (const [k, v] of Object.entries(vals)) {
        if (!usedPath.has(k)) rest[k] = v;
      }
      const fetchOpts = { method: it.method, headers: {} };
      if (it.method === 'GET' || it.method === 'DELETE') {
        const qs = new URLSearchParams();
        for (const [k, v] of Object.entries(rest)) {
          if (v !== null && v !== undefined && v !== '') qs.set(k, String(v));
        }
        const qstr = qs.toString();
        if (qstr) url += (url.includes('?') ? '&' : '?') + qstr;
      } else if (it.hasUpload || Object.keys(files).length > 0) {
        const fd = new FormData();
        for (const [k, v] of Object.entries(rest)) {
          if (v !== null && v !== undefined) fd.append(k, typeof v === 'object' ? JSON.stringify(v) : String(v));
        }
        for (const [k, f] of Object.entries(files)) fd.append(k, f);
        fetchOpts.body = fd;
      } else {
        fetchOpts.headers['Content-Type'] = 'application/json';
        fetchOpts.body = JSON.stringify(rest);
      }
      const res = await fetch(url, fetchOpts);
      status = res.status;
      ok = res.ok;
      const text = await res.text();
      try { payload = text ? JSON.parse(text) : null; } catch { payload = text; }
    } else if (it.kind === 'rpc') {
      const res = await fetch(schema.rpcPath || '/_lyn/rpc', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Lyn-Rpc': '1' },
        body: JSON.stringify({ fn: it.fn, args: vals }),
      });
      status = res.status;
      const data = await res.json();
      ok = res.ok && data.ok !== false;
      payload = ok ? data.result : data;
    } else {
      const res = await adminApi('invoke', {
        method: 'POST',
        body: JSON.stringify({ id: it.id, args: vals }),
      });
      status = res.status;
      ok = res.ok && res.data && res.data.ok !== false;
      payload = ok ? res.data.result : res.data;
    }

    st.durationMs = Number((performance.now() - t0).toFixed(1));
    st.status = status;
    st.ok = ok;
    if (!ok) {
      st.error = (payload && typeof payload === 'object' && payload.error) ? payload.error : `Request failed (HTTP ${status})`;
      const errs = (payload && payload.errors) || (payload && payload.data && payload.data.errors) || {};
      const flat = {};
      for (const [k, v] of Object.entries(errs)) flat[k] = Array.isArray(v) ? v[0] : String(v);
      st.fieldErrors = flat;
      st.result = payload;
    } else {
      st.error = null;
      st.result = payload;
      st.page = 1;
      if (userTriggered && ['form', 'action', 'import'].includes(it.type) && activeTab === it.groupSlug && !activeSub) {
        const siblings = (schema.items || []).filter(x => x.groupSlug === it.groupSlug && x.id !== it.id && x.autoLoad);
        for (const sib of siblings) {
          executeItem(sib.id, false);
        }
      }
    }
  } catch (e) {
    st.durationMs = Number((performance.now() - t0).toFixed(1));
    st.ok = false;
    st.status = 0;
    st.error = e.message;
  } finally {
    st.loading = false;
    renderItemCard(it);
  }
}
window.executeItem = executeItem;

// --- TYPED RESULT RENDERERS ---
function extractRows(data) {
  if (Array.isArray(data)) return data;
  if (data && typeof data === 'object') {
    for (const key of ['items', 'data', 'rows', 'records', 'entries', 'logs', 'events', 'users', 'tasks', 'results']) {
      if (Array.isArray(data[key])) return data[key];
    }
    for (const v of Object.values(data)) {
      if (Array.isArray(v)) return v;
    }
  }
  return null;
}

function formatCell(val) {
  if (val === null || val === undefined) return '<span class="muted">—</span>';
  if (typeof val === 'boolean') return `<span class="badge ${val ? 'b-get' : 'b-err'}">${val ? 'true' : 'false'}</span>`;
  if (typeof val === 'number') return `<code>${esc(val)}</code>`;
  if (typeof val === 'object') {
    const s = JSON.stringify(val);
    return `<code title="${esc(s)}">${esc(s.length > 72 ? s.slice(0, 72) + '...' : s)}</code>`;
  }
  const str = String(val);
  const low = str.toLowerCase();
  if (['active', 'completed', 'ok', 'done', 'open', 'enabled', 'pass', 'admin', 'approved'].includes(low)) {
    return `<span class="badge b-get">${esc(str)}</span>`;
  }
  if (['failed', 'error', 'deleted', 'blocked', 'suspended', 'rejected', 'critical', 'high'].includes(low)) {
    return `<span class="badge b-err">${esc(str)}</span>`;
  }
  if (['pending', 'warning', 'warn', 'medium', 'lead', 'delayed', 'in progress', 'draft'].includes(low)) {
    return `<span class="badge b-warn">${esc(str)}</span>`;
  }
  return esc(str);
}

function renderStats(it, data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    return `<div class="pad"><pre>${esc(JSON.stringify(data, null, 2))}</pre></div>`;
  }
  const scalars = [];
  const nestedArrays = [];
  for (const [k, v] of Object.entries(data)) {
    if (v === null || typeof v !== 'object') {
      scalars.push([k, v]);
    } else if (Array.isArray(v) && v.length > 0 && typeof v[0] === 'object') {
      nestedArrays.push([k, v]);
    }
  }
  let html = `<div class="pad"><div class="grid" style="margin-bottom:${nestedArrays.length ? '16px' : '0'}">${scalars.map(([k, v]) => {
    const valStr = typeof v === 'boolean' ? (v ? 'Yes' : 'No') : String(v ?? '—');
    const col = typeof v === 'boolean' ? (v ? 'color:var(--ok)' : 'color:var(--err)') : '';
    return `<div class="stat"><div class="label">${esc(humanize(k))}</div><div class="val" style="${col}">${esc(valStr)}</div></div>`;
  }).join('')}</div>`;
  for (const [k, rows] of nestedArrays) {
    const cols = Object.keys(rows[0]);
    html += `<div class="card" style="margin-bottom:12px"><div class="card-head"><span>${esc(humanize(k))}</span><span>${rows.length}</span></div>
      <div class="tbl-wrap"><table><thead><tr>${cols.map(c => `<th>${esc(humanize(c))}</th>`).join('')}</tr></thead>
      <tbody>${rows.map(r => `<tr>${cols.map(c => `<td>${formatCell(r[c])}</td>`).join('')}</tr>`).join('')}</tbody></table></div></div>`;
  }
  return html + '</div>';
}

function jumpToGroupImport(groupSlug) {
  const imp = (schema.items || []).find(x => x.groupSlug === groupSlug && x.type === 'import');
  if (!imp) return;
  const el = document.getElementById(`card-wrap-${cssId(imp.id)}`);
  if (el && !activeSub) {
    el.scrollIntoView({ behavior: 'smooth', block: 'start' });
  } else {
    openItem(imp.id);
  }
}
window.jumpToGroupImport = jumpToGroupImport;

function renderTable(it, st, isLog = false) {
  const rows = extractRows(st.result);
  if (!rows) {
    return renderDetail(st.result);
  }
  if (rows.length === 0) {
    return `<div class="pad muted">No records returned (0 rows).</div>`;
  }
  const sample = typeof rows[0] === 'object' && rows[0] !== null ? rows[0] : null;
  if (!sample) {
    return `<div class="tbl-wrap"><table><thead><tr><th>#</th><th>Value</th></tr></thead><tbody>${rows.map((v, i) => `<tr><td>${i + 1}</td><td>${formatCell(v)}</td></tr>`).join('')}</tbody></table></div>`;
  }

  const allCols = Object.keys(sample);
  const cols = (it.columns && it.columns.length)
    ? it.columns.filter(c => allCols.includes(c)).concat(allCols.filter(c => !it.columns.includes(c)))
    : allCols;

  const q = (st.search || '').trim().toLowerCase();
  let filtered = q ? rows.filter(r => cols.some(c => String(r[c] ?? '').toLowerCase().includes(q))) : rows.slice();

  if (st.sortCol) {
    const sc = st.sortCol;
    const dir = st.sortDir === 'desc' ? -1 : 1;
    filtered.sort((a, b) => {
      const av = a[sc], bv = b[sc];
      if (av === bv) return 0;
      if (av === null || av === undefined) return 1;
      if (bv === null || bv === undefined) return -1;
      if (typeof av === 'number' && typeof bv === 'number') return (av - bv) * dir;
      return String(av).localeCompare(String(bv)) * dir;
    });
  }

  const perPage = st.perPage || 25;
  const totalPages = Math.max(1, Math.ceil(filtered.length / perPage));
  const page = Math.min(Math.max(1, st.page || 1), totalPages);
  st.page = page;
  const slice = filtered.slice((page - 1) * perPage, page * perPage);
  const sid = `tbls_${cssId(it.id)}`;
  const hasGroupImport = !isLog && (schema.items || []).some(x => x.groupSlug === it.groupSlug && x.type === 'import');

  return `
    <div class="tbl-tools">
      <div class="row">
        <label for="${sid}" class="muted" style="font-size:12px">${isLog ? 'Filter log' : 'Filter'}</label>
        <input id="${sid}" name="${sid}" value="${esc(st.search || '')}" placeholder="Search ${rows.length} row(s)..." style="width:220px" oninput="tableSearch(${jsArg(it.id)}, this.value)">
        <span class="muted" style="font-size:12px">${filtered.length} of ${rows.length}</span>
      </div>
      <div class="row" style="gap:6px">
        ${hasGroupImport ? `<button class="btn sec sm" onclick="jumpToGroupImport(${jsArg(it.groupSlug)})">${svgIcon('upload', 12)}<span>Import CSV</span></button>` : ''}
        <button class="btn sec sm" onclick="exportCsv(${jsArg(it.id)})">${svgIcon('download', 12)}<span>Export CSV</span></button>
      </div>
    </div>
    <div class="tbl-wrap">
      <table>
        <thead><tr>${cols.map(c => {
          const arrow = st.sortCol === c ? svgIcon(st.sortDir === 'asc' ? 'chevron-up' : 'chevron-down', 12) : '';
          return `<th class="sortable" onclick="tableSort(${jsArg(it.id)}, ${jsArg(c)})"><span>${esc(humanize(c))}</span> ${arrow}</th>`;
        }).join('')}</tr></thead>
        <tbody>${slice.map(r => `<tr>${cols.map(c => `<td>${formatCell(r[c])}</td>`).join('')}</tr>`).join('')}</tbody>
      </table>
    </div>
    ${totalPages > 1 ? `<div class="pager">
      <span>Page ${page} of ${totalPages}</span>
      <div class="row">
        <button class="btn sec sm" ${page <= 1 ? 'disabled' : ''} onclick="tablePage(${jsArg(it.id)}, ${page - 1})">${svgIcon('arrow-left', 12)}<span>Prev</span></button>
        <button class="btn sec sm" ${page >= totalPages ? 'disabled' : ''} onclick="tablePage(${jsArg(it.id)}, ${page + 1})"><span>Next</span>${svgIcon('arrow-right', 12)}</button>
      </div>
    </div>` : ''}`;
}

function tableSearch(id, val) {
  const it = (schema.items || []).find(x => x.id === id);
  const st = stOf(id);
  st.search = val;
  st.page = 1;
  if (it) {
    renderItemCard(it);
    const el = document.getElementById(`tbls_${cssId(id)}`);
    if (el) { el.focus(); el.setSelectionRange(val.length, val.length); }
  }
}
window.tableSearch = tableSearch;

function tableSort(id, col) {
  const it = (schema.items || []).find(x => x.id === id);
  const st = stOf(id);
  if (st.sortCol === col) st.sortDir = st.sortDir === 'asc' ? 'desc' : 'asc';
  else { st.sortCol = col; st.sortDir = 'asc'; }
  if (it) renderItemCard(it);
}
window.tableSort = tableSort;

function tablePage(id, page) {
  const it = (schema.items || []).find(x => x.id === id);
  stOf(id).page = page;
  if (it) renderItemCard(it);
}
window.tablePage = tablePage;

function csvCell(v) {
  let s = String(v ?? '');
  // A spreadsheet runs a cell that starts with one of these as a formula: quote it, unless it's a plain number.
  if (typeof v !== 'number' && /^[=+\-@\t\r\n]/.test(s) && !/^[+-]?\d+(\.\d+)?$/.test(s)) s = "'" + s;
  return '"' + s.replace(/"/g, '""') + '"';
}

function exportCsv(id) {
  const it = (schema.items || []).find(x => x.id === id);
  const rows = extractRows(stOf(id).result);
  if (!rows || !rows.length || typeof rows[0] !== 'object') return;
  const cols = Object.keys(rows[0]);
  const lines = [cols.map(csvCell).join(','), ...rows.map(r => cols.map(c => csvCell(typeof r[c] === 'object' && r[c] !== null ? JSON.stringify(r[c]) : r[c])).join(','))];
  const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = (it ? it.title.toLowerCase().replace(/[^a-z0-9]+/g, '-') : 'export') + '.csv';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
window.exportCsv = exportCsv;

function renderChart(data) {
  let series = [];
  const rows = extractRows(data);
  if (rows && rows.length && typeof rows[0] === 'object') {
    const keys = Object.keys(rows[0]);
    const labelKey = keys.find(k => ['label', 'name', 'title', 'category', 'status', 'column', 'role', 'key'].includes(k.toLowerCase())) || keys[0];
    const valKey = keys.find(k => ['value', 'count', 'total', 'amount', 'points', 'score', 'pct'].includes(k.toLowerCase())) || keys.find(k => typeof rows[0][k] === 'number');
    if (valKey) {
      series = rows.map(r => ({ label: String(r[labelKey] ?? ''), value: Number(r[valKey] ?? 0), color: r.color || null }));
    }
  } else if (data && typeof data === 'object' && !Array.isArray(data)) {
    for (const [k, v] of Object.entries(data)) {
      if (typeof v === 'number') series.push({ label: humanize(k), value: v, color: null });
    }
  }
  if (!series.length) return renderDetail(data);
  const max = Math.max(1, ...series.map(s => Math.abs(s.value)));
  const total = series.reduce((a, s) => a + Math.max(0, s.value), 0);
  return `<div class="pad"><div class="bar-chart">${series.map(s => {
    const pct = Math.max(0, Math.min(100, (Math.abs(s.value) / max) * 100));
    const share = total > 0 ? ` (${Math.round((Math.max(0, s.value) / total) * 100)}%)` : '';
    const bg = s.color ? `background:${esc(s.color)}` : '';
    return `<div class="bar-row">
      <div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(s.label)}">${esc(s.label)}</div>
      <div class="bar-track"><div class="bar-fill" style="width:${pct}%;${bg}"></div></div>
      <div class="bar-val">${esc(s.value)}${share}</div>
    </div>`;
  }).join('')}</div></div>`;
}

function renderDetail(data) {
  if (data === null || data === undefined || typeof data !== 'object') {
    return `<div class="pad"><pre>${esc(String(data ?? 'null'))}</pre></div>`;
  }
  if (Array.isArray(data)) {
    return `<div class="pad"><pre>${esc(JSON.stringify(data, null, 2))}</pre></div>`;
  }
  const entries = Object.entries(data);
  if (!entries.length) return `<div class="pad muted">Empty object ({})</div>`;
  return `<div class="tbl-wrap"><table><tbody>${entries.map(([k, v]) => {
    const valHtml = (v !== null && typeof v === 'object')
      ? `<pre style="max-height:180px">${esc(JSON.stringify(v, null, 2))}</pre>`
      : formatCell(v);
    return `<tr><th style="width:220px">${esc(humanize(k))}</th><td>${valHtml}</td></tr>`;
  }).join('')}</tbody></table></div>`;
}

function renderTypedResult(it, st) {
  if (it.type === 'stats') return renderStats(it, st.result);
  if (it.type === 'table') return renderTable(it, st, false);
  if (it.type === 'log') return renderTable(it, st, true);
  if (it.type === 'chart') return renderChart(st.result);
  if (it.type === 'detail') return renderDetail(st.result);
  if (it.type === 'import') {
    const banner = `<div class="status-banner ok"><span style="display:inline-flex;align-items:center;gap:6px">${svgIcon('check', 14)}<span>${esc(it.title)} completed</span></span><code>HTTP ${st.status} · ${st.durationMs} ms</code></div>`;
    return `<div class="pad" style="padding-bottom:0">${banner}</div>${renderStats(it, st.result)}`;
  }

  const banner = `<div class="status-banner ok"><span style="display:inline-flex;align-items:center;gap:6px">${svgIcon('check', 14)}<span>${esc(it.title)} succeeded</span></span><code>HTTP ${st.status} · ${st.durationMs} ms</code></div>`;
  const rows = extractRows(st.result);
  const inner = rows ? renderTable(it, st, false)
    : (st.result !== null && typeof st.result === 'object' ? renderDetail(st.result) : `<pre>${esc(JSON.stringify(st.result, null, 2))}</pre>`);
  return `<div class="pad">${banner}</div>${inner}`;
}

async function boot(readHash = true) {
  const res = await adminApi('schema');
  if (!res.ok || !res.data || res.data.ok === false) {
    document.getElementById('admin-main').innerHTML = `<div class="card danger-card"><div class="pad" style="color:var(--err-text)">Failed to load Admin schema: ${esc((res.data && res.data.error) || ('HTTP ' + res.status))}</div></div>`;
    return;
  }
  schema = res.data;
  if (readHash && location.hash.length > 1) {
    const parts = location.hash.slice(1).split('/');
    const tab = decodeURIComponent(parts[0] || 'overview');
    const sub = parts[1] ? decodeURIComponent(parts.slice(1).join('/')) : null;
    if (tab === 'overview' || tab === 'rbac' || tab === 'docs' || (schema.groups || []).some(g => g.slug === tab)) {
      activeTab = tab;
      activeSub = sub;
    }
  }
  renderTopTabs();
  renderCurrentView();
}

boot(true);
</script>
</body>
</html>
"""

_ADMIN_LOGIN_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign In — __ADMIN_TITLE__</title>
<script>(()=>{try{const t=localStorage.getItem('lyn_studio_theme')||(matchMedia('(prefers-color-scheme:light)').matches?'light':'dark');document.documentElement.dataset.theme=t;}catch{}})();</script>
<style>
  :root{--bg:#262626;--panel:#303030;--panel2:#3a3a3a;--code-bg:#1c1c1c;--border:#444444;--border-hover:#5c6385;--th-bg:rgba(255,255,255,.04);--text:#e6e6e6;--muted:#a6a6a6;--accent:#8892bf;--accent2:#4f5b93;--btn-text:#ffffff;--link:#99a7e0;--err:#f43f5e;--err-text:#fda4af;--tb-bg:#4f5b93;--tb-border:#353d66;--tb-text:#eef0fa;--tb-pill-bg:rgba(0,0,0,.22);--tb-pill-border:rgba(255,255,255,.22);--topbar-h:52px;color-scheme:dark}
  :root[data-theme="light"]{--bg:#f2f2f2;--panel:#ffffff;--panel2:#e6e8f2;--code-bg:#f7f7f7;--border:#cccccc;--border-hover:#8892bf;--th-bg:#eceef6;--text:#333333;--muted:#666666;--accent:#4f5b93;--accent2:#8892bf;--btn-text:#ffffff;--link:#336699;--err:#cc2244;--err-text:#b91c1c;--tb-bg:#8892bf;--tb-border:#4f5b93;--tb-text:#ffffff;--tb-pill-bg:rgba(53,61,102,.32);--tb-pill-border:rgba(255,255,255,.28);color-scheme:light}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 "Fira Sans",ui-sans-serif,system-ui,-apple-system,sans-serif;min-height:100vh;display:flex;flex-direction:column}
  .ico{display:inline-block;vertical-align:middle;flex-shrink:0}
  .topbar{height:var(--topbar-h);background:var(--tb-bg);border-bottom:4px solid var(--tb-border);display:flex;align-items:center;justify-content:space-between;padding:0 14px;color:var(--tb-text);box-shadow:0 2px 6px rgba(0,0,0,.18)}
  .tb-left,.tb-right{display:flex;align-items:center;gap:8px}
  .tb-brand{display:flex;align-items:center;gap:7px;font-weight:700;font-size:15px;color:#ffffff}
  .lyn-mark{display:inline-flex;align-items:center;justify-content:center;padding:2px 12px 4px;border-radius:999px;background:#4f5b93;border:2px solid rgba(255,255,255,.8);color:#ffffff;font:italic 800 20px/1.05 ui-sans-serif,system-ui,sans-serif;letter-spacing:-.02em;text-shadow:0 1px 2px rgba(0,0,0,.35)}
  .icon-btn,.pill{height:28px;border-radius:3px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:5px;background:var(--tb-pill-bg);border:1px solid var(--tb-pill-border);color:#ffffff;text-decoration:none;font-size:12px}
  .icon-btn{width:28px;padding:0}
  .pill{padding:0 10px}
  .icon-btn:hover,.pill:hover{background:rgba(0,0,0,.34)}
  .wrap{flex:1;display:flex;align-items:center;justify-content:center;padding:28px 16px}
  .card{width:100%;max-width:420px;background:var(--panel);border:1px solid var(--border);border-top:3px solid var(--accent);border-radius:3px;box-shadow:0 10px 28px rgba(0,0,0,.22);overflow:hidden}
  .card-head{padding:12px 18px;border-bottom:1px solid var(--border);background:var(--th-bg);display:flex;justify-content:space-between;align-items:center;font-size:12px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--muted)}
  .card-head-left{display:inline-flex;align-items:center;gap:6px}
  .pad{padding:20px 22px 22px}
  h1{margin:0 0 6px;font-size:19px;font-weight:600}
  .sub{margin:0 0 18px;font-size:13px;color:var(--muted)}
  .field{display:flex;flex-direction:column;gap:5px;margin-bottom:14px}
  label{font-size:12px;font-weight:600;color:var(--text)}
  .pw-wrap{position:relative;display:flex}
  input{width:100%;background:var(--code-bg);border:1px solid var(--border);color:var(--text);border-radius:3px;padding:9px 11px;font:13px ui-monospace,SFMono-Regular,Menlo,monospace}
  input:focus{outline:none;border-color:var(--accent)}
  .pw-toggle{position:absolute;right:6px;top:50%;transform:translateY(-50%);background:none;border:none;color:var(--muted);cursor:pointer;display:inline-flex;align-items:center;padding:4px 6px}
  .pw-toggle:hover{color:var(--text)}
  .btn{width:100%;background:var(--accent);color:var(--btn-text);border:none;padding:10px 14px;border-radius:3px;font:600 13px/1 "Fira Sans",ui-sans-serif,system-ui;cursor:pointer;margin-top:4px;display:inline-flex;align-items:center;justify-content:center;gap:7px}
  .btn:hover{filter:brightness(1.08)}
  .btn:disabled{opacity:.55;cursor:not-allowed}
  .err{display:none;padding:10px 12px;border-radius:3px;margin-bottom:14px;background:rgba(244,63,94,.14);border:1px solid rgba(244,63,94,.4);color:var(--err-text);font-size:13px}
  .err.show{display:block}
  .foot{margin-top:16px;padding-top:12px;border-top:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;font-size:12px;color:var(--muted)}
  .dev-box{margin-top:16px;padding-top:14px;border-top:1px solid var(--border)}
  .dev-head{display:flex;align-items:center;gap:6px;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin-bottom:8px}
  .dev-list{display:flex;flex-direction:column;gap:6px}
  .dev-acc{width:100%;display:flex;align-items:center;justify-content:space-between;gap:10px;padding:9px 11px;background:var(--code-bg);border:1px solid var(--border);border-radius:3px;color:var(--text);cursor:pointer;text-align:left;font:inherit}
  .dev-acc:hover{border-color:var(--accent);background:var(--panel2)}
  .dev-acc-info{display:flex;flex-direction:column;min-width:0}
  .dev-acc-info strong{font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .dev-acc-mail{font:11px ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--muted)}
  .dev-acc-right{display:inline-flex;align-items:center;gap:8px;flex-shrink:0}
  .badge-admin{padding:2px 6px;border-radius:3px;font:600 10px/1 ui-monospace,monospace;background:rgba(16,185,129,.15);color:#6ee7b7;text-transform:uppercase}
  :root[data-theme="light"] .badge-admin{color:#047857}
  .dev-go{font-size:12px;font-weight:600;color:var(--link)}
  a{color:var(--link);text-decoration:none;display:inline-flex;align-items:center;gap:4px}
  a:hover{text-decoration:underline}
</style>
</head>
<body>
<header class="topbar">
  <div class="tb-left">
    <div class="tb-brand"><span class="lyn-mark">lyn</span> __ADMIN_TITLE__</div>
  </div>
  <div class="tb-right">
    __STUDIO_LINK__
    <button class="icon-btn" id="toggle-theme" title="Switch theme" aria-label="Switch theme"></button>
    <a class="pill" href="/">
      <span>App</span>
      <svg class="ico" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
    </a>
  </div>
</header>
<main class="wrap">
  <div class="card">
    <div class="card-head">
      <span class="card-head-left">
        <svg class="ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
        <span>Admin Authentication</span>
      </span>
      <span>__ADMIN_PREFIX__</span>
    </div>
    <div class="pad">
      <h1>Sign in to __ADMIN_TITLE__</h1>
      <p class="sub">Enter your administrator credentials to access grouped endpoints and RPC actions.</p>
      <div id="login-error" class="err" role="alert"></div>
      <form id="admin-login-form" autocomplete="on">
        <div class="field">
          <label for="admin-email">Email or Username</label>
          <input id="admin-email" name="email" type="text" autocomplete="username" placeholder="admin@example.com" required autofocus>
        </div>
        <div class="field">
          <label for="admin-password">Password</label>
          <div class="pw-wrap">
            <input id="admin-password" name="password" type="password" autocomplete="current-password" placeholder="Password" required style="padding-right:38px">
            <button type="button" class="pw-toggle" id="pw-toggle" aria-label="Show password"></button>
          </div>
        </div>
        <button type="submit" class="btn" id="login-submit">
          <svg class="ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><polyline points="10 17 15 12 10 7"/><line x1="15" y1="12" x2="3" y2="12"/></svg>
          <span id="login-submit-text">Sign In</span>
        </button>
      </form>
      __DEV_PICKER__
      <div class="foot">
        <span>Protected by Lyn Admin</span>
        <a href="/">
          <svg class="ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg>
          <span>Back to App</span>
        </a>
      </div>
    </div>
  </div>
</main>
<script>
const BASE = __BASE_JSON__;
const SUN_SVG = '<svg class="ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>';
const MOON_SVG = '<svg class="ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
const EYE_SVG = '<svg class="ico" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
const EYEOFF_SVG = '<svg class="ico" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';

function syncThemeBtn() {
  const isLight = document.documentElement.dataset.theme === 'light';
  const btn = document.getElementById('toggle-theme');
  btn.innerHTML = isLight ? MOON_SVG : SUN_SVG;
  btn.title = isLight ? 'Switch to dark theme' : 'Switch to light theme';
}
document.getElementById('toggle-theme').onclick = () => {
  const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem('lyn_studio_theme', next); } catch {}
  syncThemeBtn();
};
syncThemeBtn();

const pwToggle = document.getElementById('pw-toggle');
pwToggle.innerHTML = EYE_SVG;
pwToggle.onclick = () => {
  const pw = document.getElementById('admin-password');
  const show = pw.type === 'password';
  pw.type = show ? 'text' : 'password';
  pwToggle.innerHTML = show ? EYEOFF_SVG : EYE_SVG;
  pwToggle.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
};

document.getElementById('admin-login-form').onsubmit = async (e) => {
  e.preventDefault();
  const errEl = document.getElementById('login-error');
  const submitBtn = document.getElementById('login-submit');
  const submitText = document.getElementById('login-submit-text');
  errEl.classList.remove('show');
  submitBtn.disabled = true;
  submitText.textContent = 'Signing in...';
  try {
    const email = document.getElementById('admin-email').value.trim();
    const password = document.getElementById('admin-password').value;
    const res = await fetch(BASE + '/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Lyn-Admin': '1' },
      body: JSON.stringify({ email, password })
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      errEl.textContent = data.error || ('Sign-in failed (HTTP ' + res.status + ')');
      errEl.classList.add('show');
      return;
    }
    window.location.href = BASE;
  } catch (err) {
    errEl.textContent = err.message || 'Network error while signing in.';
    errEl.classList.add('show');
  } finally {
    submitBtn.disabled = false;
    submitText.textContent = 'Sign In';
  }
};

document.querySelectorAll('[data-dev-id]').forEach(btn => {
  btn.onclick = async () => {
    const errEl = document.getElementById('login-error');
    errEl.classList.remove('show');
    btn.disabled = true;
    try {
      const res = await fetch(BASE + '/api/dev-login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Lyn-Admin': '1' },
        body: JSON.stringify({ id: btn.dataset.devId })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.ok === false) {
        errEl.textContent = data.error || ('Quick sign-in failed (HTTP ' + res.status + ')');
        errEl.classList.add('show');
        return;
      }
      window.location.href = BASE;
    } catch (err) {
      errEl.textContent = err.message || 'Network error while signing in.';
      errEl.classList.add('show');
    } finally {
      btn.disabled = false;
    }
  };
});
</script>
</body>
</html>
"""

_ADMIN_FORBIDDEN_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Access Denied — __ADMIN_TITLE__</title>
<script>(()=>{try{const t=localStorage.getItem('lyn_studio_theme')||(matchMedia('(prefers-color-scheme:light)').matches?'light':'dark');document.documentElement.dataset.theme=t;}catch{}})();</script>
<style>
  :root{--bg:#262626;--panel:#303030;--border:#444444;--text:#e6e6e6;--muted:#a6a6a6;--err:#f43f5e;--accent:#8892bf;color-scheme:dark}
  :root[data-theme="light"]{--bg:#f2f2f2;--panel:#ffffff;--border:#cccccc;--text:#333333;--muted:#666666;--err:#cc2244;--accent:#4f5b93;color-scheme:light}
  body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 "Fira Sans",ui-sans-serif,system-ui,sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
  .card{max-width:440px;width:100%;background:var(--panel);border:1px solid var(--border);border-top:3px solid var(--err);border-radius:3px;padding:22px}
  h1{margin:0 0 8px;font-size:19px;display:flex;align-items:center;gap:8px}
  p{margin:0 0 18px;color:var(--muted)}
  .row{display:flex;gap:10px;flex-wrap:wrap}
  .btn{background:var(--accent);color:#fff;border:none;padding:8px 14px;border-radius:3px;font:600 13px/1 inherit;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:6px}
  .btn.sec{background:transparent;border:1px solid var(--border);color:var(--text)}
</style>
</head>
<body>
  <div class="card">
    <h1>
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>
      <span>403 — Access Denied</span>
    </h1>
    <p>__REASON__</p>
    <div class="row">
      <button class="btn" id="switch-account">Sign Out &amp; Switch Account</button>
      <a class="btn sec" href="/">Back to App</a>
    </div>
  </div>
<script>
const BASE = __BASE_JSON__;
document.getElementById('switch-account').onclick = async () => {
  await fetch(BASE + '/api/logout', { method: 'POST', headers: { 'X-Lyn-Admin': '1' } });
  window.location.href = BASE;
};
</script>
</body>
</html>
"""

__all__ = ["AdminPanel"]
