"""WSGI & ASGI-compatible Lyn Python application."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import queue
import re
import secrets
import threading
import time
import weakref
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import quote, urlsplit

from .. import error_details
from .._json import dumps as json_dumps
from .._net import parse_ip, rate_limit_address
from ..activity_store import ActivityStore
from ..auth import Auth
from ..config import Config
from ..db import record_queries, recorded_queries, stop_recording
from ..env import Env
from ..errors import AuthError, CompileError, LynError, RateLimitError, RpcError, ValidationError
from ..project import EndpointRoute, PageRoute, Project
from ..middleware import Middleware, middleware_of, user_after
from ..runtime.browser_runtime import BrowserRuntime
from ..runtime.live_hub import LiveEvent, LiveHub
from ..runtime.raw_html import RawHtml
from ..runtime.server_registry import check_auth, check_permissions, coerce_argument, parse_annotation
from ..service import SIG_HEADER, Service
from ..storage import Storage
from ..studio import RequestProfiler, Studio
from .request import BodyCutShort, JsonBodyError, PayloadTooLarge, Request
from .response import Response

log = logging.getLogger("lyn")
_LYN = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep

MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".mp4": "video/mp4",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".woff2": "font/woff2",
}

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Content types a cross-site HTML form (or a fetch with no CORS preflight) can send.
SIMPLE_BODY_TYPES = frozenset({"", "application/x-www-form-urlencoded", "multipart/form-data", "text/plain"})
_CSRF_COOKIE_RE = re.compile(r"[0-9a-f]{32}")
_CURSOR_RE = re.compile(r"[0-9]{1,18}")


def is_cross_site(req: Request) -> bool:
    """True when a browser says this request came from another site.

    Uses `Sec-Fetch-Site` when the browser sends it, else compares `Origin` with the request's host
    (`Host`, or `X-Forwarded-Host` behind a proxy). Non-browser clients send neither, so they are not refused.
    """
    sfs = req.header("sec-fetch-site").strip().lower()
    if sfs:
        return sfs == "cross-site"
    origin = req.header("origin").strip()
    if not origin:
        return False
    if origin == "null":
        return True
    try:
        netloc = urlsplit(origin).netloc.lower()
    except ValueError:  # `http://[::1`: no browser's
        return True
    hosts = {req.header("host").strip().lower()}
    fwd = req.header("x-forwarded-host").split(",", 1)[0].strip().lower()
    if fwd:
        hosts.add(fwd)
    return netloc not in hosts


def is_foreign_call(req: Request, origins: Iterable[str] = ()) -> bool:
    """True when a browser says another origin's page makes this RPC call, unless `origins` lists that one."""
    if req.header("origin").strip().lower().rstrip("/") in {str(o).lower().rstrip("/") for o in origins}:
        return False
    sfs = req.header("sec-fetch-site").strip().lower()
    return sfs not in ("same-origin", "none") if sfs else is_cross_site(req)


def _finite(raw: Any, default: float, lo: float, hi: float) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return min(max(val, lo), hi)


class _Slots:
    """Counts open live() streams, in total and by client."""

    def __init__(self) -> None:
        # Reentrant: release() can run inside take(), when the garbage collector finds a dropped stream there.
        self._lock = threading.RLock()
        self._open: dict[str, int] = {}

    def take(self, client: str, total: int, per_client: int | None) -> int:
        """0 when the stream may open (call `release` when it ends), else the HTTP status to refuse it with."""
        with self._lock:
            if sum(self._open.values()) >= total:
                return 503
            if per_client is not None and self._open.get(client, 0) >= per_client:
                return 429
            self._open[client] = self._open.get(client, 0) + 1
            return 0

    def release(self, client: str) -> None:
        with self._lock:
            left = self._open.get(client, 0) - 1
            if left > 0:
                self._open[client] = left
            else:
                self._open.pop(client, None)


class _Stream:
    """An iterator that runs `on_end` once: when it is exhausted, closed, or dropped without having been read."""

    def __init__(self, chunks: Iterator[bytes], on_end: Callable[..., Any], *args: Any) -> None:
        self._chunks = chunks
        self._end = weakref.finalize(self, on_end, *args)
        self._end.atexit = False

    def __iter__(self) -> _Stream:
        return self

    def __next__(self) -> bytes:
        try:
            return next(self._chunks)
        except BaseException:
            self._end()
            raise

    def close(self) -> None:
        try:
            self._chunks.close()  # type: ignore[attr-defined]
        finally:
            self._end()


