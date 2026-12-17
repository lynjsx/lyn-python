"""Zero-dependency HTTP Request parser supporting WSGI, ASGI, JSON, forms, and multipart uploads."""

from __future__ import annotations

import ipaddress
import json
import re
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote

from .._net import parse_ip
from ..errors import RpcError
from .uploaded_file import UploadedFile

DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
# Deepest JSON nesting accepted in a request body; deeper bodies read as invalid JSON.
MAX_JSON_DEPTH = 64
# Most fields / parts read from one form-encoded or multipart body; more is an HTTP 413.
MAX_FORM_FIELDS = 1000
MAX_MULTIPART_PARTS = 1000


def _finite_float(text: str) -> float:
    val = float(text)
    if val in (float("inf"), float("-inf")):
        raise ValueError("number out of range")
    return val


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def parse_json(text: str) -> Any:
    """Strict JSON from a client: `NaN`, `Infinity` and numbers that overflow to it (`1e999`) are ValueErrors.
    Python's own parser accepts them, and NaN passes every `<` / `>` check (a price, a `min` / `max` rule)."""
    return json.loads(text, parse_constant=_no_constant, parse_float=_finite_float)


def json_depth_ok(value: Any, limit: int = MAX_JSON_DEPTH) -> bool:
    """True when `value` (parsed JSON) nests no deeper than `limit` lists / objects."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        cur, depth = stack.pop()
        if isinstance(cur, (dict, list)):
            if depth > limit:
                return False
            children = cur.values() if isinstance(cur, dict) else cur
            stack.extend((c, depth + 1) for c in children if isinstance(c, (dict, list)))
    return True


def parse_networks(entries: Iterable[str]) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Addresses and CIDR ranges (`10.0.0.0/8`, `::1`); entries that are neither are skipped."""
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in entries or ():
        try:
            nets.append(ipaddress.ip_network(str(raw).strip(), strict=False))
        except ValueError:
            continue
    return nets


