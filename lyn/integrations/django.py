"""Django integration: zero-dependency adapter for Django views, middleware, and templates."""

from __future__ import annotations

from typing import Any, Callable

from ..auth import Auth
from ..http.app import App
from ..http.request import Request
from ..http.response import Response
from ..project import Project
from ..runtime.raw_html import RawHtml


def set_cookies(response: Any, cookies: list[str]) -> None:
    """Puts `Set-Cookie` values on a Django response: in its cookie jar, or (one only) as a header."""
    jar = getattr(response, "cookies", None)
    for cookie in cookies:
        if hasattr(jar, "load"):
            jar.load(cookie)
        else:
            response["set-cookie"] = cookie


class DjangoAdapter:
    """Bridges Django HttpRequest / templates with a Lyn Python Project."""

    def __init__(self, path_or_project: str | Project | App, *, hot: bool = False) -> None:
        if isinstance(path_or_project, App):
            self.lyn_app = path_or_project
        elif isinstance(path_or_project, Project):
            self.lyn_app = App(path_or_project)
        else:
            self.lyn_app = App.from_config(path_or_project, hot=hot)

    def render_component(self, name: str, **props: Any) -> RawHtml:
        """Render a .lynpy island fragment for Django templates (implements `__html__()`)."""
        html, _ = self.lyn_app.project.render_fragment(name, props, include_scripts=True)
        return RawHtml(html)

    def handle_django_request(self, django_request: Any) -> tuple[int, dict[str, str], bytes]:
        """Converts a Django-like HttpRequest object into a Lyn Request and returns `(status, headers, body)`."""
        res = self._handle(django_request)
        headers: dict[str, str] = {}
        for k, v in res.header_items():  # (a dict holds one cookie: middleware() sends them all)
            headers.setdefault(k, v)
        return res.status, headers, res.body_bytes

    def _handle(self, django_request: Any) -> Response:
        self.lyn_app.serving()
        return self.lyn_app.handle(self.lyn_request(django_request, body=getattr(django_request, "body", b"") or b""))

    @staticmethod
    def lyn_request(django_request: Any, *, body: bytes = b"") -> Request:
        """The Lyn Request for a Django-like HttpRequest."""
        meta = getattr(django_request, "META", {}) or {}
        headers: dict[str, str] = {}
        if hasattr(django_request, "headers") and django_request.headers:
            for k, v in django_request.headers.items():
                headers[str(k).lower()] = str(v)
        else:
            for k, v in meta.items():
                if k.startswith("HTTP_"):
                    headers[k[5:].replace("_", "-").lower()] = str(v)
        if meta.get("CONTENT_TYPE"):
            headers.setdefault("content-type", str(meta["CONTENT_TYPE"]))

        qs = str(meta.get("QUERY_STRING", ""))
        path = str(getattr(django_request, "path", "/"))
        if qs:
            path = f"{path}?{qs}"

        return Request.build(
            method=str(getattr(django_request, "method", "GET")),
            path=path,
            headers=headers,
            body=body,
            remote_ip=str(meta.get("REMOTE_ADDR") or ""),
            scheme=str(getattr(django_request, "scheme", None) or "http"),
            through_server=True,
        )

    def middleware(self, get_response: Callable[[Any], Any], *, response_factory: Callable[..., Any]) -> Callable[[Any], Any]:
        """Creates a Django middleware intercepting `/_lyn/*` requests."""

        def _mw(django_request: Any) -> Any:
            path = str(getattr(django_request, "path", "/"))
            if path == "/_lyn" or path.startswith("/_lyn/"):
                res = self._handle(django_request)
                resp = response_factory(res.body_bytes, status=res.status)
                sent = res.header_items()
                for k, v in sent:
                    if k != "set-cookie":
                        resp[k] = v
                set_cookies(resp, [c for k, c in sent if k == "set-cookie"])
                return resp
            # Auth.login() in a Django view must not sign in the next visitor
            with Auth.request_scope(lambda: self.lyn_request(django_request)):
                resp = get_response(django_request)
                # Auth.attempt(), login(remember=) and logout() in a Django view set their cookie here
                set_cookies(resp, Auth.take_response_cookies())
                return resp

        return _mw
