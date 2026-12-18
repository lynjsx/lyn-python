"""Zero-dependency HTTP, RPC, and multipart upload tester for Lyn Python apps."""

from __future__ import annotations

import json
import re
import secrets
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator
from urllib.parse import urlencode

from ..http.app import App
from ..http.request import Request
from ..http.response import Response
from ..runtime.live_hub import LiveHub

if TYPE_CHECKING:
    from .browser import Browser


class LynAssertionError(AssertionError):
    """Raised by TestResponse fluent assertions."""


class TestResponse:
    def __init__(self, response: Response) -> None:
        self.status: int = response.status
        self.headers: dict[str, str] = dict(response.headers)
        self.body: str = response.body_string
        self._json_parsed = False
        self._json_val: Any = None

    @property
    def json(self) -> Any:
        if not self._json_parsed:
            self._json_parsed = True
            self._json_val = json.loads(self.body)
        return self._json_val

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def assert_status(self, code: int) -> TestResponse:
        if self.status != code:
            raise LynAssertionError(f"Expected HTTP {code}, got {self.status}.\nBody: {self.body[:300]}")
        return self

    def assert_ok(self) -> TestResponse:
        return self.assert_status(200)

    def assert_see(self, text: str) -> TestResponse:
        if str(text) not in self.body:
            raise LynAssertionError(f"Expected response body to contain {text!r}")
        return self

    def assert_dont_see(self, text: str) -> TestResponse:
        if str(text) in self.body:
            raise LynAssertionError(f"Expected response body NOT to contain {text!r}")
        return self

    def assert_json_path(self, path: str, expected: Any) -> TestResponse:
        cur: Any = self.json
        for seg in str(path).split("."):
            if isinstance(cur, list) and seg.isdigit():
                cur = cur[int(seg)]
            elif isinstance(cur, dict):
                cur = cur.get(seg)
            else:
                cur = None
        if cur != expected:
            raise LynAssertionError(f"Expected JSON path '{path}' to equal {expected!r}, got {cur!r}")
        return self


