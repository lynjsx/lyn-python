"""HTTP Response object with WSGI, ASGI, JSON, HTML, redirect, and SSE streaming support."""

from __future__ import annotations

import asyncio
import contextvars
import re
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import quote

from .._json import dumps as json_dumps

# CR, LF and NUL end a header line: a value holding one could add headers or split the response.
_BAD_HEADER_RE = re.compile(r"[\r\n\x00]")
_NO_LATIN_RE = re.compile(r"[^\x00-\xff]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_STREAM_END = object()
# Streams wait for data in threads of their own. In the event loop's default pool (about CPU count + 4 threads, the
# one requests run in) a few idle clients would leave no thread to answer anybody else.
_stream_pool = ThreadPoolExecutor(max_workers=64, thread_name_prefix="lyn-stream")


async def _in_stream_thread(fn: Callable[..., Any], *args: Any) -> Any:
    ctx = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(_stream_pool, lambda: ctx.run(fn, *args))


def check_header(name: str, value: str) -> None:
    """Raises ValueError for a header name that isn't an HTTP token, or a value holding CR, LF or NUL, or a character
    beyond Latin-1, which no header can hold (a server that cut it to one byte would send another one: U+010A is a line
    break then). A redirect's address is percent-encoded instead: see header_items."""
    if not _HEADER_NAME_RE.fullmatch(str(name)):
        raise ValueError(f"Invalid HTTP header name {name!r}")
    if _BAD_HEADER_RE.search(str(value)):
        raise ValueError(f"HTTP header {name!r} holds CR, LF or NUL")
    if str(name).lower() != "location" and (m := _NO_LATIN_RE.search(str(value))):
        raise ValueError(f"HTTP header {name!r} holds {m.group()!r}, which a header can't: percent-encode it")


def _utf8(text: str) -> bytes:
    """UTF-8 bytes; a lone surrogate (from surrogateescape-decoded data) becomes `?` instead of an error."""
    return text.encode("utf-8", errors="replace")


def is_external_url(location: Any) -> bool:
    """True when a redirect target names a host (`https://x`, `//x`, `/\\x`) or a scheme (`javascript:`), or may do so
    for a browser: they read `\\` as `/`, and drop tabs, line breaks and what stands before an address. So one with a
    space in front or a control character anywhere (`/<TAB>/evil.example`) counts as another site's.
    """
    raw = str(location).replace("\\", "/")
    return raw.startswith(("//", " ")) or bool(_CONTROL_RE.search(raw) or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", raw))


def safe_location(location: Any) -> str:
    """A redirect target as a header may hold it: `/café?q=a b` is `/caf%C3%A9?q=a%20b`. What is percent-encoded stays."""
    return re.sub(r"[^\x21-\x7e]+", lambda m: quote(re.sub("[\ud800-\udfff]", "\ufffd", m.group())), str(location))


def without_controls(path: str) -> str:
    """A path whose control characters are written as %09 and the like, as in a request for it."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", lambda m: quote(m.group(0)), path)


def shown_address(address: Any) -> str | None:
    """`address` when the dev tools' pages may link to it: a path of this site, or an http(s) address, without control
    characters. Else None."""
    text = str(address or "")
    if re.search(r"[\x00-\x20\x7f-\x9f]", text):
        return None
    if text.startswith("/"):
        return None if is_external_url(text) else text
    return text if re.match(r"https?://[^\s/\\]", text, re.IGNORECASE) else None


def status_phrase(code: int) -> str:
    try:
        return f"{code} {HTTPStatus(code).phrase}"
    except ValueError:
        return f"{code} OK"


class Response:
    def __init__(
        self,
        body: bytes | str | Iterable[bytes | str] = b"",
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        is_stream: bool = False,
    ) -> None:
        self.status: int = int(status)
        self.headers: dict[str, str] = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        # Set-Cookie values besides headers["set-cookie"]: a header dict can hold only one.
        self.cookies: list[str] = []
        self.is_stream: bool = is_stream
        if is_stream:
            self._stream: Iterable[bytes | str] | None = body  # type: ignore[assignment]
            self._body_bytes: bytes = b""
        else:
            self._stream = None
            if isinstance(body, (bytes, bytearray)):
                self._body_bytes = bytes(body)
            else:
                self._body_bytes = _utf8(str(body))

    @classmethod
    def html(cls, html: Any, *, status: int = 200, headers: dict[str, str] | None = None) -> Response:
        hdrs = {"content-type": "text/html; charset=utf-8"}
        if headers:
            hdrs.update({k.lower(): v for k, v in headers.items()})
        return cls(str(html), status=status, headers=hdrs)

    @classmethod
    def json(cls, data: Any, *, status: int = 200, headers: dict[str, str] | None = None) -> Response:
        hdrs = {"content-type": "application/json; charset=utf-8"}
        if headers:
            hdrs.update({k.lower(): v for k, v in headers.items()})
        # NaN and ±Infinity are written as null, as JSON.stringify does: never invalid JSON.
        return cls(json_dumps(data), status=status, headers=hdrs)

    @classmethod
    def text(cls, text: Any, *, status: int = 200, headers: dict[str, str] | None = None) -> Response:
        hdrs = {"content-type": "text/plain; charset=utf-8"}
        if headers:
            hdrs.update({k.lower(): v for k, v in headers.items()})
        return cls(str(text), status=status, headers=hdrs)

    @classmethod
    def redirect(
        cls,
        location: str,
        *,
        status: int = 302,
        headers: dict[str, str] | None = None,
        allow_external: bool = False,
    ) -> Response:
        """A redirect to a path on this site. Another host (or a scheme) raises ValueError unless
        `allow_external=True`, so a `?next=` taken from a link can't send users to another site. One with a control
        character always does."""
        if _CONTROL_RE.search(str(location)):
            raise ValueError(f"Refusing to redirect to an address with a control character: {str(location)[:200]!r}")
        if not allow_external and is_external_url(location):
            raise ValueError(f"Refusing to redirect to an external URL {str(location)[:200]!r}: pass allow_external=True")
        hdrs = {"location": safe_location(location)}
        if headers:
            hdrs.update({k.lower(): v for k, v in headers.items()})
        return cls(b"", status=status, headers=hdrs)

    @classmethod
    def stream(
        cls,
        chunks: Iterable[bytes | str],
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> Response:
        return cls(chunks, status=status, headers=headers, is_stream=True)

    def add_cookie(self, cookie: str) -> Response:
        """Adds a `Set-Cookie` header with this value, and keeps the ones already there."""
        check_header("set-cookie", cookie)
        self.cookies.append(str(cookie))
        return self

    @property
    def body_bytes(self) -> bytes:
        if self.is_stream and self._stream is not None:
            buf = bytearray()
            for chunk in self._stream:
                buf.extend(chunk if isinstance(chunk, (bytes, bytearray)) else _utf8(str(chunk)))
            self._body_bytes = bytes(buf)
            self._stream = None
            self.is_stream = False
        return self._body_bytes

    @property
    def body_string(self) -> str:
        return self.body_bytes.decode("utf-8", errors="replace")

    def header_items(self) -> list[tuple[str, str]]:
        """The headers to send, checked: raises ValueError if one could inject a header (see check_header)."""
        for k, v in self.headers.items():
            check_header(k, v)
        given = ((k, safe_location(v) if k == "location" else v) for k, v in self.headers.items())
        return [*given, *(("set-cookie", c) for c in self.cookies)]

    def iter_bytes(self) -> Iterator[bytes]:
        if self.is_stream and self._stream is not None:
            stream = self._stream
            try:
                for chunk in stream:
                    yield chunk if isinstance(chunk, (bytes, bytearray)) else _utf8(str(chunk))
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
        else:
            yield self._body_bytes

    def to_wsgi(self, start_response: Callable[..., Any]) -> Iterable[bytes]:
        hdrs = self.header_items()
        if not self.is_stream and "content-length" not in self.headers:
            hdrs.append(("content-length", str(len(self._body_bytes))))
        start_response(status_phrase(self.status), hdrs)
        return self.iter_bytes()

    async def to_asgi(self, send: Callable[..., Any], receive: Callable[..., Any] | None = None) -> None:
        """Sends this response over ASGI.

        A stream's chunks are pulled in a worker thread, so a stream that waits for data (an SSE `live()`
        stream) never blocks the event loop. With `receive`, the stream stops when the client disconnects.
        """
        raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in self.header_items()]
        if not self.is_stream and "content-length" not in self.headers:
            raw_headers.append((b"content-length", str(len(self._body_bytes)).encode("latin-1")))
        await send({"type": "http.response.start", "status": self.status, "headers": raw_headers})
        if not (self.is_stream and self._stream is not None):
            await send({"type": "http.response.body", "body": self._body_bytes, "more_body": False})
            return

        it = iter(self._stream)
        self._stream = None
        disconnected = asyncio.Event()

        async def watch_disconnect() -> None:
            assert receive is not None
            while True:
                msg = await receive()
                if msg.get("type") == "http.disconnect":
                    disconnected.set()
                    return
                # The body was already read, so a spec-following server only blocks here until the client
                # goes; a server that answers again at once must not make this loop spin.
                await asyncio.sleep(0.1)

        watcher = asyncio.ensure_future(watch_disconnect()) if receive is not None else None
        try:
            while not disconnected.is_set():
                chunk = await _in_stream_thread(next, it, _STREAM_END)
                if chunk is _STREAM_END or disconnected.is_set():
                    break
                data = chunk if isinstance(chunk, (bytes, bytearray)) else _utf8(str(chunk))
                if data:
                    await send({"type": "http.response.body", "body": data, "more_body": True})
            if not disconnected.is_set():
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            if watcher is not None:
                watcher.cancel()
            close = getattr(it, "close", None)
            if callable(close):
                await _in_stream_thread(close)
