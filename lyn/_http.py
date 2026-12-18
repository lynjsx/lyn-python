"""The small HTTP client OAuth, the mail APIs and signed service calls share (urllib, standard library only)."""

from __future__ import annotations

import urllib.error
import urllib.request
from urllib.parse import urlsplit


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the answer, never followed: urllib would send the Authorization header on to the next host."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def send(
    method: str, url: str, headers: dict[str, str] | None = None, body: bytes | str | None = None, *, timeout: float = 10.0
) -> tuple[int, str]:
    """(status, body text) of one request. An answer of any status returns; no answer at all raises OSError."""
    if urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"Not an http(s) URL: {url!r}")
    data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=dict(headers or {}))
    try:
        with _opener.open(req, timeout=timeout) as res:
            return int(res.status), res.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        with exc:
            return int(exc.code), exc.read().decode("utf-8", "replace")
