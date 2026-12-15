"""Zero-dependency HTTP Request parser supporting WSGI, ASGI, JSON, forms, and multipart uploads."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs

from .uploaded_file import UploadedFile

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
    ) -> None:
        self.method: str = str(method).upper()
        self.path: str = path or "/"
        self.query_string: str = query_string or ""
        self.headers: dict[str, str] = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body: bytes = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
        self.remote_ip: str = remote_ip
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
    ) -> Request:
        if "?" in path:
            p, qs = path.split("?", 1)
        else:
            p, qs = path, ""
        raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        return cls(method=method, path=p, query_string=qs, headers=headers, body=raw_body, remote_ip=remote_ip)

    @classmethod
    def from_wsgi(cls, environ: dict[str, Any]) -> Request:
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
        wsgi_in = environ.get("wsgi.input")
        if wsgi_in is not None:
            raw_body = wsgi_in.read(length) if length > 0 else wsgi_in.read()
        else:
            raw_body = b""

        return cls(
            method=str(environ.get("REQUEST_METHOD", "GET")),
            path=str(environ.get("PATH_INFO", "/")),
            query_string=str(environ.get("QUERY_STRING", "")),
            headers=headers,
            body=raw_body or b"",
            remote_ip=str(environ.get("REMOTE_ADDR", "127.0.0.1")),
        )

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
        )

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    @property
    def content_type(self) -> str:
        return self.header("content-type", "")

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
                    self._json_cache = json.loads(self.body.decode("utf-8"))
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
        ct = self.content_type.lower()
        if "json" in ct and isinstance(self.json, dict):
            out.update(self.json)
        elif "multipart/form-data" in ct or "application/x-www-form-urlencoded" in ct:
            self._parse_form_if_needed()
            out.update(self._fields_cache)
        return out

    def _parse_form_if_needed(self) -> None:
        if self._form_parsed:
            return
        self._form_parsed = True
        ct = self.content_type
        low_ct = ct.lower()

        if "application/x-www-form-urlencoded" in low_ct:
            parsed = parse_qs(self.body.decode("utf-8", errors="replace"), keep_blank_values=True)
            for k, vals in parsed.items():
                self._fields_cache[k] = vals[-1]
            return

        if "multipart/form-data" in low_ct:
            m = _BOUNDARY_RE.search(ct)
            if not m:
                return
            boundary = (m.group(1) or m.group(2)).encode("latin-1")
            delim = b"--" + boundary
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