class App:
    """Native WSGI & ASGI Lyn application.

    Works directly with Gunicorn, uWSGI, Uvicorn, Hypercorn, Flask, FastAPI/Starlette,
    Django, or our built-in zero-dep `DevServer`.
    """

    @classmethod
    def from_config(cls, path: str | None = None, *, hot: bool = False) -> App:
        cfg = Config.load_file(path or os.getcwd())
        cfg.hot_reload = hot
        return cls(Project(cfg))

    def __init__(self, project: Project) -> None:
        self.project = project
        self._middlewares: list[Callable[[Request, Callable[[Request], Response]], Response]] = []
        self._profiler = RequestProfiler()
        self._serving = False
        self._studio = Studio(project, self._profiler)
        self._admin: Any = None
        self._live_slots = _Slots()
        self._not_static: set[str] = set()  # addresses of pages and endpoints, for which public/ has no file
        if project.config.hot_reload:
            self._enable_dev_admin()
        # bootstrap.py's `app` is this App: what it added (app.use(...)) applies here
        project.attach_app(self)

    def _enable_dev_admin(self) -> None:
        # The localhost-only dev console never runs in production; app.admin() with a guard is the way there.
        if self._admin is None and not Env.is_production():
            from ..admin_panel import AdminPanel

            cfg = self.project.config
            self._admin = AdminPanel(
                project=self.project,
                allow_loopback_dev=True,
                rpc_path=cfg.rpc_path,
                studio_url=lambda: cfg.studio_path if cfg.studio_enabled() else None,
                title=self._admin_title(),
            )

    def _admin_title(self) -> str:
        """`<name> Admin` when lyn.json has a name, else `Lyn Admin`."""
        name = (self.project.config.name or "").strip()
        return f"{name} Admin" if name else "Lyn Admin"

    def hot(self, enabled: bool = True) -> App:
        """Enables hot reload, Lyn Studio (`/_lyn/studio`), and dev Lyn Admin (`/_lyn/admin`)."""
        self.project.config.hot_reload = bool(enabled)
        if enabled:
            self._enable_dev_admin()
        return self

    def studio(
        self,
        *,
        guard: Callable[[Request], Any] | None = None,
        allowed_hosts: list[str] | tuple[str, ...] = (),
    ) -> App:
        """Who may open Lyn Studio (development only; never in production). Without a guard only this machine (a
        loopback peer) gets in; `guard(request)` must return exactly True to let a request in instead. Host names
        besides localhost and IP addresses go in `allowed_hosts` (or LYN_STUDIO_HOSTS, lyn.json "studio_hosts")."""
        self._studio.guard = guard
        self._studio.allowed_hosts = [str(h) for h in allowed_hosts]
        return self

    def admin(
        self,
        *,
        guard: Callable[[Request], bool] | None = None,
        ability: str | None = None,
        authenticate: Callable[..., Any] | None = None,
        title: str | None = None,
        built_in_login: bool = True,
        require_login: bool | None = None,
        auto_discover: bool = True,
        include_all: bool = False,
        allowed_hosts: list[str] | tuple[str, ...] = (),
        prefix: str = "/_lyn/admin",
    ) -> App:
        """Enables the built-in Application Admin Console at `/_lyn/admin` (works in dev and production).

        Fail-closed in production: raises `LynError` unless at least one of `guard`, `ability`,
        `authenticate`, or `LYN_ADMIN_PASSWORD` / `LYN_ADMIN_PASSWORD_HASH` is configured.
        """
        from ..admin_panel import AdminPanel

        has_gate = (
            guard is not None
            or ability is not None
            or authenticate is not None
            or AdminPanel.has_env_credentials()
        )
        if not has_gate and Env.is_production():
            raise LynError(
                "Unguarded Lyn Admin (app.admin() without guard, ability, authenticate, or LYN_ADMIN_PASSWORD) "
                "is refused in production"
            )
        cfg = self.project.config
        self._admin = AdminPanel(
            project=self.project,
            title=title if title is not None else self._admin_title(),
            guard=guard,
            ability=ability,
            authenticate=authenticate,
            built_in_login=built_in_login,
            require_login=require_login,
            auto_discover=auto_discover,
            include_all=include_all,
            allow_loopback_dev=not has_gate,
            allowed_hosts=allowed_hosts,
            prefix=prefix,
            rpc_path=cfg.rpc_path,
            studio_url=lambda: cfg.studio_path if cfg.studio_enabled() else None,
        )
        return self

    def use(self, mw: Callable[[Request, Callable[[Request], Response]], Response]) -> App:
        self._middlewares.append(mw)
        return self

    # WSGI 1.0 entry point
    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        self.serving()
        try:
            req = Request.from_wsgi(environ, max_body_bytes=self.project.config.max_body_bytes)
        except (PayloadTooLarge, BodyCutShort) as exc:
            return self._error_json(exc).to_wsgi(start_response)
        res = self._dispatch_with_middleware(req)
        return res.to_wsgi(start_response)

    @staticmethod
    def warn_without_key() -> None:
        """Said once, at the start: in production Auth refuses to sign anything without a key."""
        if Env.is_production() and not Auth.has_secret():
            log.warning("APP_KEY isn't set (nor LYN_APP_SECRET): in production nobody can sign in without one. Make it with: python3 -c 'import secrets; print(secrets.token_hex(32))'")

    def serving(self) -> None:
        """This process answers for a server (WSGI, ASGI, Django). Where Studio is on, which is in development, its list has
        the mails the process sends from now on."""
        if not self._serving:
            self._serving = True
            self.warn_without_key()
            if self.project.config.studio_enabled():
                ActivityStore.keep_in(self.project.config.cache_path)

    # ASGI 3.0 entry point
    async def asgi(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
            return

        if scope_type != "http":
            return

        self.serving()
        limit = self.project.config.max_body_bytes
        for k, v in scope.get("headers") or []:
            if bytes(k).lower() == b"content-length":
                try:
                    declared = int(bytes(v).decode("latin-1"))
                except ValueError:
                    declared = 0
                if limit is not None and declared > limit:
                    await self._error_json(PayloadTooLarge(limit)).to_asgi(send)
                    return

        body_chunks: list[bytes] = []
        total = 0
        while True:
            msg = await receive()
            if msg.get("type") == "http.disconnect":
                return
            chunk = msg.get("body") or b""
            total += len(chunk)
            if limit is not None and total > limit:
                await self._error_json(PayloadTooLarge(limit)).to_asgi(send)
                return
            if chunk:
                body_chunks.append(chunk)
            if not msg.get("more_body", False):
                break

        req = Request.from_asgi(scope, b"".join(body_chunks))
        # Request handling is synchronous (zero async/await in app code): run it in a worker thread so a slow
        # handler or database call never stalls the event loop. contextvars are copied into the thread.
        res = await asyncio.to_thread(self._dispatch_with_middleware, req)
        await res.to_asgi(send, receive)

    def handle(self, req: Request) -> Response:
        return self._dispatch_with_middleware(req)

    # --- Internal pipeline ---

    def _dispatch_with_middleware(self, req: Request) -> Response:
        t0 = time.perf_counter()
        cfg = self.project.config
        req.trusted_proxies = list(cfg.trusted_proxies)
        # `/admin/` reaches the page /admin: middleware that compares paths must see that one
        req.path = req.path.rstrip("/") or "/"
        auth_scope = Auth.begin_request(req)
        profiled = cfg.studio_enabled() and not req.path.startswith(cfg.studio_path) and req.path != "/_lyn/hmr"
        # Studio's profiler: the SQL this request runs, with timings
        recording = record_queries() if profiled else None
        queries: list[dict[str, Any]] = []
        user: Any = None
        impersonating = False
        try:
            if cfg.hmr_enabled() and req.path != "/_lyn/hmr":
                # An edited bootstrap.py runs again before the middleware it adds is chained (see Project._load_bootstrap)
                try:
                    self.project.boot()
                except Exception as exc:
                    res = self._error_response(req, exc)
                    self._add_security_headers(req, res)
                    return res
            res = self._run_chain(req)
            for cookie in Auth.take_response_cookies():
                res.add_cookie(cookie)
            if res.cookies:
                # The answer signs somebody in (or out): no shared cache may hand it to the next visitor
                res.headers["cache-control"] = "no-store"
            if recording is not None:
                queries = recorded_queries()
                stop_recording(recording)  # before Auth.user(), whose queries aren't the request's
                recording = None
                try:
                    user, impersonating = Auth.user(), Auth.is_impersonating()
                except Exception:
                    user = None
        finally:
            Auth.end_request(auth_scope)
            if recording is not None:
                stop_recording(recording)
        self._add_security_headers(req, res)
        if profiled:
            ms = (time.perf_counter() - t0) * 1000.0
            try:
                self._profiler.record_request(
                    req,
                    res,
                    ms,
                    queries=queries,
                    route=self._profile_route(req),
                    error=self._profile_error(req, res),
                    user=user,
                    impersonating=impersonating,
                    param_names=self._rpc_param_names,
                )
            except Exception:
                log.debug("Lyn Studio could not profile a request", exc_info=True)
        return res

    def _profile_route(self, req: Request) -> dict[str, Any] | None:
        """What answered a request, for Studio's profiler: `{kind, pattern, handler, params}`."""
        cfg = self.project.config
        if req.path == cfg.rpc_path:
            body = req.json if req.is_json and isinstance(req.json, dict) else {}
            fn = body.get("fn") if isinstance(body.get("fn"), str) else ("batch" if "batch" in body else None)
            return {"kind": "rpc", "pattern": cfg.rpc_path, "handler": fn, "params": {}}
        if self._admin is not None and self._admin.handles(req.path):
            return {"kind": "admin", "pattern": self._admin.prefix, "handler": "AdminPanel", "params": {}}
        endpoint = self.project.match_endpoint(req.method, req.path)
        if endpoint is not None:
            return {"kind": "endpoint", "pattern": endpoint[0].pattern, "handler": endpoint[0].fn_def.name, "params": endpoint[1]}
        page = self.project.match_page(req.path)
        if page is not None:
            return {"kind": "page", "pattern": page[0].pattern, "handler": page[0].comp_def.name, "params": page[1]}
        return None

    def _profile_error(self, req: Request, res: Response) -> str | None:
        if req.unexpected_error is not None:  # whoever got the answer: Studio is the developer's
            return error_details.text(req.unexpected_error, self.project.config.root)
        if res.status < 500:
            return None
        try:
            found = json.loads(res.body_string)
            if isinstance(found, dict) and isinstance(found.get("error"), str):
                return found["error"]
        except (ValueError, AttributeError, TypeError):
            pass
        return f"HTTP {res.status}"

    def _rpc_param_names(self, fn: str) -> list[str] | None:
        entry = self.project.server_registry._entries.get(fn)
        return [p.name for p in entry.fn_def.params] if entry is not None else None

    def _add_security_headers(self, req: Request, res: Response) -> None:
        """Default security headers (Config.security_headers, HSTS on HTTPS); a response's own headers win."""
        cfg = self.project.config
        if (
            (cfg.studio_enabled() and (req.path == cfg.studio_path or req.path.startswith(cfg.studio_path + "/")))
            or req.path == "/_lyn/hmr"
            or (self._admin is not None and self._admin.handles(req.path))
        ):
            # An app-wide CORS middleware must never open Studio, the admin console or dev HMR to other origins.
            for name in [k for k in res.headers if k.startswith("access-control-")]:
                del res.headers[name]
        for name, value in (cfg.security_headers or {}).items():
            if value:
                res.headers.setdefault(str(name).lower(), str(value))
        hsts = cfg.hsts_value()
        if hsts and req.is_secure:
            res.headers.setdefault("strict-transport-security", hsts)

    def _run_chain(self, req: Request) -> Response:
        def base_handler(r: Request) -> Response:
            return self._route_request(r)

        chain: Callable[[Request], Response] = base_handler
        for mw in reversed(self._middlewares):
            next_fn = chain
            chain = lambda r, _mw=mw, _nxt=next_fn: _mw(r, _nxt)  # noqa: E731

        try:
            names = self.project.config.middleware
            if names:
                self.project.boot()  # the bootstrap file defines them
            res = self._response_of(Middleware.run(names, req, chain) if names else chain(req))
            # A header holding CR/LF/NUL (say, a redirect built from user input) would split the response.
            res.header_items()
        except Exception as exc:
            res = self._error_response(req, exc)
        return res

    @staticmethod
    def _response_of(answer: Any) -> Response:
        if not isinstance(answer, Response):
            raise LynError(f"A middleware must return next_fn(req) or a Response, got {type(answer).__name__}")
        return answer

    def _wants_html_error(self, req: Request, exc: BaseException) -> bool:
        """True when a 500 error should render as an HTML `<pre>` page (for browsers and `hmr.js`'s overlay)."""
        if isinstance(exc, (ValidationError, RpcError)):
            return False
        if req.method not in ("GET", "HEAD") or req.is_json:
            return False
        cfg = self.project.config
        if req.path in (cfg.rpc_path, cfg.live_path, "/_lyn/hmr") or req.path.startswith("/api/"):
            return False
        accept = req.header("accept").lower()
        if "application/json" in accept and "text/html" not in accept:
            return False
        if isinstance(exc, CompileError):
            return True
        return "text/html" in accept or req.header("x-lyn-navigate") == "1"

    @staticmethod
    def _log_failure(exc: BaseException) -> None:
        """What the terminal or the server's log says: a mistake in a source file is one line with its place, and any other
        error has its traceback from the app's own code on, without the way Lyn took there."""
        if isinstance(exc, CompileError):
            log.error("%s", exc)
            return
        trace = exc.__traceback__
        while trace is not None and trace.tb_frame.f_code.co_filename.startswith(_LYN):
            trace = trace.tb_next
        log.error("Lyn request failed", exc_info=(type(exc), exc, trace or exc.__traceback__))

    def _error_html(self, req: Request, exc: BaseException) -> Response:
        """The HTML 500 page, which `hmr.js` shows over the page that is open. (error_details: who may read what)"""
        self._log_failure(exc)
        req.unexpected_error = exc
        body = error_details.page(exc, self.project.config, req)
        return Response.html(body, status=500, headers={"cache-control": "no-store"})

    def _page_error(self, req: Request, exc: BaseException) -> Response:
        """The HTML answer when rendering a page raises: an RpcError's own status and message (they are meant for
        the client), else the 500 page."""
        if isinstance(exc, RpcError):
            body = (
                '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>Lyn error</title>\n</head>\n'
                f"<body>\n<p>{RawHtml.escape(str(exc))}</p>\n</body>\n</html>\n"
            )
            return Response.html(body, status=exc.status, headers={"cache-control": "no-store"})
        return self._error_html(req, exc)

    def _error_response(self, req: Request, exc: BaseException) -> Response:
        if self._wants_html_error(req, exc):
            return self._error_html(req, exc)
        return self._error_json(exc, req)

    def _error_json(self, exc: BaseException, req: Request | None = None) -> Response:
        """The JSON answer for an exception: its own message for errors meant for the client, a generic one else."""
        no_store = {"cache-control": "no-store"}
        if isinstance(exc, ValidationError):
            return Response.json({"ok": False, "error": str(exc), "data": exc.data}, status=422, headers=no_store)
        if isinstance(exc, RpcError):
            headers = dict(no_store)
            if isinstance(exc, RateLimitError):
                headers["retry-after"] = str(exc.retry_after)
            return Response.json({"ok": False, "error": str(exc), "data": exc.data}, status=exc.status, headers=headers)
        self._log_failure(exc)
        if req is not None:
            req.unexpected_error = exc
        return Response.json({"ok": False, **error_details.fields(exc, self.project.config, req)}, status=500, headers=no_store)

    def _route_request(self, req: Request) -> Response:
        try:
            cfg = self.project.config
            path = req.path

            # 0a. Dev hot-reload fingerprint (`GET /_lyn/hmr`) — served BEFORE project.refresh()
            # so a broken .lynpy file still returns a fresh `code` hash for hmr.js's overlay & recovery.
            if path == "/_lyn/hmr" and req.method == "GET":
                if not cfg.hmr_enabled() or not self._studio.allows(req):
                    return Response.text("Not Found", status=404)
                return Response.json(
                    self.project.hmr_fingerprint(),
                    status=200,
                    headers={"cache-control": "no-store"},
                )

            in_studio = cfg.studio_enabled() and (path == cfg.studio_path or path.startswith(cfg.studio_path + "/"))
            if cfg.hmr_enabled():
                try:
                    self.project.refresh()
                except CompileError:
                    # Studio still opens on a broken file: its Diagnostics and Components tabs read the files
                    # themselves and show the problem; the rest shows the project as it last compiled.
                    if not in_studio:
                        raise

            if req.is_json and cfg.max_json_bytes is not None and len(req.body) > cfg.max_json_bytes:
                return self._error_json(PayloadTooLarge(cfg.max_json_bytes))

            # 0. Built-in Lyn Studio Developer UI (`/_lyn/studio`)
            if in_studio:
                return self._studio.handle(req)

            # 0b. Built-in Application Admin Console (`/_lyn/admin`)
            if self._admin is not None and self._admin.handles(path):
                return self._admin.handle(req)

            # 1. Runtime JS assets (`/_lyn/assets/{lyn,nav,hmr}.js`)
            if path.startswith(cfg.assets_path + "/") and req.method == "GET":
                asset_name = path[len(cfg.assets_path) + 1 :]
                content = BrowserRuntime.asset_content(asset_name)
                if content is None:
                    return Response.text("Not Found", status=404)
                # Kept only under the address of this version: never an older runtime with a newer page
                current = req.query.get("v") == BrowserRuntime.version()
                return Response(
                    content,
                    status=200,
                    headers={
                        "content-type": "application/javascript; charset=utf-8",
                        "cache-control": "public, max-age=31536000, immutable" if current else "no-cache",
                        "x-content-type-options": "nosniff",
                    },
                )

            # 2. Server Function RPC (`POST /_lyn/rpc`)
            if path == cfg.rpc_path and req.method == "POST":
                res = self._handle_rpc(req)
                res.headers.setdefault("cache-control", "no-store")
                return res

            # 3. Realtime live() polling & SSE (`GET /_lyn/live`)
            if path == cfg.live_path and req.method == "GET":
                return self._handle_live(req)

            # 3b. Stored files behind a signed, expiring URL (`Storage.temporary_url()`)
            if path.startswith(Storage.FILES_PATH + "/") and req.method in ("GET", "HEAD"):
                return self._handle_file(req)

            # 4. Static files in `public/`
            if req.method in ("GET", "HEAD") and path not in self._not_static:
                static_res = self._try_static(path)
                if static_res is not None:
                    return static_res

            # 6. Custom JSON / multipart endpoints (`@route("/api/...")`)
            ep_hit = self.project.match_endpoint(req.method, path)
            if ep_hit is not None:
                if req.method in ("GET", "HEAD"):
                    self._answered_by(ep_hit[0], path)
                res = self._handle_endpoint(ep_hit[0], ep_hit[1], req)
                if req.header("cookie") or req.header("authorization") or "set-cookie" in res.headers:
                    # Possibly one visitor's data: a shared cache must not serve it to the next one.
                    res.headers.setdefault("cache-control", "private, no-cache")
                return res

            # 7. File-based & annotated `.lynpy` Pages
            if req.method == "GET":
                page_hit = self.project.match_page(path)
                if page_hit is not None:
                    self._answered_by(page_hit[0], path)
                    return self._handle_page(page_hit[0], page_hit[1], req)
                if self.project.not_found_route is not None:
                    not_found = self.project.not_found_route
                    user = self._resolve_user(req)
                    tok = Auth.push_request_user(user)
                    try:
                        res = Middleware.run(
                            self._page_middleware(not_found), req, lambda r: self._render_not_found(not_found, r, user_after(r, user))
                        )
                        if isinstance(res, Response) and res.status == 404:
                            return res
                    except AuthError:
                        pass  # it or its layout isn't for this visitor: the plain page below
                    finally:
                        Auth.pop_request_user(tok)

            return Response.html("<h1>404 Not Found</h1>", status=404)
        except Exception as exc:
            return self._error_response(req, exc)

    @staticmethod
    def _page_middleware(route: PageRoute) -> list[Any]:
        """The middleware of a page's layouts, outermost first, then its own."""
        parts = [*route.layouts, (route.mod, route.comp_def.name)]
        return [m for mod, name in parts for m in middleware_of(getattr(mod, name))]

    def _render_not_found(self, route: PageRoute, req: Request, user: Any) -> Response:
        self._check_layouts(route, user, req)
        self._check_component(route.mod, route.comp_def, user, req, "page")
        res = self.project.render_page_route(route, request_path=req.path, request=req)
        return Response.html(res["html"], status=404)

    def _resolve_user(self, req: Request, *, called: bool = False) -> Any:
        """Who makes the request. `called`: it is for an endpoint or a server function, which the Admin Console calls for
        whoever is signed in to it. On the app's own pages that person is nobody: the console's session isn't the app's."""
        user = req.user
        if user is None and self.project.config.auth_resolver is not None:
            user = self.project.config.auth_resolver(req)
        if user is None and Auth.changed_in_request():
            return Auth.user()  # a middleware called login() or logout(): that counts, not the cookie the request has
        if user is None and (req.cookies.get(Auth.session_cookie_name()) or req.header("authorization")):
            self.project.boot()  # the bootstrap sets the secret and connects the database the user is in
            user = Auth.user_from_request(req)
        if user is None:
            if called and self._admin is not None and self._admin.made_by_console(req):
                self.project.boot()  # it looks the account up, and the bootstrap connects the database
                user = self._admin.session_user(req)
        if user is None:
            user = Auth.user()
        if req.user is None and user is not None:
            # The one who is signed in, as `request.user` too: @auth already goes by the session cookie without
            # middleware, and code reading request.user must see the same person.
            req.user = user
        return user

    def _handle_rpc(self, req: Request) -> Response:
        if not req.is_json:
            return Response.json({"ok": False, "error": "RPC requires application/json"}, status=415)
        if is_foreign_call(req, self.project.config.rpc_origins):
            return Response.json({"ok": False, "error": "Cross-site calls are refused"}, status=403)

        if self.project.config.csrf_verifier is not None:
            if not self.project.config.csrf_verifier(req):
                return Response.json({"ok": False, "error": "Invalid CSRF token"}, status=419)
        elif req.header("x-lyn-rpc") != "1" and not req.header("x-csrf-token"):
            return Response.json({"ok": False, "error": "Missing X-Lyn-Rpc header"}, status=403)

        # A signed call from another node of the service mesh: checked, then run as the user it forwards.
        if req.header(SIG_HEADER):
            payload = Service.verify_request(
                req.body, req.header(SIG_HEADER), method=req.method, path=self.project.config.rpc_path
            )
            req.user = payload.get("user")
            tok = Auth.push_request_user(req.user)
            try:
                result = self.project.server_registry.dispatch(payload, request=req, user=req.user, trusted=True)
            finally:
                Auth.pop_request_user(tok)
            return Response.json(result, status=200)

        try:
            payload = req.json
        except JsonBodyError as exc:  # malformed, NaN / Infinity, or nested deeper than MAX_JSON_DEPTH
            return Response.json({"ok": False, "error": str(exc)}, status=400)
        if not isinstance(payload, dict):
            return Response.json({"ok": False, "error": "Invalid JSON payload"}, status=400)

        user = self._resolve_user(req, called=True)
        tok = Auth.push_request_user(user)
        try:
            result = self.project.server_registry.dispatch(payload, request=req, user=user)
        finally:
            Auth.pop_request_user(tok)
        return Response.json(result, status=200)

    def _handle_live(self, req: Request) -> Response:
        cfg = self.project.config
        raw_ch = req.query.get("channels", "")
        channels = list(dict.fromkeys(c.strip() for c in raw_ch.split(",") if c.strip()))[:100]
        since = (req.query.get("since") or req.header("last-event-id") or "0").strip()
        if not _CURSOR_RE.fullmatch(since):
            return Response.json({"ok": False, "error": "Invalid live cursor"}, status=400)
        user = self._resolve_user(req)

        if req.query.get("stream") == "1":
            allowed = [c for c in channels if LiveHub.authorized(c, user=user)]
            allowed_set = set(allowed)
            stream_headers = {
                "content-type": "text/event-stream; charset=utf-8",
                "cache-control": "private, no-cache",
                "x-accel-buffering": "no",
            }
            if not allowed:
                # Nothing will ever arrive: don't hold a connection (and a thread) for it.
                return Response.stream([b"retry: 30000\n: no channel\n\n"], headers=stream_headers)
            client = rate_limit_address(req.client_ip)
            refused = self._live_slots.take(
                client, cfg.max_live_streams, None if self._behind_unknown_proxy(req) else cfg.max_live_streams_per_client
            )
            if refused:
                return Response.json(
                    {"ok": False, "error": "Too many open streams"},
                    status=refused,
                    headers={"retry-after": "5", "cache-control": "no-store"},
                )
            # A finite number of seconds, 0.05 to 30 (a NaN would make the stream never end).
            timeout_sec = _finite(req.query.get("timeout"), 25.0, 0.05, 30.0)

            def sse_stream() -> Iterator[bytes]:
                q: queue.Queue[LiveEvent] = queue.Queue(maxsize=LiveHub.MAX_EVENTS)
                LiveHub.register_sse_queue(q)
                try:
                    # Read after the queue is there, so an event that comes in between is in one of the two (or both)
                    last = int(since)
                    while missed := LiveHub.events_since(last, channels=allowed, user=user)["events"]:  # (some at a time)
                        for ev in missed:
                            last = max(last, ev["id"])
                            yield f"id: {ev['id']}\ndata: {json_dumps(ev)}\n\n".encode("utf-8")
                    deadline = time.monotonic() + timeout_sec
                    last_ping = time.monotonic()
                    while True:
                        rem = deadline - time.monotonic()
                        if rem <= 0 or not LiveHub.has_sse_queue(q):
                            break
                        try:
                            ev_obj = q.get(timeout=min(0.25, rem))
                            if ev_obj.channel in allowed_set and ev_obj.id > last:
                                payload = ev_obj.to_dict()
                                yield f"id: {ev_obj.id}\ndata: {json_dumps(payload)}\n\n".encode("utf-8")
                        except queue.Empty:
                            if time.monotonic() - last_ping >= 15.0:
                                # A comment line: a write to a closed connection fails, ending the stream.
                                last_ping = time.monotonic()
                                yield b": ping\n\n"
                            else:
                                # Nothing to send (PEP 3333 allows an empty chunk): gives the server a chance
                                # to notice a client that has gone (ASGI checks between chunks).
                                yield b""
                    yield b": keepalive\n\n"
                finally:
                    LiveHub.unregister_sse_queue(q)

            return Response.stream(_Stream(sse_stream(), self._live_slots.release, client), headers=stream_headers)

        data = LiveHub.events_since(since, channels=channels, user=user)
        etag_hdr = f'"{data["etag"]}"'
        if req.header("if-none-match") == etag_hdr and not data["events"]:
            return Response(b"", status=304, headers={"etag": etag_hdr})
        return Response.json(data, status=200, headers={"etag": etag_hdr, "cache-control": "private, no-cache"})

    def _handle_file(self, req: Request) -> Response:
        self.project.boot()  # the bootstrap registers the disks
        found = Storage.signed_file(req.path, req.query)
        if found is None:
            return Response.text("Not Found", status=404, headers={"cache-control": "no-store"})
        key, data = found
        name = key.rpartition("/")[2]
        mime = MIME_TYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream")
        # An upload must not run as a page of this site: only images and PDF, video and plain text open in the browser.
        inline = mime.startswith(("image/", "video/", "application/pdf", "text/plain")) and mime != "image/svg+xml"
        left = int(req.query["expires"]) - int(time.time())
        headers = {
            "content-type": mime,
            "content-disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name, safe='')}",
            "x-content-type-options": "nosniff",
            "cache-control": f"private, max-age={max(left, 0)}",
        }
        if mime != "application/pdf":  # (a browser's PDF viewer doesn't open in a sandbox)
            headers["content-security-policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        return Response(data, headers=headers)

    @staticmethod
    def _behind_unknown_proxy(req: Request) -> bool:
        """True when a proxy on a private address forwards the request and isn't in `Config.trusted_proxies`: all
        visitors then share its address, and a limit per client would be one for the whole site."""
        peer = parse_ip(req.client_ip)
        return bool(req.header("x-forwarded-for")) and peer is not None and peer.is_private

    def _handle_endpoint(self, route: EndpointRoute, path_params: dict[str, str], req: Request) -> Response:
        # CSRF: a cross-site page can submit a form (or a fetch with no preflight) with the user's cookies.
        # Refuse unsafe requests the browser marks as cross-site when their body is one a form could send.
        if req.method in UNSAFE_METHODS and req.media_type in SIMPLE_BODY_TYPES and is_cross_site(req):
            return Response.json({"ok": False, "error": "Cross-site request refused"}, status=403)

        user = self._resolve_user(req, called=True)
        fn = getattr(route.mod, route.fn_def.name)
        tok = Auth.push_request_user(user)
        try:
            around = middleware_of(fn)
            if not around:
                return self._run_endpoint(route, path_params, req, fn, user)
            return self._response_of(
                Middleware.run(around, req, lambda r: self._run_endpoint(route, path_params, r, fn, user_after(r, user)))
            )
        finally:
            Auth.pop_request_user(tok)

    def _run_endpoint(self, route: EndpointRoute, path_params: dict[str, str], req: Request, fn: Any, user: Any) -> Response:
        check_auth(route.fn_def, user)
        check_permissions(route.fn_def, user, fn=fn)
        rl = getattr(route.fn_def, "rate_limit", None)
        if rl is not None:
            self.project.server_registry.rate_limiter.hit(f"route:{route.fn_def.name}", rl, req)

        kw_args = self._endpoint_arguments(route, path_params, req)
        result = fn(**kw_args)
        if isinstance(result, Response):
            return result
        return Response.json(result, status=200)

    @staticmethod
    def _endpoint_arguments(route: EndpointRoute, path_params: dict[str, str], req: Request) -> dict[str, Any]:
        """The endpoint's arguments, each matched by name: a path parameter, then the query string, a JSON body's key
        or a form field. A parameter no request value names keeps its default (one without a default is a 400);
        each value is checked and converted against the annotation, as RPC arguments are (coerce_argument). A
        `list` parameter gets every value of a repeated key (`?tag=a&tag=b`)."""
        inputs: dict[str, Any] = dict(req.params)  # (a body sent as JSON that isn't valid JSON: a 400 here)
        inputs.update(path_params)
        kwargs: dict[str, Any] = {}
        missing: list[str] = []
        for p in route.fn_def.params:
            if p.kind in ("rest", "keyrest"):
                continue
            ann = (p.annotation or "").strip()
            if p.name in ("request", "req") or ann == "Request":
                kwargs[p.name] = req
                continue
            if ann == "UploadedFile" or p.name in ("file", "upload"):
                val = req.file(p.name) or (next(iter(req.files.values()), None) if req.files else None)
                if val is not None:
                    kwargs[p.name] = val
                    continue
            if p.name == "files":
                kwargs[p.name] = req.files
                continue
            if p.name in req.files:
                kwargs[p.name] = req.files[p.name]
                continue
            base, _optional, _item = parse_annotation(ann)
            if base in ("list", "tuple") and p.name not in path_params:
                values = req.values(p.name)
                if values:
                    kwargs[p.name] = coerce_argument(p, values)
                elif p.kind in ("req", "keyreq"):
                    missing.append(p.name)
                continue
            if p.name in inputs:
                kwargs[p.name] = coerce_argument(p, inputs[p.name])
            elif p.kind in ("req", "keyreq"):
                missing.append(p.name)
        if missing:
            raise RpcError(f"Missing parameter(s): {', '.join(missing)}", 400)
        return kwargs

    def _check_component(self, mod: Any, comp_def: Any, user: Any, req: Request, kind: str) -> None:
        check_auth(comp_def, user)
        if comp_def.rate_limit is not None:
            self.project.server_registry.rate_limiter.hit(f"{kind}:{comp_def.name}", comp_def.rate_limit, req)
        check_permissions(comp_def, user, fn=getattr(mod, comp_def.name, None))

    def _check_layouts(self, route: PageRoute, user: Any, req: Request) -> None:
        for mod, layout in self.project.layout_guards(route):
            self._check_component(mod, layout, user, req, f"layout:{mod.__name__}")

    def _handle_page(self, route: PageRoute, path_params: dict[str, str], req: Request) -> Response:
        user = self._resolve_user(req)
        tok = Auth.push_request_user(user)
        try:
            around = self._page_middleware(route)
            if not around:
                return self._render_page(route, path_params, req, user)
            return self._response_of(
                Middleware.run(around, req, lambda r: self._render_page(route, path_params, r, user_after(r, user)))
            )
        finally:
            Auth.pop_request_user(tok)

    def _render_page(self, route: PageRoute, path_params: dict[str, str], req: Request, user: Any) -> Response:
        expects_json = "application/json" in req.header("accept").lower() or req.is_json
        # `@auth` / `@auth("ability")`, `@permission` and `@rate_limit` on a page, as on RPC functions and endpoints.
        # Those on a Layout hold for every page in it, but not for the sign-in page they send people to.
        try:
            if req.path != Auth.login_redirect():
                self._check_layouts(route, user, req)
            self._check_component(route.mod, route.comp_def, user, req, "page")
        except AuthError as exc:
            if exc.status == 401 and not expects_json:
                return Response.redirect(Auth.login_redirect(), status=302, allow_external=True)
            if not expects_json:
                return Response.text("Forbidden", status=exc.status)
            return Response.json({"error": str(exc)}, status=exc.status)

        # Only a token this app made (32 hex chars) is reused; anything else a client sends is replaced.
        cookie_csrf = req.cookies.get("_lyn_csrf", "")
        fresh = not _CSRF_COOKIE_RE.fullmatch(cookie_csrf)
        csrf = secrets.token_hex(16) if fresh else cookie_csrf
        try:
            rendered = self.project.render_page_route(
                route,
                params=path_params,
                request_path=req.path,
                csrf_token=csrf,
                request=req,
            )
        except Exception as exc:
            if expects_json:
                raise
            # A page is HTML, whatever the client accepts (curl sends */*): the error page, not JSON
            return self._page_error(req, exc)
        if rendered.get("redirect"):
            return Response.redirect(
                rendered["redirect"], status=rendered["status"], allow_external=bool(rendered.get("allow_external"))
            )

        # The page holds this visitor's CSRF token and perhaps their data: no shared cache may keep it.
        headers = {"x-content-type-options": "nosniff", "cache-control": "private, no-cache"}
        if fresh:
            # The page reads the token from <meta name="csrf-token">, so the cookie can be HttpOnly.
            secure = "; Secure" if req.is_secure or Env.is_production() else ""
            headers["set-cookie"] = f"_lyn_csrf={csrf}; Path=/; SameSite=Lax; HttpOnly{secure}"
        return Response.html(rendered["html"], status=rendered["status"], headers=headers)

    def _answered_by(self, route: PageRoute | EndpointRoute, path: str) -> None:
        """public/ was asked first and has no file for `path`. While the app runs without hot reload, that is asked once
        for each address a route names in full (/about, not /posts/7): such a file comes with a deploy, not in between."""
        if route.pattern == path and not self.project.config.hmr_enabled():
            self._not_static.add(path)

    def _try_static(self, path: str) -> Response | None:
        pub = self.project.config.public_path
        if not os.path.isdir(pub):
            return None
        clean = path.lstrip("/")
        if not clean or "\x00" in clean or "\\" in clean:
            return None
        segs = clean.split("/")
        if ".." in segs:
            return None
        # Dotfiles (.env, .git/, .htaccess) are never served; /.well-known/ is the one exception.
        if any(seg.startswith(".") for seg in segs) and not (segs[0] == ".well-known" and not any(s.startswith(".") for s in segs[1:])):
            return None
        full = os.path.abspath(os.path.join(pub, clean))
        if not (full.startswith(pub + os.sep) and os.path.isfile(full)):
            return None
        # A symlink in public/ must not serve a file from outside it.
        real_pub = os.path.realpath(pub)
        if not os.path.realpath(full).startswith(real_pub + os.sep):
            return None
        _, ext = os.path.splitext(full)
        mime = MIME_TYPES.get(ext.lower(), "application/octet-stream")
        with open(full, "rb") as fh:
            data = fh.read()
        return Response(
            data,
            status=200,
            headers={"content-type": mime, "cache-control": "public, max-age=300", "x-content-type-options": "nosniff"},
        )
