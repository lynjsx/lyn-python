"""ASGI 3.0 integration (Uvicorn, Hypercorn, FastAPI, Starlette)."""

from __future__ import annotations

from typing import Any, Callable

from ..auth import Auth
from ..http.app import App
from ..http.request import Request
from ..project import Project
from ..runtime.raw_html import RawHtml


class AsgiApp:
    """Native ASGI 3.0 callable wrapping a Lyn `App`."""

    def __init__(self, path_or_project: str | Project | App, *, hot: bool = False) -> None:
        if isinstance(path_or_project, App):
            self.lyn_app = path_or_project
        elif isinstance(path_or_project, Project):
            self.lyn_app = App(path_or_project)
        else:
            self.lyn_app = App.from_config(path_or_project, hot=hot)

    async def __call__(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        await self.lyn_app.asgi(scope, receive, send)

    def render(self, component: str, **props: Any) -> RawHtml:
        html, _ = self.lyn_app.project.render_fragment(component, props, include_scripts=True)
        return RawHtml(html)


class RequestScope:
    """ASGI middleware: Auth.login() in an endpoint of the host app holds for that request only."""

    def __init__(self, app: Callable[..., Any]) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        async def send_with_cookies(msg: dict[str, Any]) -> None:
            if msg.get("type") == "http.response.start":
                # Auth.attempt(), login(remember=) and logout() in an endpoint of the host app set their cookie here
                cookies = [(b"set-cookie", c.encode("latin-1")) for c in Auth.take_response_cookies()]
                if cookies:
                    msg = {**msg, "headers": [*(msg.get("headers") or []), *cookies]}
            await send(msg)

        with Auth.request_scope(lambda: Request.from_asgi(scope, b"")):
            await self.app(scope, receive, send_with_cookies)


def mount_fastapi(fastapi_app: Any, path_or_project: str | Project | App, *, mount_path: str = "/_lyn", hot: bool = False) -> AsgiApp:
    """Mounts Lyn's runtime endpoints (`/_lyn/assets`, `/_lyn/rpc`, `/_lyn/live`, `/_lyn/studio`) onto a FastAPI/Starlette app.

    Because FastAPI's `.mount("/_lyn", ...)` strips the prefix from `scope["path"]`,
    this wrapper restores the mount prefix before dispatching into `lyn_app.asgi`.

    Also adds `RequestScope` to the app. Call this after adding your own middleware, so that theirs run inside it.
    """
    asgi = AsgiApp(path_or_project, hot=hot)
    prefix = mount_path.rstrip("/")

    async def prefixed_asgi(scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        if scope.get("type") == "http":
            sub_path = str(scope.get("path", "/"))
            if not sub_path.startswith(prefix):
                scope = dict(scope, path=f"{prefix}{sub_path}")
        await asgi(scope, receive, send)

    fastapi_app.mount(prefix, prefixed_asgi)
    started = getattr(fastapi_app, "middleware_stack", None)
    if started is not None:  # mounted while the app starts (its lifespan), when add_middleware() refuses
        fastapi_app.middleware_stack = RequestScope(started)
    elif hasattr(fastapi_app, "add_middleware"):
        fastapi_app.add_middleware(RequestScope)
    return asgi