class PayloadTooLarge(RpcError):
    """The request body is bigger than `Config.max_body_bytes` (HTTP 413)."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"Request body exceeds {int(limit)} bytes", 413)


def media_type(content_type: str) -> str:
    """The MIME type essence of a Content-Type header: `text/plain; charset=json` -> `text/plain`."""
    return str(content_type or "").split(";", 1)[0].strip().lower()


def is_json_type(content_type: str) -> bool:
    mt = media_type(content_type)
    return mt == "application/json" or (mt.startswith("application/") and mt.endswith("+json"))

_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)
_CD_NAME_RE = re.compile(r'\bname="([^"]+)"')
_CD_FILENAME_RE = re.compile(r'\bfilename="([^"]*)"')


class Request:
    def __init__(
        self,
        *,
        method: str = "GET",
        path: str = "/",
        query_string: str = "",
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        remote_ip: str = "127.0.0.1",
        scheme: str = "http",
    ) -> None:
        self.method: str = str(method).upper()
        self.scheme: str = str(scheme or "http").lower()
        self.path: str = path or "/"
        self.query_string: str = query_string or ""
        self.headers: dict[str, str] = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body: bytes = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
        self.remote_ip: str = remote_ip
        # Proxies whose X-Forwarded-For is believed (App sets this from Config.trusted_proxies).
        self.trusted_proxies: list[str] = []
        self.user: Any = None
        self._query_cache: dict[str, str] | None = None
        self._cookies_cache: dict[str, str] | None = None
        self._json_parsed: bool = False
        self._json_cache: Any = None
        self._form_parsed: bool = False
        self._fields_cache: dict[str, Any] = {}
        self._files_cache: dict[str, UploadedFile] = {}

    @classmethod
    def build(
        cls,
        *,
        method: str = "GET",
        path: str = "/",
        headers: dict[str, str] | None = None,
        body: bytes | str = b"",
        remote_ip: str = "127.0.0.1",
        scheme: str = "http",
    ) -> Request:
        if "?" in path:
            p, qs = path.split("?", 1)
        else:
            p, qs = path, ""
        # Decoded once, here, as WSGI and ASGI servers do: middleware must see the path that routes are matched with.
        p = unquote(p)
        raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        return cls(
            method=method, path=p, query_string=qs, headers=headers, body=raw_body, remote_ip=remote_ip, scheme=scheme
        )

    @classmethod
    def from_wsgi(cls, environ: dict[str, Any], *, max_body_bytes: int | None = DEFAULT_MAX_BODY_BYTES) -> Request:
        """Builds a Request from a WSGI environ; raises PayloadTooLarge past `max_body_bytes` (None: no limit)."""
        headers: dict[str, str] = {}
        if environ.get("CONTENT_TYPE"):
            headers["content-type"] = str(environ["CONTENT_TYPE"])
        if environ.get("CONTENT_LENGTH"):
            headers["content-length"] = str(environ["CONTENT_LENGTH"])
        for k, v in environ.items():
            if k.startswith("HTTP_"):
                headers[k[5:].replace("_", "-").lower()] = str(v)

        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if max_body_bytes is not None and length > max_body_bytes:
            raise PayloadTooLarge(max_body_bytes)
        wsgi_in = environ.get("wsgi.input")
        if wsgi_in is None:
            raw_body = b""
        elif length > 0:
            raw_body = wsgi_in.read(length)
        elif environ.get("CONTENT_LENGTH") or not environ.get("wsgi.input_terminated"):
            # No body, or one whose end the server doesn't mark: reading on could wait on the socket for good.
            raw_body = b""
        else:
            # No length given (chunked), and the server ends the stream at the body's end. Read at most one
            # byte past the limit, to tell a body that is too big.
            raw_body = wsgi_in.read(max_body_bytes + 1) if max_body_bytes is not None else wsgi_in.read()
        if max_body_bytes is not None and raw_body and len(raw_body) > max_body_bytes:
            raise PayloadTooLarge(max_body_bytes)

        return cls(
            method=str(environ.get("REQUEST_METHOD", "GET")),
            path=cls._wsgi_path(str(environ.get("PATH_INFO", "/"))),
            query_string=str(environ.get("QUERY_STRING", "")),
            headers=headers,
            body=raw_body or b"",
            remote_ip=str(environ.get("REMOTE_ADDR", "127.0.0.1")),
            scheme=str(environ.get("wsgi.url_scheme", "http")),
        )

    @staticmethod
    def _wsgi_path(path: str) -> str:
        """PATH_INFO holds the decoded path's bytes as Latin-1 characters (PEP 3333)."""
        try:
            return path.encode("latin-1").decode("utf-8", "replace")
        except UnicodeEncodeError:
            return path

    @classmethod
    def from_asgi(cls, scope: dict[str, Any], body: bytes) -> Request:
        headers: dict[str, str] = {}
        for k, v in scope.get("headers") or []:
            hk = k.decode("latin-1").lower() if isinstance(k, (bytes, bytearray)) else str(k).lower()
            hv = v.decode("latin-1") if isinstance(v, (bytes, bytearray)) else str(v)
            headers[hk] = hv
        qs_raw = scope.get("query_string") or b""
        qs = qs_raw.decode("latin-1") if isinstance(qs_raw, (bytes, bytearray)) else str(qs_raw)
        client = scope.get("client")
        remote_ip = str(client[0]) if client else "127.0.0.1"
        return cls(
            method=str(scope.get("method", "GET")),
            path=str(scope.get("path", "/")),
            query_string=qs,
            headers=headers,
            body=body,
            remote_ip=remote_ip,
            scheme=str(scope.get("scheme") or "http"),
        )

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    @property
    def content_type(self) -> str:
        return self.header("content-type", "")

    @property
    def media_type(self) -> str:
        """The Content-Type's MIME type alone, lowercased (`application/json`)."""
        return media_type(self.content_type)

    @property
    def is_json(self) -> bool:
        return is_json_type(self.content_type)

    @property
    def is_secure(self) -> bool:
        """True for HTTPS, also behind a proxy that sets `X-Forwarded-Proto: https`."""
        fwd = self.header("x-forwarded-proto").split(",", 1)[0].strip().lower()
        return self.scheme == "https" or fwd == "https"

    @property
    def client_ip(self) -> str:
        """The client's address: the socket peer, or, when the peer is a trusted proxy, the nearest
        X-Forwarded-For entry (read right to left) that isn't one. Spoofed headers from anyone else are ignored."""
        nets = parse_networks(self.trusted_proxies)
        if not nets:
            return self.remote_ip

        def trusted(ip: str) -> bool:
            addr = parse_ip(ip)
            return addr is not None and any(addr.version == n.version and addr in n for n in nets)

        if not trusted(self.remote_ip):
            return self.remote_ip
        hops = [h.strip() for h in self.header("x-forwarded-for").split(",") if h.strip()]
        if not hops and self.header("x-real-ip").strip():
            hops = [self.header("x-real-ip").strip()]
        for hop in reversed(hops):
            if parse_ip(hop) is None:
                # A malformed entry: what lies to its left can't be told from what a client made up.
                return self.remote_ip
            if not trusted(hop):
                return str(parse_ip(hop))
        # Every hop is a trusted proxy: the leftmost one is as close to the client as is known.
        return str(parse_ip(hops[0])) if hops else self.remote_ip

    @property
    def query(self) -> dict[str, str]:
        if self._query_cache is None:
            parsed = parse_qs(self.query_string, keep_blank_values=True)
            self._query_cache = {k: vals[-1] for k, vals in parsed.items()}
        return self._query_cache

    @property
    def cookies(self) -> dict[str, str]:
        if self._cookies_cache is None:
            out: dict[str, str] = {}
            raw = self.header("cookie", "")
            for part in raw.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    out[k.strip()] = v.strip()
            self._cookies_cache = out
        return self._cookies_cache

    @property
    def json(self) -> Any:
        if not self._json_parsed:
            self._json_parsed = True
            if self.body:
                try:
                    parsed = parse_json(self.body.decode("utf-8"))
                    self._json_cache = parsed if json_depth_ok(parsed) else None
                except Exception:
                    self._json_cache = None
        return self._json_cache

    @property
    def files(self) -> dict[str, UploadedFile]:
        self._parse_form_if_needed()
        return self._files_cache

    def file(self, name: str) -> UploadedFile | None:
        return self.files.get(name)

    @property
    def params(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.query)
        ct = self.media_type
        if self.is_json and isinstance(self.json, dict):
            out.update(self.json)
        elif ct in ("multipart/form-data", "application/x-www-form-urlencoded"):
            self._parse_form_if_needed()
            out.update(self._fields_cache)
        return out

    def _parse_form_if_needed(self) -> None:
        if self._form_parsed:
            return
        self._form_parsed = True
        ct = self.content_type
        low_ct = self.media_type

        if low_ct == "application/x-www-form-urlencoded":
            try:
                parsed = parse_qs(
                    self.body.decode("utf-8", errors="replace"), keep_blank_values=True, max_num_fields=MAX_FORM_FIELDS
                )
            except ValueError as exc:
                raise RpcError(f"Form has more than {MAX_FORM_FIELDS} fields", 413) from exc
            for k, vals in parsed.items():
                self._fields_cache[k] = vals[-1]
            return

        if low_ct == "multipart/form-data":
            m = _BOUNDARY_RE.search(ct)
            if not m:
                return
            boundary = (m.group(1) or m.group(2)).encode("latin-1")
            delim = b"--" + boundary
            # One delimiter per part, plus the closing one.
            if self.body.count(delim) > MAX_MULTIPART_PARTS + 1:
                raise RpcError(f"Multipart body has more than {MAX_MULTIPART_PARTS} parts", 413)
            chunks = self.body.split(delim)
            for chunk in chunks[1:]:
                if chunk.startswith(b"--"):
                    break
                if chunk.startswith(b"\r\n"):
                    chunk = chunk[2:]
                elif chunk.startswith(b"\n"):
                    chunk = chunk[1:]
                if chunk.endswith(b"\r\n"):
                    chunk = chunk[:-2]
                elif chunk.endswith(b"\n"):
                    chunk = chunk[:-1]

                sep_idx = chunk.find(b"\r\n\r\n")
                sep_len = 4
                if sep_idx == -1:
                    sep_idx = chunk.find(b"\n\n")
                    sep_len = 2
                if sep_idx == -1:
                    continue

                raw_headers = chunk[:sep_idx].decode("latin-1", errors="replace")
                content = chunk[sep_idx + sep_len :]
                part_headers: dict[str, str] = {}
                for hline in raw_headers.splitlines():
                    if ":" in hline:
                        hk, hv = hline.split(":", 1)
                        part_headers[hk.strip().lower()] = hv.strip()

                cd = part_headers.get("content-disposition", "")
                nm = _CD_NAME_RE.search(cd)
                if not nm:
                    continue
                field_name = nm.group(1)
                fnm = _CD_FILENAME_RE.search(cd)
                if fnm is not None:
                    self._files_cache[field_name] = UploadedFile(
                        field_name=field_name,
                        filename=fnm.group(1),
                        content_type=part_headers.get("content-type", "application/octet-stream"),
                        content=content,
                    )
                else:
                    self._fields_cache[field_name] = content.decode("utf-8", errors="replace")
