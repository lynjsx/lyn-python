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
        raise ValueError(f"number {text} is too big for a float")
    return val


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


_LONE_SURROGATE_ESCAPE_RE = re.compile(r"\\u[dD][89a-fA-F]")
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _well_formed(value: Any) -> Any:
    """`value` with each lone surrogate (only a `\\udc00`-style escape makes one) replaced by U+FFFD: such a str
    can't be written out as UTF-8, so it would fail later, far from the request that sent it."""
    if isinstance(value, str):
        return _SURROGATE_RE.sub("\ufffd", value)
    if isinstance(value, list):
        return [_well_formed(v) for v in value]
    if isinstance(value, dict):
        return {_well_formed(k): _well_formed(v) for k, v in value.items()}
    return value


def parse_json(text: str) -> Any:
    """Strict JSON from a client: `NaN`, `Infinity` and numbers that overflow to it (`1e999`) are ValueErrors.
    Python's own parser accepts them, and NaN passes every `<` / `>` check (a price, a `min` / `max` rule).
    A lone surrogate (`"\\udc00"`) reads as U+FFFD."""
    value = json.loads(text, parse_constant=_no_constant, parse_float=_finite_float)
    if _LONE_SURROGATE_ESCAPE_RE.search(text):
        value = _well_formed(value)
    return value


class JsonBodyError(RpcError):
    """A request body sent as JSON that isn't valid JSON, or nests too deep (HTTP 400)."""

    def __init__(self, detail: str = "") -> None:
        super().__init__("Invalid JSON payload" + (f": {detail}" if detail else ""), 400)


def decode_json_body(body: bytes) -> Any:
    """The JSON value of a request body, or JsonBodyError (400): not UTF-8, malformed, NaN / Infinity / a number too
    big for a float, or nested deeper than MAX_JSON_DEPTH lists and objects (an RPC's envelope counts too)."""
    too_deep = f"nested deeper than {MAX_JSON_DEPTH} levels"
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise JsonBodyError("not UTF-8") from None
    try:
        value = parse_json(text)
    except RecursionError:
        raise JsonBodyError(too_deep) from None
    except ValueError as exc:
        raise JsonBodyError(str(exc)) from None
    if not json_depth_ok(value):
        raise JsonBodyError(too_deep)
    return value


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


class BodyCutShort(RpcError):
    """Less of the request body came than its Content-Length says: the visitor went away in the middle (HTTP 400)."""

    def __init__(self) -> None:
        super().__init__("The request body ended early", 400)


def media_type(content_type: str) -> str:
    """The MIME type essence of a Content-Type header: `text/plain; charset=json` -> `text/plain`."""
    return str(content_type or "").split(";", 1)[0].strip().lower()


def is_json_type(content_type: str) -> bool:
    mt = media_type(content_type)
    return mt == "application/json" or (mt.startswith("application/") and mt.endswith("+json"))

_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)
_CD_NAME_RE = re.compile(r'\bname="([^"]+)"')
_CD_FILENAME_RE = re.compile(r'\bfilename="([^"]*)"')
_CD_FILENAME_EXT_RE = re.compile(r"\bfilename\*=([A-Za-z0-9_-]*)'[^']*'([^;\s]+)")