class AppTester:
    @classmethod
    def from_config(cls, path: str) -> AppTester:
        return cls(App.from_config(path))

    def __init__(self, app: App) -> None:
        self.app = app
        self._default_headers: dict[str, str] = {}
        self._acting_user: Any = None
        self._cookies: dict[str, str] = {}

    def clear_cookies(self) -> AppTester:
        self._cookies.clear()
        return self

    def acting_as(self, user: Any) -> AppTester:
        self._acting_user = user
        self.app.project.config.auth_resolver = lambda _req: self._acting_user
        self.app.project.server_registry.auth_resolver = lambda _req: self._acting_user
        return self

    def with_header(self, key: str, val: str) -> AppTester:
        self._default_headers[str(key)] = str(val)
        return self

    def get(self, path: str, *, headers: dict[str, str] | None = None) -> TestResponse:
        return self._dispatch("GET", path, headers=headers)

    def post_json(self, path: str, data: Any = None, *, headers: dict[str, str] | None = None) -> TestResponse:
        hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        return self._dispatch("POST", path, headers=hdrs, body=json.dumps(data if data is not None else {}))

    def post(self, path: str, form: dict[str, Any] | None = None, *, headers: dict[str, str] | None = None) -> TestResponse:
        """Sends a form, as a browser does for `<form method="post">`."""
        hdrs = {"Content-Type": "application/x-www-form-urlencoded", **(headers or {})}
        return self._dispatch("POST", path, headers=hdrs, body=urlencode(form or {}, doseq=True))

    def put_json(self, path: str, data: Any = None, *, headers: dict[str, str] | None = None) -> TestResponse:
        hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        return self._dispatch("PUT", path, headers=hdrs, body=json.dumps(data if data is not None else {}))

    def browser(self, path: str | None = None, *, timeout: float = 20.0) -> Browser:
        """Opens a page in a headless browser (it needs Node.js) that shares this client's cookies and user."""
        from .browser import Browser

        return Browser(self, path, timeout=timeout)

    def live(self, *channels: str, since: int | str = 0) -> list[dict[str, Any]]:
        """The events on these live() channels that this client's user may see, oldest first: `{"id", "channel",
        "payload"}`."""
        query = urlencode({"channels": ",".join(channels), "since": since})
        return self.get(f"{self.app.project.config.live_path}?{query}").assert_ok().json["events"]

    @contextmanager
    def assert_live(self, channel: str, payload: Any = ...) -> Iterator[list[dict[str, Any]]]:
        """The block must publish an event (with this payload, when given) that this client's user may see:

        with http.assert_live("notes"):
            http.rpc("save_note", ["hi"])
        """
        events: list[dict[str, Any]] = []
        before = LiveHub.events_since(0, channels=[])["cursor"]
        yield events
        events += self.live(channel, since=before)
        seen = [e["payload"] for e in events]
        if not seen or (payload is not ... and payload not in seen):
            what = "" if payload is ... else f" with {payload!r}"
            raise LynAssertionError(f"Expected an event on {channel!r}{what} that this user may see, got {seen!r}")

    @contextmanager
    def assert_no_live(self, channel: str) -> Iterator[None]:
        """The block must publish nothing on the channel that this client's user may see."""
        before = LiveHub.events_since(0, channels=[])["cursor"]
        yield
        seen = [e["payload"] for e in self.live(channel, since=before)]
        if seen:
            raise LynAssertionError(f"Expected no event on {channel!r}, got {seen!r}")

    def delete_json(self, path: str, data: Any = None, *, headers: dict[str, str] | None = None) -> TestResponse:
        hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        return self._dispatch("DELETE", path, headers=hdrs, body=json.dumps(data if data is not None else {}))

    def patch_json(self, path: str, data: Any = None, *, headers: dict[str, str] | None = None) -> TestResponse:
        hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        return self._dispatch("PATCH", path, headers=hdrs, body=json.dumps(data if data is not None else {}))

    def rpc(self, fn_name: str, args: list[Any] | None = None, *, headers: dict[str, str] | None = None) -> TestResponse:
        hdrs = {"X-Lyn-Rpc": "1"}
        if headers:
            hdrs.update(headers)
        return self.post_json(
            self.app.project.config.rpc_path,
            {"fn": str(fn_name), "args": list(args or [])},
            headers=hdrs,
        )

    def post_multipart(
        self,
        path: str,
        *,
        fields: dict[str, Any] | None = None,
        files: dict[str, dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> TestResponse:
        boundary = f"----LynBoundary{secrets.token_hex(8)}"
        buf = bytearray()

        for k, v in (fields or {}).items():
            buf.extend(f"--{boundary}\r\n".encode("utf-8"))
            buf.extend(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
            buf.extend(f"{v}\r\n".encode("utf-8"))

        for field_name, info in (files or {}).items():
            filename = info.get("filename", "upload.bin")
            ctype = info.get("content_type", "application/octet-stream")
            content = info.get("content", b"")
            raw = bytes(content) if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8")
            buf.extend(f"--{boundary}\r\n".encode("utf-8"))
            buf.extend(f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8"))
            buf.extend(f"Content-Type: {ctype}\r\n\r\n".encode("utf-8"))
            buf.extend(raw)
            buf.extend(b"\r\n")

        buf.extend(f"--{boundary}--\r\n".encode("utf-8"))

        hdrs = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if headers:
            hdrs.update(headers)
        return self._dispatch("POST", path, headers=hdrs, body=bytes(buf))

    def _dispatch(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | str = b""
    ) -> TestResponse:
        return TestResponse(self.send(Request.build(method=method, path=path, headers=headers, body=body)))

    def send(self, req: Request) -> Response:
        """The app's answer to a Request, with this client's cookies and default headers, which it fills in."""
        for key, val in self._default_headers.items():
            req.headers.setdefault(key.lower(), val)
        if self._cookies:
            req.headers.setdefault("cookie", "; ".join(f"{k}={v}" for k, v in self._cookies.items()))
        resp = self.app.handle(req)
        for set_cookie in [v for k, v in resp.header_items() if k == "set-cookie"]:
            first = set_cookie.split(";", 1)[0].strip()
            if "=" in first:
                ck, cv = first.split("=", 1)
                ck = ck.strip()
                if re.search(r"max-age=0(?!\d)", set_cookie, re.IGNORECASE) or cv == "":
                    self._cookies.pop(ck, None)
                else:
                    self._cookies[ck] = cv.strip()
        return resp
