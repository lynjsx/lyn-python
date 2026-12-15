"""HTTP Response object with WSGI, ASGI, JSON, HTML, redirect, and SSE streaming support."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import Any, Callable, Iterable, Iterator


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
        self.is_stream: bool = is_stream
        if is_stream:
            self._stream: Iterable[bytes | str] | None = body  # type: ignore[assignment]
            self._body_bytes: bytes = b""
        else:
            self._stream = None
            if isinstance(body, (bytes, bytearray)):
                self._body_bytes = bytes(body)
            else:
                self._body_bytes = str(body).encode("utf-8")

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
        return cls(json.dumps(data, default=str), status=status, headers=hdrs)

    @classmethod
    def text(cls, text: Any, *, status: int = 200, headers: dict[str, str] | None = None) -> Response:
        hdrs = {"content-type": "text/plain; charset=utf-8"}
        if headers:
            hdrs.update({k.lower(): v for k, v in headers.items()})
        return cls(str(text), status=status, headers=hdrs)

    @classmethod
    def redirect(cls, location: str, *, status: int = 302, headers: dict[str, str] | None = None) -> Response:
        hdrs = {"location": str(location)}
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

    @property
    def body_bytes(self) -> bytes:
        if self.is_stream and self._stream is not None:
            buf = bytearray()
            for chunk in self._stream:
                buf.extend(chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8"))
            self._body_bytes = bytes(buf)
            self._stream = None
            self.is_stream = False
        return self._body_bytes

    @property
    def body_string(self) -> str:
        return self.body_bytes.decode("utf-8", errors="replace")

    def iter_bytes(self) -> Iterator[bytes]:
        if self.is_stream and self._stream is not None:
            for chunk in self._stream:
                yield chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8")
        else:
            yield self._body_bytes

    def to_wsgi(self, start_response: Callable[..., Any]) -> Iterable[bytes]:
        hdrs = [(k, v) for k, v in self.headers.items()]
        if not self.is_stream and "content-length" not in self.headers:
            hdrs.append(("content-length", str(len(self._body_bytes))))
        start_response(status_phrase(self.status), hdrs)
        return self.iter_bytes()

    async def to_asgi(self, send: Callable[..., Any]) -> None:
        raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in self.headers.items()]
        if not self.is_stream and "content-length" not in self.headers:
            raw_headers.append((b"content-length", str(len(self._body_bytes)).encode("latin-1")))
        await send({"type": "http.response.start", "status": self.status, "headers": raw_headers})
        if self.is_stream and self._stream is not None:
            for chunk in self._stream:
                data = chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8")
                await send({"type": "http.response.body", "body": data, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        else:
            await send({"type": "http.response.body", "body": self._body_bytes, "more_body": False})