def add_header(headers: dict[str, str], name: str, value: str) -> None:
    """Adds a header as it was sent. One that comes twice is one list (RFC 9110, 5.3): a proxy may add its own
    X-Forwarded-For line to the visitor's, and neither may hide the other."""
    key = name.lower()
    headers[key] = f"{headers[key]}{'; ' if key == 'cookie' else ', '}{value}" if key in headers else value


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
        through_server: bool = False,
    ) -> None:
        self.method: str = str(method).upper()
        self.scheme: str = str(scheme or "http").lower()
        self.path: str = path or "/"
        self.query_string: str = query_string or ""
        self.headers: dict[str, str] = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body: bytes = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
        # The address that connected, never one from a header; "" when the server doesn't know it
        self.remote_ip: str = remote_ip
        # Another server (WSGI, ASGI, Django's) gave it, so what it says of the visitor isn't sure (see lyn/_net.py)
        self.through_server: bool = through_server
        # Proxies whose X-Forwarded-For is believed (App sets this from Config.trusted_proxies).
        self.trusted_proxies: list[str] = []
        self.user: Any = None
        # What was answered with a 500, for Studio's profiler
        self.unexpected_error: BaseException | None = None
        self._query_cache: dict[str, str] | None = None
        self._query_lists_cache: dict[str, list[str]] | None = None
        self._json_error: JsonBodyError | None = None
        self._field_lists: dict[str, list[str]] = {}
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
        through_server: bool = False,
    ) -> Request:
        if "?" in path:
            p, qs = path.split("?", 1)
        else:
            p, qs = path, ""
        # Decoded once, here, as WSGI and ASGI servers do: middleware must see the path that routes are matched with.
        p = unquote(p)
        raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        return cls(
            method=method, path=p, query_string=qs, headers=headers, body=raw_body, remote_ip=remote_ip, scheme=scheme,
            through_server=through_server,
        )  # fmt: skip

    @classmethod
    def from_wsgi(cls, environ: dict[str, Any], *, max_body_bytes: int | None = DEFAULT_MAX_BODY_BYTES) -> Request:
        """Builds a Request from a WSGI environ; raises PayloadTooLarge past `max_body_bytes` (None: no limit) and
        BodyCutShort when less came than announced."""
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
            if len(raw_body) < length:  # (half a request is not the request)
                raise BodyCutShort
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
            remote_ip=str(environ.get("REMOTE_ADDR") or ""),  # (none over a Unix socket: whoever that is, not 127.0.0.1)
            scheme=str(environ.get("wsgi.url_scheme", "http")),
            through_server=True,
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
            add_header(
                headers,
                k.decode("latin-1") if isinstance(k, (bytes, bytearray)) else str(k),
                v.decode("latin-1") if isinstance(v, (bytes, bytearray)) else str(v),
            )
        qs_raw = scope.get("query_string") or b""
        qs = qs_raw.decode("latin-1") if isinstance(qs_raw, (bytes, bytearray)) else str(qs_raw)
        client = scope.get("client")
        remote_ip = str(client[0] or "") if client else ""
        return cls(
            method=str(scope.get("method", "GET")),
            path=str(scope.get("path", "/")),
            query_string=qs,
            headers=headers,
            body=body,
            remote_ip=remote_ip,
            scheme=str(scope.get("scheme") or "http"),
            through_server=True,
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
    def query_lists(self) -> dict[str, list[str]]:
        """Every value of each query key, in order: `?tag=a&tag=b` is `{"tag": ["a", "b"]}` (`query` keeps the last)."""
        if self._query_lists_cache is None:
            self._query_lists_cache = parse_qs(self.query_string, keep_blank_values=True)
        return self._query_lists_cache

    def values(self, name: str) -> list[Any]:
        """Every value sent under `name`: the query string's, then a form body's (repeated keys), or the JSON body's
        value (a list as it is, anything else as one item)."""
        out: list[Any] = list(self.query_lists.get(name, []))
        if self.is_json:
            body = self.json
            if isinstance(body, dict) and name in body:
                val = body[name]
                out.extend(val if isinstance(val, list) else [val])
        elif self.media_type in ("multipart/form-data", "application/x-www-form-urlencoded"):
            self._parse_form_if_needed()
            out.extend(self._field_lists.get(name, []))
        return out

    @property
    def json(self) -> Any:
        """The body as JSON (None without a body). A body sent as JSON (Content-Type `application/json`) that isn't
        valid JSON, or nests deeper than 64 levels, raises JsonBodyError: an HTTP 400 with the usual error shape."""
        if not self._json_parsed:
            self._json_parsed = True
            if self.body:
                try:
                    self._json_cache = decode_json_body(self.body)
                except JsonBodyError as exc:
                    self._json_error = exc
        if self._json_error is not None and self.is_json:
            raise self._json_error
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
                self._field_lists[k] = list(vals)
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

                # Browsers send a file name's UTF-8 bytes as they are (WHATWG HTML): read as Latin-1 they would turn
                # résumé into rÃ©sumÃ©. Latin-1 is the fallback for headers that aren't UTF-8.
                head_bytes = chunk[:sep_idx]
                try:
                    raw_headers = head_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    raw_headers = head_bytes.decode("latin-1")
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
                fnm_ext = _CD_FILENAME_EXT_RE.search(cd)
                if fnm is not None or fnm_ext is not None:
                    filename = fnm.group(1) if fnm is not None else ""
                    if fnm_ext is not None:  # RFC 5987: filename*=UTF-8''r%C3%A9sum%C3%A9.txt wins over filename=
                        charset = fnm_ext.group(1) or "utf-8"
                        try:
                            filename = unquote(fnm_ext.group(2), encoding=charset, errors="replace")
                        except LookupError:
                            filename = unquote(fnm_ext.group(2), errors="replace")
                    self._files_cache[field_name] = UploadedFile(
                        field_name=field_name,
                        filename=filename,
                        content_type=part_headers.get("content-type", "application/octet-stream"),
                        content=content,
                    )
                else:
                    text = content.decode("utf-8", errors="replace")
                    self._fields_cache[field_name] = text
                    self._field_lists.setdefault(field_name, []).append(text)
