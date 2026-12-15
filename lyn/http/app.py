"""WSGI & ASGI-compatible Lyn Python application."""

from __future__ import annotations

import json
import os
import queue
import secrets
import time
from typing import Any, Callable, Iterable, Iterator

from ..config import Config
from ..errors import RpcError, ValidationError
from ..project import EndpointRoute, PageRoute, Project
from ..runtime.browser_runtime import BrowserRuntime
from ..runtime.live_hub import LiveEvent, LiveHub
from ..studio import RequestProfiler, Studio
from .request import Request
from .response import Response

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
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".woff2": "font/woff2",
}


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
        self._studio = Studio(project, self._profiler)

    def use(self, mw: Callable[[Request, Callable[[Request], Response]], Response]) -> App:
        self._middlewares.append(mw)
        return self

    # WSGI 1.0 entry point
    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        req = Request.from_wsgi(environ)
        res = self._dispatch_with_middleware(req)
        return res.to_wsgi(start_response)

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

        body_chunks: list[bytes] = []
        while True:
            msg = await receive()
            if msg.get("body"):
                body_chunks.append(msg["body"])
            if not msg.get("more_body", False):
                break

        req = Request.from_asgi(scope, b"".join(body_chunks))
        res = self._dispatch_with_middleware(req)
        await res.to_asgi(send)

    def handle(self, req: Request) -> Response:
        return self._dispatch_with_middleware(req)

    # --- Internal pipeline ---

    def _dispatch_with_middleware(self, req: Request) -> Response:
        t0 = time.perf_counter()

        def base_handler(r: Request) -> Response:
            return self._route_request(r)

        chain: Callable[[Request], Response] = base_handler
        for mw in reversed(self._middlewares):
            next_fn = chain
            chain = lambda r, _mw=mw, _nxt=next_fn: _mw(r, _nxt)  # noqa: E731

        res = chain(req)
        cfg = self.project.config
        if cfg.studio_enabled() and not req.path.startswith(cfg.studio_path) and req.path != "/_lyn/hmr":
            ms = (time.perf_counter() - t0) * 1000.0
            self._profiler.record(method=req.method, path=req.path, status=res.status, duration_ms=ms)
        return res

    def _route_request(self, req: Request) -> Response:
        try:
            if self.project.config.hot_reload:
                self.project.refresh()
            cfg = self.project.config
            path = req.path

            # 0. Built-in Lyn Studio Developer UI (`/_lyn/studio`)
            if cfg.studio_enabled() and (path == cfg.studio_path or path.startswith(cfg.studio_path + "/")):
                return self._studio.handle(req)

            # 1. Runtime JS assets (`/_lyn/assets/{lyn,nav,hmr}.js`)
            if path.startswith(cfg.assets_path + "/") and req.method == "GET":
                asset_name = path[len(cfg.assets_path) + 1 :]
                content = BrowserRuntime.asset_content(asset_name)
                if content is None:
                    return Response.text("Not Found", status=404)
                return Response(
                    content,
                    status=200,
                    headers={
                        "content-type": "application/javascript; charset=utf-8",
                        "cache-control": "public, max-age=3600",
                    },
                )

            # 2. Server Function RPC (`POST /_lyn/rpc`)
            if path == cfg.rpc_path and req.method == "POST":
                return self._handle_rpc(req)

            # 3. Realtime live() polling & SSE (`GET /_lyn/live`)
            if path == cfg.live_path and req.method == "GET":
                return self._handle_live(req)

            # 4. Dev hot-reload poll (`GET /_lyn/hmr`)
            if path == "/_lyn/hmr" and req.method == "GET" and cfg.hot_reload:
                return Response.json({"version": self.project.version_token()})

            # 5. Static files in `public/`
            if req.method in ("GET", "HEAD"):
                static_res = self._try_static(path)
                if static_res is not None:
                    return static_res

            # 6. Custom JSON / multipart endpoints (`@route("/api/...")`)
            ep_hit = self.project.match_endpoint(req.method, path)
            if ep_hit is not None:
                return self._handle_endpoint(ep_hit[0], ep_hit[1], req)

            # 7. File-based & annotated `.lynpy` Pages
            if req.method == "GET":
                page_hit = self.project.match_page(path)
                if page_hit is not None:
                    return self._handle_page(page_hit[0], page_hit[1], req)
                if self.project.not_found_route is not None:
                    res = self.project.render_page_route(self.project.not_found_route, request_path=path)
                    return Response.html(res["html"], status=404)

            return Response.html("<h1>404 Not Found</h1>", status=404)
        except ValidationError as exc:
            return Response.json({"ok": False, "error": str(exc), "data": exc.data}, status=422)
        except RpcError as exc:
            return Response.json({"ok": False, "error": str(exc), "data": exc.data}, status=exc.status)
        except Exception as exc:
            return Response.json({"ok": False, "error": str(exc)}, status=500)

    def _handle_rpc(self, req: Request) -> Response:
        if "json" not in req.content_type.lower():
            return Response.json({"ok": False, "error": "RPC requires application/json"}, status=415)

        if self.project.config.csrf_verifier is not None:
            if not self.project.config.csrf_verifier(req):
                return Response.json({"ok": False, "error": "Invalid CSRF token"}, status=419)
        elif req.header("x-lyn-rpc") != "1" and not req.header("x-csrf-token"):
            return Response.json({"ok": False, "error": "Missing X-Lyn-Rpc header"}, status=403)

        payload = req.json
        if not isinstance(payload, dict):
            return Response.json({"ok": False, "error": "Invalid JSON payload"}, status=400)

        user = req.user
        if user is None and self.project.config.auth_resolver is not None:
            user = self.project.config.auth_resolver(req)
        result = self.project.server_registry.dispatch(payload, request=req, user=user)
        return Response.json(result, status=200)

    def _handle_live(self, req: Request) -> Response:
        raw_ch = req.query.get("channels", "")
        channels = [c.strip() for c in raw_ch.split(",") if c.strip()]
        since = req.query.get("since") or req.header("last-event-id") or "0"
        user = req.user
        if user is None and self.project.config.auth_resolver is not None:
            user = self.project.config.auth_resolver(req)

        if req.query.get("stream") == "1":
            allowed = [c for c in channels if LiveHub.authorized(c, user=user)]
            allowed_set = set(allowed)
            initial = LiveHub.events_since(since, channels=allowed, user=user)
            timeout_sec = float(req.query.get("timeout") or 25.0)

            def sse_stream() -> Iterator[bytes]:
                for ev in initial["events"]:
                    yield f"id: {ev['id']}\ndata: {json.dumps(ev)}\n\n".encode("utf-8")
                q: queue.Queue[LiveEvent] = queue.Queue()
                LiveHub.register_sse_queue(q)
                try:
                    deadline = time.monotonic() + min(max(timeout_sec, 0.05), 30.0)
                    while True:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        try:
                            ev_obj = q.get(timeout=min(0.25, rem))
                            if ev_obj.channel in allowed_set:
                                payload = ev_obj.to_dict()
                                yield f"id: {ev_obj.id}\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
                        except queue.Empty:
                            continue
                    yield b": keepalive\n\n"
                finally:
                    LiveHub.unregister_sse_queue(q)

            return Response.stream(
                sse_stream(),
                status=200,
                headers={
                    "content-type": "text/event-stream; charset=utf-8",
                    "cache-control": "no-cache",
                    "x-accel-buffering": "no",
                },
            )

        data = LiveHub.events_since(since, channels=channels, user=user)
        etag_hdr = f'"{data["etag"]}"'
        if req.header("if-none-match") == etag_hdr and not data["events"]:
            return Response(b"", status=304, headers={"etag": etag_hdr})
        return Response.json(data, status=200, headers={"etag": etag_hdr, "cache-control": "no-cache"})

    def _handle_endpoint(self, route: EndpointRoute, path_params: dict[str, str], req: Request) -> Response:
        user = req.user
        if user is None and self.project.config.auth_resolver is not None:
            user = self.project.config.auth_resolver(req)
        if route.fn_def.auth is not None and user is None:
            return Response.json({"ok": False, "error": "Authentication required"}, status=401)

        all_inputs: dict[str, Any] = dict(req.params)
        all_inputs.update(path_params)

        pos_args: list[Any] = []
        kw_args: dict[str, Any] = {}
        missing = object()

        for p in route.fn_def.params:
            if p.name in ("request", "req"):
                val: Any = req
            elif p.name in ("file", "upload"):
                val = req.file(p.name) or (next(iter(req.files.values()), None) if req.files else all_inputs.get(p.name, missing))
            elif p.name == "files":
                val = req.files
            elif p.name in req.files:
                val = req.files[p.name]
            elif p.name in all_inputs:
                val = all_inputs[p.name]
            else:
                val = missing

            if val is not missing and p.annotation == "int" and isinstance(val, str):
                try:
                    val = int(val)
                except ValueError:
                    pass

            if p.kind == "req":
                pos_args.append(None if val is missing else val)
            elif p.kind == "opt":
                if val is not missing:
                    pos_args.append(val)
            elif p.kind == "keyreq":
                kw_args[p.name] = None if val is missing else val
            elif p.kind == "keyopt":
                if val is not missing:
                    kw_args[p.name] = val

        fn = getattr(route.mod, route.fn_def.name)
        result = fn(*pos_args, **kw_args)
        if isinstance(result, Response):
            return result
        return Response.json(result, status=200)

    def _handle_page(self, route: PageRoute, path_params: dict[str, str], req: Request) -> Response:
        csrf = req.cookies.get("_lyn_csrf") or secrets.token_hex(16)
        rendered = self.project.render_page_route(
            route,
            params=path_params,
            request_path=req.path,
            csrf_token=csrf,
        )
        if rendered.get("redirect"):
            return Response.redirect(rendered["redirect"], status=rendered["status"])

        headers = {"x-content-type-options": "nosniff"}
        if "_lyn_csrf" not in req.cookies:
            headers["set-cookie"] = f"_lyn_csrf={csrf}; Path=/; SameSite=Lax"
        return Response.html(rendered["html"], status=rendered["status"], headers=headers)

    def _try_static(self, path: str) -> Response | None:
        pub = self.project.config.public_path
        if not os.path.isdir(pub):
            return None
        clean = path.lstrip("/")
        if not clean or ".." in clean.split("/"):
            return None
        full = os.path.abspath(os.path.join(pub, clean))
        if not (full.startswith(pub + os.sep) and os.path.isfile(full)):
            return None
        _, ext = os.path.splitext(full)
        mime = MIME_TYPES.get(ext.lower(), "application/octet-stream")
        with open(full, "rb") as fh:
            data = fh.read()
        return Response(
            data,
            status=200,
            headers={"content-type": mime, "cache-control": "public, max-age=300"},
        )
