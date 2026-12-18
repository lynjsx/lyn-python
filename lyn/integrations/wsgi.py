"""WSGI 1.0 integration (Gunicorn, uWSGI, Werkzeug, Waitress)."""

from __future__ import annotations

from typing import Any, Callable, Iterable

from ..auth import Auth
from ..http.app import App
from ..http.request import Request
from ..project import Project


def wsgi_app(path_or_project: str | Project | App, *, hot: bool = False) -> App:
    """Returns a standard WSGI callable (`(environ, start_response) -> Iterable[bytes]`)."""
    if isinstance(path_or_project, App):
        return path_or_project
    if isinstance(path_or_project, Project):
        return App(path_or_project)
    return App.from_config(path_or_project, hot=hot)


class WsgiMiddleware:
    """Intercepts `/_lyn/*` (assets, RPC, live, HMR, studio) before delegating to a host WSGI app."""

    def __init__(self, host_app: Callable[..., Any], lyn_app: App | Project | str, *, prefix: str = "/_lyn") -> None:
        self._host_app = host_app
        self.lyn_app = wsgi_app(lyn_app)
        self._prefix = prefix.rstrip("/")

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        path = str(environ.get("PATH_INFO", "/"))
        if path == self._prefix or path.startswith(self._prefix + "/"):
            return self.lyn_app(environ, start_response)

        def start(status: str, headers: list[tuple[str, str]], *exc_info: Any) -> Any:
            # Auth.attempt(), login(remember=) and logout() in a view of the host app set their cookie here
            cookies = [("Set-Cookie", c) for c in Auth.take_response_cookies()]
            return start_response(status, [*headers, *cookies], *exc_info)

        # Auth.login() in a view of the host app must not sign in the next visitor
        with Auth.request_scope(lambda: Request.from_wsgi({**environ, "wsgi.input": None, "CONTENT_LENGTH": ""})):
            return self._host_app(environ, start)
